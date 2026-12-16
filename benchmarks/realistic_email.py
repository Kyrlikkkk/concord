"""Сравнить отдельные изменения и их комбинацию на размеченном миллионе."""
import argparse
from array import array
from collections import Counter
from contextlib import closing
import csv
from dataclasses import asdict, replace
import gzip
import hashlib
import importlib.metadata
import json
import os
import platform
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event, Thread
from time import perf_counter
from unittest.mock import patch

from benchmarks.realistic_people import (SIZE, OVERLAP, DUPLICATES, source_rows,
                                         synthetic_source_rows, write_truth)
from concord import matching
from concord.matching import SCHEMA, INDEX, candidate_paths, ingest, results, values
from concord.rules import Field, Rules
from concord.sources.profile import Profile

STATES = ("no_candidate", "below_threshold", "review", "accepted")
EXPECTED_CSV = "32d8a8a3dc24b570da609d597cfdf757c18c951cba4e2fb83dc93d89610e2de5"
TARGET_PAIRS = {
    ("0265711", 1_000_009): "Русаков-Петухов",
    ("0000160", 1_390_760): "Максимов",
    ("0487165", 1_000_023): "Лебедев",
}


def variants():
    """Rules for the baseline, each change in isolation, and their combination."""
    base = Rules("id", "id", (Field("full_name", "full_name", "text", 70),
                                 Field("email", "email", "exact", 30)),
                 review=65, accept=66.82, name_part_limit=1000)
    email_typo = replace(base, fields=(base.fields[0], replace(base.fields[1], mode="email_domain_swap")))
    name_typo = replace(base, fields=(replace(base.fields[0], mode="name_typo"), base.fields[1]))
    both = replace(name_typo, fields=(name_typo.fields[0], replace(name_typo.fields[1], mode="email_domain_swap")))
    return [
        ("baseline", "База: точное ФИО и email блокирует автосовпадение", base, False),
        ("email_domain_swap", "#3: опечатка в домене email", email_typo, False),
        ("name_typo_scoring", "#4: опечатка ФИО только у уже отобранного кандидата", name_typo, False),
        ("name_part_candidates", "#5: дополнительно отбор по частям ФИО", name_typo, True),
        ("combined", "#3 + #4 + #5: совместный вариант", both, True),
    ]


class PeakMemory:
    """Sample this process' resident memory during one measured stage."""
    def __init__(self, interval=0.02):
        self.interval = interval
        self.stop = Event()
        self.peak = 0
        self.thread = None

    @staticmethod
    def current_bytes():
        if os.name == "nt":
            import ctypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                            ("PrivateUsage", ctypes.c_size_t)]

            counters = Counters()
            counters.cb = ctypes.sizeof(counters)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            psapi.GetProcessMemoryInfo.argtypes = (ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_ulong)
            psapi.GetProcessMemoryInfo.restype = ctypes.c_int
            process = kernel32.GetCurrentProcess()
            if not psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
                raise OSError("Не удалось получить Working Set процесса")
            return int(counters.WorkingSetSize)
        if Path("/proc/self/statm").exists():
            pages = int(Path("/proc/self/statm").read_text().split()[1])
            return pages * os.sysconf("SC_PAGE_SIZE")
        # macOS fallback reports the process high-water mark.
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(rss if sys.platform == "darwin" else rss * 1024)

    def __enter__(self):
        self.before = self.current_bytes()
        self.peak = self.before
        self.thread = Thread(target=self._sample, daemon=True)
        self.thread.start()
        return self

    def _sample(self):
        while not self.stop.is_set():
            self.peak = max(self.peak, self.current_bytes())
            self.stop.wait(self.interval)

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()
        self.peak = max(self.peak, self.current_bytes())

    def report(self):
        return dict(peak_working_set_bytes=self.peak,
                    peak_working_set_mib=round(self.peak / (1024 ** 2), 1),
                    working_set_before_bytes=self.before,
                    peak_delta_bytes=max(0, self.peak - self.before))


def versions():
    packages = {}
    for package in ("SQLAlchemy", "psycopg", "PyMySQL", "RapidFuzz"):
        try:
            packages[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            packages[package] = None
    try:
        revision = subprocess.run(["git", "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain"], check=True,
                                    capture_output=True, text=True).stdout.strip())
    except (OSError, subprocess.CalledProcessError):
        revision = None
        dirty = None
    return dict(python=sys.version.split()[0], platform=platform.platform(),
                sqlite=sqlite3.sqlite_version, packages=packages, git_revision=revision,
                git_working_tree_dirty=dirty)


