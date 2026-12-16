"""Запуски локального рабочего пространства и их изолированные хранилища проверки."""
from contextlib import ExitStack, closing
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

from .review_store import STATUSES, _path_signature, indexed_counts, load_run, review_path
from .rules import Rules
from .run_snapshot import SnapshotUnavailable, open_snapshot
from .run_comparison import RunComparison, truth_signature


def run_key(path):
    return sha256(os.fsencode(str(Path(path).resolve()))).hexdigest()[:24]


class OpenRun:
    def __init__(self, path, verified=None):
        self.path = path
        self.signature = _path_signature(path)
        storage = review_path(path)
        os.close(os.open(storage, os.O_CREAT | os.O_RDWR, 0o600))
        with ExitStack() as stack:
            self.db = stack.enter_context(closing(sqlite3.connect(storage, check_same_thread=False)))
            self.rules, self.counts = load_run(path, self.db, verified=verified)
            header, digest = self.db.execute("SELECT header,digest FROM run_metadata WHERE id=1").fetchone()
            self.header = json.loads(header)
            self.message = ""
            try:
                self.snapshot = stack.enter_context(closing(open_snapshot(path, self.header, result_digest=digest,
                                                                         check_same_thread=False)))
            except SnapshotUnavailable as exc:
                self.snapshot = None
                self.message = str(exc)
            self.resources = stack.pop_all()


class FirstRun:
    """Настройки формы до первого сохранённого результата."""
    path = snapshot = None
    rules = Rules("", "", ())


