"""Сводить метрики нескольких правил на размеченных наборах и группах сущностей.

Манифест JSON содержит datasets[] с полями:
  name, truth, groups, group_definitions, runs[]
Truth CSV: left_id,right_id. Groups CSV: left_id,group (несколько строк на ID допустимы).
Предсказания CSV: left_id,right_id,status. Любой статус принимается, метрики считают accepted.
Все пути в манифесте относительны к нему. Группы могут пересекаться.
"""
import argparse
import csv
import gzip
import hashlib
import json
import os
import platform
import subprocess
from collections import Counter, defaultdict
from pathlib import Path


FORMAT_VERSION = 1
ACCEPTED = "accepted"
PAIR_STATUSES = {"accepted", "review", "below_threshold"}


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_csv(path, required):
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames is None or not set(required) <= set(reader.fieldnames):
            raise ValueError(f"{path}: ожидаются столбцы {', '.join(required)}")
        yield from reader


def load_truth(path):
    pairs = set()
    by_left = Counter()
    for row in read_csv(path, ("left_id", "right_id")):
        pair = row["left_id"], row["right_id"]
        if not all(pair) or pair in pairs:
            raise ValueError(f"{path}: пустая или повторная истинная пара {pair}")
        pairs.add(pair)
        by_left[pair[0]] += 1
    if not pairs:
        raise ValueError(f"{path}: разметка не содержит пар")
    return pairs, by_left


def load_groups(path, definitions):
    groups = defaultdict(set, {name: set() for name in definitions})
    for row in read_csv(path, ("left_id", "group")):
        left, name = row["left_id"], row["group"]
        if not left or not name:
            raise ValueError(f"{path}: пустой ID или имя группы")
        if name not in definitions:
            raise ValueError(f"{path}: группа {name!r} не описана в group_definitions")
        groups[name].add(left)
    return groups


def load_predictions(path):
    predictions = {}
    for row in read_csv(path, ("left_id", "right_id", "status")):
        pair = row["left_id"], row["right_id"]
        if not all(pair) or not row["status"] or pair in predictions:
            raise ValueError(f"{path}: пустая или повторная запись результата {pair}")
        if row["status"] not in PAIR_STATUSES:
            raise ValueError(f"{path}: неизвестный статус пары {row['status']!r}; "
                             f"допустимы {', '.join(sorted(PAIR_STATUSES))}")
        predictions[pair] = row["status"]
    return predictions


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def ensure_output_distinct(output_path, input_path):
    if output_path is None:
        return
    output = Path(output_path)
    source = Path(input_path)
    same = output.resolve() == source.resolve()
    if not same and output.exists() and source.exists():
        same = os.path.samefile(output, source)
    if same:
        raise ValueError(f"Файл отчёта совпадает с входным файлом: {input_path}")


def update_untracked_hash(digest, raw_path, path):
    size = path.stat().st_size
    digest.update(b"U" + len(raw_path).to_bytes(8, "big") + raw_path + size.to_bytes(8, "big"))
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)


def score(truth, predictions, group_ids):
    accepted = {pair for pair, status in predictions.items() if status == ACCEPTED}
    tp_pairs = truth & accepted
    fp_pairs = accepted - truth
    all_left = {left for left, _ in truth} | {left for left, _ in accepted}
    memberships = {left for left in all_left if left in group_ids}
    tp = sum(left in group_ids for left, _ in tp_pairs)
    fp = sum(left in group_ids for left, _ in fp_pairs)
    positives = sum(left in group_ids for left, _ in truth)
    return dict(positive_pairs=positives, true_positive=tp, false_positive=fp,
                false_negative=positives - tp,
                precision=dict(numerator=tp, denominator=tp + fp, value=ratio(tp, tp + fp)),
                recall=dict(numerator=tp, denominator=positives, value=ratio(tp, positives)),
                group_entities=len(group_ids), evaluated_left_entities=len(memberships))


def program_version(root, excluded_paths=()):
    try:
        root = Path(subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                                   check=True, capture_output=True, text=True).stdout.strip())
        revision = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                  check=True, capture_output=True, text=True).stdout.strip()
        excluded = set()
        for path in excluded_paths:
            try:
                excluded.add(Path(path).resolve().relative_to(root.resolve()).as_posix())
            except ValueError:
                continue
        command = ["git", "-C", str(root), "diff", "--binary", "HEAD", "--", "."]
        command.extend(f":(exclude,literal){path}" for path in sorted(excluded))
        diff = subprocess.Popen(command, stdout=subprocess.PIPE)
        diff_hash = hashlib.sha256()
        diff_size = 0
        changed = False
        while chunk := diff.stdout.read(1024 * 1024):
            diff_hash.update(chunk)
            diff_size += len(chunk)
            changed = True
        if diff.wait():
            raise subprocess.CalledProcessError(diff.returncode, command)
        patch_hash = hashlib.sha256()
        patch_hash.update(b"D" + diff_size.to_bytes(8, "big") + diff_hash.digest())
        untracked = subprocess.run(["git", "-C", str(root), "ls-files", "--others",
                                    "--exclude-standard", "-z"],
                                   check=True, capture_output=True).stdout
        for raw_path in sorted(filter(None, untracked.split(b"\0"))):
            path = Path(root) / raw_path.decode("utf-8", errors="surrogateescape")
            if Path(raw_path.decode("utf-8", errors="surrogateescape")).as_posix() in excluded:
                continue
            changed = True
            update_untracked_hash(patch_hash, raw_path, path)
    except (OSError, subprocess.CalledProcessError):
        revision = None
        patch_hash = hashlib.sha256()
        dirty = None
    else:
        dirty = changed
    return dict(revision=revision, working_tree_dirty=dirty,
                working_tree_patch_sha256=patch_hash.hexdigest(),
                python=platform.python_version(), evaluator_format=FORMAT_VERSION)