def candidate_paths_without_name_parts(db, fields, rules):
    """Keep exact blocking while allowing name-typo scoring on those candidates."""
    exact_rules = replace(rules, fields=tuple(
        replace(field, mode="text") if field.mode in ("name_typo", "name_one_letter") else field
        for field in rules.fields))
    return candidate_paths(db, fields, exact_rules)


def read_truth(path):
    with path.open("rb") as raw:
        digest = hashlib.file_digest(raw, "sha256").hexdigest()
    with gzip.open(path, "rb") as raw_csv:
        csv_digest = hashlib.file_digest(raw_csv, "sha256").hexdigest()
    if csv_digest != EXPECTED_CSV:
        raise ValueError("Разметка отличается от зафиксированной для этого эксперимента")
    truth = array("I", [0]) * (SIZE + 1)
    with gzip.open(path, "rt") as stream:
        for row in csv.DictReader(stream):
            right = int(row["right_id"]) - SIZE
            left = int(row["left_id"])
            if not 1 <= right <= SIZE or not 1 <= left <= SIZE or truth[right]:
                raise ValueError("Некорректная или повторная связь в разметке")
            truth[right] = left
    if sum(map(bool, truth)) != OVERLAP + DUPLICATES:
        raise ValueError("Неполная разметка")
    return truth, digest


def sample(left, right, score):
    fields = []
    for i, label in enumerate(("full_name","email")):
        fields.append(dict(field=label,
            left=[s for item in left.get(i,{}).values() for s in item["originals"]],
            right=[s for item in right.get(i,{}).values() for s in item["originals"]]))
    return {"score":score, "fields":fields}


def hashed_rows(rows, digest):
    for row in rows:
        digest.update(json.dumps(row, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":")).encode("utf-8") + b"\n")
        yield row


def write_pair_audit(folder, measurements):
    with gzip.open(folder/"pair-audit.csv.gz","wt",encoding="utf-8",newline="") as out:
        writer=csv.writer(out)
        fields=[part for item in measurements for part in
                (item["key"]+"_candidate",item["key"]+"_status",item["key"]+"_score")]
        writer.writerow(("case","left_id","right_id","is_correct_pair",*fields))
        for (left,right),case in TARGET_PAIRS.items():
            correct=measurements[0]["examples"][case]["is_correct_pair"]
            writer.writerow((case,left,right,correct,
                             *(value for item in measurements for value in
                               (item["examples"][case]["candidate_found"],
                                item["examples"][case]["status"],item["examples"][case]["score"]))))