class Workspace:
    def __init__(self, initial, folder):
        self.initial = initial.resolve(strict=True) if initial else None
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder.resolve(strict=True)
        if not self.folder.is_dir():
            raise ValueError("Выберите каталог рабочего пространства")
        self.opened = {}
        self.pinned = {}
        self.files = {}
        self.entries = {}
        self.verified = {}
        self.comparison = None
        self.comparison_key = None
        self.comparison_tokens = {}
        if self.initial is None:
            recent = self.listing()
            if recent:
                self.initial = self.files[recent[0]["key"]]
        if self.initial:
            self.open(self.initial)

    def close(self):
        if self.comparison is not None:
            self.comparison.close()
        for run in self.opened.values():
            run.resources.close()

    def profiles(self):
        profiles = []
        for path in sorted((self.folder / ".concord-profiles").glob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                with path.open(encoding="utf-8") as stream:
                    profile = json.loads(stream.read(1024 * 1024))
                label = " · ".join(str(profile[key]) for key in ("driver", "database", "schema", "table")
                                   if profile.get(key))
                profiles.append((path, label))
            except (AttributeError, OSError, ValueError):
                continue
        return profiles

    def open(self, path):
        path = Path(path).resolve()
        if path not in self.opened:
            new = OpenRun(path, self.verified.pop(path, None))
            if len(self.opened) >= 3:
                old = next((p for p in self.opened
                            if p != self.initial and not self.pinned.get(p)), None)
                if old is not None:
                    self.opened.pop(old).resources.close()
            self.opened[path] = new
        return self.opened[path]

    def pin(self, run):
        """Keep a run's open databases alive while a background task reads them."""
        if run.path is None:
            return None
        path = Path(run.path).resolve()
        self.pinned[path] = self.pinned.get(path, 0) + 1
        return path

    def unpin(self, path):
        if path is None:
            return
        path = Path(path).resolve()
        count = self.pinned.get(path, 0)
        if count <= 1:
            self.pinned.pop(path, None)
        else:
            self.pinned[path] = count - 1

    def listing(self):
        paths = {self.initial} if self.initial else set()
        for pattern in ("*.jsonl", "*/*.jsonl"):
            for path in self.folder.glob(pattern):
                if path.parent.name.startswith(".") or path.is_symlink() or path.parent.is_symlink():
                    continue
                if path.is_file():
                    paths.add(path)
        items = []
        self.files = {}
        for path in paths:
            try:
                stat = path.stat()
                stamp = _path_signature(path)
                if self.entries.get(path, (None,))[0] != stamp:
                    with path.open("rb") as stream:
                        header = json.loads(stream.readline(4 * 1024 * 1024))
                    if not isinstance(header, dict) or header.get("type") != "run" or header.get("version") != 1:
                        continue
                    rules = Rules.parse(header["rules"])
                    labels = []
                    for side in ("left", "right"):
                        info = (header.get("sources") or {}).get(side, {})
                        label = info.get("file") or ".".join(str(v) for v in (info.get("schema"), info.get("table")) if v)
                        labels.append(label or getattr(rules, side + "_id"))
                    name = str(path.relative_to(self.folder)) if path.is_relative_to(self.folder) else path.name
                    self.entries[path] = stamp, dict(key=run_key(path), name=name,
                        time=datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        sources=" → ".join(labels), source_labels=labels, counts=None)
                item = self.entries[path][1]
                if path in self.opened and stamp == self.opened[path].signature:
                    item["counts"] = self.opened[path].counts
                elif item["counts"] is None:
                    counts, verified = indexed_counts(path)
                    if verified is not None:
                        self.verified[path] = verified
                    if counts is None:
                        counts = dict.fromkeys(STATUSES, 0)
                        with path.open("rb") as stream:
                            next(stream)
                            for line in stream:
                                row = json.loads(line)
                                counts[row["status"]] += 1
                    item["counts"] = counts
                self.files[item["key"]] = path
                items.append(item)
            except (AttributeError, OSError, KeyError, ValueError, TypeError, sqlite3.DatabaseError):
                continue
        return sorted(items, key=lambda item: (item["time"], item["name"]), reverse=True)

    def by_key(self, key):
        if key not in self.files:
            self.listing()
        path = self.files.get(key)
        return self.open(path) if path is not None and path.is_file() else None

    def compare_runs(self, before_key, after_key, truth_path=None):
        if before_key not in self.files or after_key not in self.files:
            self.listing()
        before_path = self.files.get(before_key)
        after_path = self.files.get(after_key)
        if before_path is None or after_path is None or not before_path.is_file() or not after_path.is_file():
            raise ValueError("Выберите два сохранённых запуска")
        if before_key == after_key:
            raise ValueError("Выберите два разных запуска")
        key = (before_key, after_key, truth_signature(truth_path),
               _path_signature(before_path), _path_signature(after_path))
        if self.comparison is not None and self.comparison_key == key:
            return self.comparison
        with ExitStack() as stack:
            before = OpenRun(before_path, self.verified.pop(before_path, None))
            stack.callback(before.resources.close)
            after = OpenRun(after_path, self.verified.pop(after_path, None))
            stack.callback(after.resources.close)
            comparison = RunComparison(before, after, truth_path)
        if self.comparison is not None:
            self.comparison.close()
        self.comparison = comparison
        self.comparison_key = key
        return comparison

    def active_comparison(self, before_key, after_key):
        if self.comparison is not None and self.comparison_key[:2] == (before_key, after_key):
            signature = self.comparison_key[2]
            if signature is None or truth_signature(signature[0]) == signature:
                return self.comparison
            return self.compare_runs(before_key, after_key, signature[0])
        return self.compare_runs(before_key, after_key)

    def remember_comparison(self, token, before_key, after_key, truth_path=None):
        comparison = self.compare_runs(before_key, after_key, truth_path)
        label_signature = _path_signature(comparison.truth_signature[0]) if comparison.truth_signature else None
        self.comparison_tokens[token] = before_key, after_key, truth_path, comparison.truth_signature, label_signature
        while len(self.comparison_tokens) > 8:
            self.comparison_tokens.pop(next(iter(self.comparison_tokens)))

    def comparison_for_token(self, token):
        saved = self.comparison_tokens.get(token)
        if saved is None:
            raise ValueError("Контекст сравнения устарел. Выберите запуски и разметку снова")
        before, after, truth_path, truth_config, label_signature = saved
        if self.comparison is not None and self.comparison_key[:2] == (before, after):
            before_path, after_path = self.files.get(before), self.files.get(after)
            current_label_signature = _path_signature(truth_path) if truth_path else None
            if before_path and after_path and truth_config == self.comparison_key[2] and label_signature == current_label_signature and self.comparison_key[3:] == (_path_signature(before_path), _path_signature(after_path)):
                return self.comparison, before, after
        return self.compare_runs(before, after, truth_path), before, after