def evaluate_manifest(manifest_path, output_path=None):
    manifest_path = Path(manifest_path).resolve()
    ensure_output_distinct(output_path, manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("format_version") != FORMAT_VERSION:
        raise ValueError(f"Поддерживается format_version={FORMAT_VERSION}")
    datasets = manifest.get("datasets")
    if not isinstance(datasets, list) or not datasets:
        raise ValueError("В манифесте нужен непустой список datasets")
    report_sets = []
    inputs = {"manifest": {"path": manifest_path.name, "sha256": sha256(manifest_path)}}
    excluded_paths = [manifest_path, output_path] if output_path is not None else [manifest_path]
    names = set()
    for dataset in datasets:
        name = dataset.get("name")
        if not name or name == "manifest" or name in names:
            raise ValueError(f"Пустое или повторное имя набора: {name!r}")
        names.add(name)
        definitions = dataset.get("group_definitions", {})
        if not isinstance(definitions, dict) or not definitions or any(
                not isinstance(key, str) or not key or not isinstance(value, str) or not value
                for key, value in definitions.items()):
            raise ValueError(f"{name}: group_definitions должен содержать имена и описания групп")
        truth_path = (manifest_path.parent / dataset["truth"]).resolve()
        groups_path = (manifest_path.parent / dataset["groups"]).resolve()
        data_path = (manifest_path.parent / dataset["data"]).resolve()
        for path in (data_path, truth_path, groups_path):
            ensure_output_distinct(output_path, path)
        truth, links_by_left = load_truth(truth_path)
        groups = load_groups(groups_path, definitions)
        excluded_paths.extend((data_path, truth_path, groups_path))
        inputs[name] = {"data": {"path": dataset["data"], "sha256": sha256(data_path)},
                        "truth": {"path": dataset["truth"], "sha256": sha256(truth_path)},
                        "groups": {"path": dataset["groups"], "sha256": sha256(groups_path)}}
        duplicate_ids = {left for left, count in links_by_left.items() if count > 1}
        if "duplicate_left_id" in definitions:
            listed = groups.get("duplicate_left_id", set())
            if listed != duplicate_ids:
                raise ValueError(f"{name}: группа duplicate_left_id должна совпадать с truth; "
                                 f"не хватает {len(duplicate_ids-listed)}, лишних {len(listed-duplicate_ids)}")
        run_reports = []
        configs = dataset.get("runs")
        if not isinstance(configs, list) or not configs:
            raise ValueError(f"{name}: нужен непустой список runs")
        config_names = set()
        for config in configs:
            config_name = config.get("name")
            if not config_name or config_name in config_names:
                raise ValueError(f"{name}: пустое или повторное имя конфигурации {config_name!r}")
            if config_name in {"data", "truth", "groups"}:
                raise ValueError(f"{name}: имя конфигурации зарезервировано: {config_name}")
            rules = config.get("rules")
            if not isinstance(rules, dict) or not rules:
                raise ValueError(f"{name}/{config_name}: в манифесте нужен непустой объект rules")
            config_names.add(config_name)
            predictions_path = (manifest_path.parent / config["predictions"]).resolve()
            ensure_output_distinct(output_path, predictions_path)
            predictions = load_predictions(predictions_path)
            excluded_paths.append(predictions_path)
            run_input = {"path": config["predictions"], "sha256": sha256(predictions_path)}
            inputs[name][config_name] = run_input
            by_group = {group: score(truth, predictions, ids) for group, ids in sorted(groups.items())}
            overall_ids = {left for left, _ in truth} | {
                left for (left, _), status in predictions.items() if status == ACCEPTED
            }
            run_reports.append(dict(name=config_name, rules=rules,
                                    overall=score(truth, predictions, overall_ids),
                                    groups=by_group,
                                    predictions=len(predictions),
                                    status_counts=dict(sorted(Counter(predictions.values()).items())),
                                    accepted=sum(s == ACCEPTED for s in predictions.values()),
                                    truth_pairs_without_result=len(truth - predictions.keys())))
        report_sets.append(dict(name=name, version=dataset.get("version"),
                                group_definitions=definitions,
                                truth_pairs=len(truth), left_entities_with_truth=len(links_by_left),
                                duplicate_left_entities=len(duplicate_ids),
                                group_intersections={a: {b: len(ga & gb) for b, gb in sorted(groups.items())}
                                                     for a, ga in sorted(groups.items())},
                                runs=run_reports))
    return dict(format_version=FORMAT_VERSION, program=program_version(manifest_path.parent, excluded_paths),
                evaluator_sha256=sha256(Path(__file__)), inputs=inputs, datasets=report_sets)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    report = evaluate_manifest(args.manifest, output_path=args.output)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                           encoding="utf-8")
    print(f"Отчёт записан: {args.output}")


if __name__ == "__main__":
    main()