def finalize_partial(folder, partial):
    """Publish the completed comparison from its checkpoint without rerunning it."""
    write_pair_audit(folder, partial["variants"])
    profile_args = " POSTGRES_PROFILE MYSQL_PROFILE" if any(
        item["source"] != "synthetic-python" for item in partial["input_rows"].values()) else ""
    report=dict(ground_truth_sha256=partial["ground_truth_sha256"],
        expected_pairs=OVERLAP+DUPLICATES,persons_in_both=OVERLAP,
        extra_right_duplicates=DUPLICATES,
        quality={"left":dict(rows=SIZE,missing_email=55_335,email_domain_typos=23_260),
                 "right":dict(rows=SIZE,missing_email=110_557,email_domain_typos=72_411),
                 "left_names_shared_by_different_people":241_695,
                 "left_people_with_shared_name":824_162},
        command="python -m benchmarks.realistic_email OUTPUT"+profile_args,
        input_rows=partial["input_rows"],environment=partial["environment"],
        preparation=partial["preparation"],variants=partial["variants"],
        audit_file="pair-audit.csv.gz")
    (folder/"comparison.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    (folder/"comparison.partial.json").unlink(missing_ok=True)
    return report


def evaluate(db, rules, truth, *, name_part_blocking):
    # Each variant uses the same in-memory source index and labels.
    db.execute("DELETE FROM paired_right")
    db.execute("DELETE FROM missed")
    states = bytearray(SIZE+1)
    wrong_accepted = {}
    incorrect = Counter()
    scored_pairs = 0
    named_results = {}
    target_by_pair = {(left, right): name for (left, right), name in TARGET_PAIRS.items()}

    candidate_context = patch("concord.matching.candidate_paths", candidate_paths_without_name_parts) if not name_part_blocking else patch(
        "concord.matching.candidate_paths", candidate_paths)
    with candidate_context:
        for row in results(db, rules, record_misses=True):
            if row.get("right_id") is not None and row.get("left_id") is not None:
                scored_pairs += 1
                pair = (str(row["left_id"]), int(row["right_id"]))
                if pair in target_by_pair:
                    named_results[pair] = row
            if row["status"] == "unmatched":
                continue
            l, r = int(row["left_id"]), row["right_id"]-SIZE
            if truth[r] == l:
                if states[r]:
                    raise ValueError("Повтор пары")
                states[r] = STATES.index(row["status"])
            else:
                incorrect[row["status"]] += 1
                if row["status"] == "accepted":
                    wrong_accepted[l,r] = row["score"]
    for left, right in db.execute("SELECT left_id,right_id FROM missed"):
        l,r = int(left[1:-1]),int(right)-SIZE
        scored_pairs += 1
        if truth[r] == l:
            if states[r]:
                raise ValueError("Пара одновременно сохранена и отсеяна")
            states[r] = 1
        else:
            incorrect["below_threshold"] += 1
    counts = Counter(STATES[states[r]] for r in range(1,SIZE+1) if truth[r])
    tp,fp = counts["accepted"],incorrect["accepted"]
    metrics = dict(true_by_status=counts, false_by_status=incorrect,
        true_accepted=tp, false_accepted=fp, true_not_automatically_accepted=OVERLAP+DUPLICATES-tp,
        true_not_shown=counts["below_threshold"]+counts["no_candidate"],
        precision=tp/(tp+fp),recall=tp/(OVERLAP+DUPLICATES), scored_pairs=scored_pairs)
    named = {}
    for (left, right), label in TARGET_PAIRS.items():
        right_index = right - SIZE
        pair = (left, right)
        result = named_results.get(pair)
        if result is None:
            missed = db.execute("SELECT score FROM missed WHERE left_id=? AND right_id=?",
                                (json.dumps(left, ensure_ascii=False), str(right))).fetchone()
            score = missed[0] if missed else None
            status = "below_threshold" if missed else "no_candidate"
            candidate_found = bool(missed)
            basis = []
        else:
            score = result["score"]
            status = result["status"]
            candidate_found = True
            basis = result.get("candidate_basis", [])
        left_values = values(db, 0, json.dumps(left, ensure_ascii=False))
        right_values = values(db, 1, str(right))
        truth_pair = truth[right_index] == int(left)
        named[label] = dict(left_id=left, right_id=right, is_correct_pair=truth_pair,
                            candidate_found=candidate_found, status=status,
                            candidate_basis=basis, **sample(left_values, right_values, score))
    return metrics, states, wrong_accepted, named


def run(folder, profiles=None, *, resume=False):
    if (folder/"comparison.json").exists():
        raise ValueError("Для повторного расчёта выберите новый каталог")
    folder.mkdir(parents=True, exist_ok=True)
    partial_path=folder/"comparison.partial.json"
    prior = json.loads(partial_path.read_text(encoding="utf-8")) if resume and partial_path.exists() else {}
    if resume and not prior:
        raise ValueError("Для продолжения нужен comparison.partial.json")
    oracle = folder/"truth.csv.gz"
    if not oracle.exists():
        write_truth(oracle)
    truth,digest = read_truth(oracle)
    if prior and prior.get("ground_truth_sha256") != digest:
        raise ValueError("Контрольная разметка изменилась; продолжение невозможно")
    configurations = variants()
    if prior and {item["key"] for item in prior.get("variants", [])} == {item[0] for item in configurations}:
        report=finalize_partial(folder,prior)
        print(json.dumps(report,ensure_ascii=False,indent=2))
        return
    # Build a superset index once: name tokens are present for #5, while normalised
    # values remain identical to the exact baseline on this lowercase fixture.
    index_rules = configurations[3][2]
    prep_started = perf_counter()
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.executescript(SCHEMA)
        read_seconds = 0.0
        input_hashes = {}
        for i,side in enumerate(("left","right")):
            side_digest = hashlib.sha256()
            if profiles:
                source = Profile.load(profiles[i])
                rows = source_rows(source,side,os.environ.get(f"CONCORD_{side.upper()}_PASSWORD"))
                input_label = source.driver
            else:
                rows = synthetic_source_rows(side)
                input_label = "synthetic-python"
            read_started = perf_counter()
            ingest(db,i,hashed_rows(rows, side_digest),index_rules)
            input_hashes[side] = dict(source=input_label,sha256=side_digest.hexdigest())
            if db.execute("SELECT count(*) FROM entity WHERE side=?",(i,)).fetchone()[0] != SIZE:
                raise ValueError("Неожиданное количество записей источника")
            read_seconds += perf_counter() - read_started
            print(f"Прочитан {side}",flush=True)
        if prior and prior.get("input_rows") != input_hashes:
            raise ValueError("Входные строки изменились; продолжение невозможно")
        index_started = perf_counter()
        db.executescript(INDEX)
        index_seconds = perf_counter() - index_started
        prep_seconds = perf_counter() - prep_started
        db.execute("CREATE TEMP TABLE missed(left_id TEXT,right_id TEXT, score REAL,PRIMARY KEY(left_id,right_id)) WITHOUT ROWID")
        quality = {}
        for side in (0,1):
            filled,typos=db.execute("SELECT count(*),sum(raw LIKE '%.tset') FROM observation WHERE side=? AND field=1",(side,)).fetchone()
            quality[("left","right")[side]]=dict(rows=SIZE,missing_email=SIZE-filled,email_domain_typos=typos)
        repeated = db.execute("SELECT count(*),sum(nl) FROM frequency WHERE field=0 AND nl>1").fetchone()
        quality["left_names_shared_by_different_people"]=repeated[0]
        quality["left_people_with_shared_name"]=repeated[1]
        expected_quality = {
            "left": dict(rows=SIZE,missing_email=55_335,email_domain_typos=23_260),
            "right": dict(rows=SIZE,missing_email=110_557,email_domain_typos=72_411),
            "left_names_shared_by_different_people": 241_695,
            "left_people_with_shared_name": 824_162,
        }
        if quality != expected_quality:
            raise ValueError(f"Синтетический источник отличается от контрольного: {quality}")
        print("Построен общий индекс",flush=True)
        measurements=list(prior.get("variants", []))
        completed={item["key"] for item in measurements}
        for key,label,rules,name_blocking in configurations:
            if key in completed:
                continue
            print(f"Начат {key}",flush=True)
            started=perf_counter()
            with PeakMemory() as memory:
                metrics,_,_,named=evaluate(
                    db,rules,truth,name_part_blocking=name_blocking)
            if key == "baseline" and (metrics["true_accepted"], metrics["false_accepted"]) != (290_322, 936):
                raise ValueError("База не совпала с контрольными 290322/936 автосовпадениями")
            measurement=dict(key=key,label=label,rules=asdict(rules),metrics=metrics,
                             elapsed_seconds=round(perf_counter()-started,3),
                             **memory.report(),examples=named)
            measurements.append(measurement)
            completed.add(key)
            partial=dict(ground_truth_sha256=digest,expected_pairs=OVERLAP+DUPLICATES,
                         input_rows=input_hashes,environment=versions(),
                         preparation=dict(source_read_seconds=round(read_seconds,3),
                                          index_seconds=round(index_seconds,3),
                                          total_seconds=round(prep_seconds,3)),
                         variants=measurements)
            (folder/"comparison.partial.json").write_text(
                json.dumps(partial,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
            print(f"Завершён {key}: {metrics['true_accepted']} верных / "
                  f"{metrics['false_accepted']} ложных, {metrics['scored_pairs']} пар, "
                  f"{measurement['elapsed_seconds']} с",flush=True)

    partial=dict(ground_truth_sha256=digest,expected_pairs=OVERLAP+DUPLICATES,
                 input_rows=input_hashes,environment=versions(),
                 preparation=dict(source_read_seconds=round(read_seconds,3),
                                  index_seconds=round(index_seconds,3),
                                  total_seconds=round(prep_seconds,3)),
                 variants=measurements)
    (folder/"comparison.partial.json").write_text(
        json.dumps(partial,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    report=finalize_partial(folder,partial)
    print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path)
    parser.add_argument("postgres_profile",type=Path,nargs="?")
    parser.add_argument("mysql_profile",type=Path,nargs="?")
    parser.add_argument("--resume",action="store_true",help="продолжить после сохранённого варианта")
    args=parser.parse_args()
    if bool(args.postgres_profile) != bool(args.mysql_profile):
        parser.error("Передайте оба профиля PostgreSQL и MySQL либо ни одного")
    profiles = ((args.postgres_profile,args.mysql_profile) if args.postgres_profile else None)
    run(args.folder,profiles,resume=args.resume)
