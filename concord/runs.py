"""Сохранение объяснимого результата одного запуска."""
from collections import Counter
from contextlib import closing
from dataclasses import asdict
import errno
from hashlib import sha256
from itertools import chain, islice
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

from .matching import match_in_database
from .run_snapshot import VERSION, seal_snapshot, snapshot_name


SAMPLE_ROWS = 128
MINIMUM_ESTIMATE_BYTES = 8 * 1024 * 1024
INDEX_MULTIPLIER = 6
PER_ROW_OVERHEAD_BYTES = 256


class InsufficientSpaceError(ValueError):
    """The output directory cannot safely hold an estimated run."""


def _format_bytes(value):
    amount = float(value)
    for unit in ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ"):
        if amount < 1024 or unit == "ТиБ":
            return f"{amount:.1f} {unit}" if unit != "Б" else f"{int(amount)} Б"
        amount /= 1024


def _sample(stream):
    source = iter(stream)
    sample = list(islice(source, SAMPLE_ROWS))
    return sample, chain(sample, source)


def _estimate_rows(sample, source_bytes):
    average = _average_row_bytes(sample)
    if average <= 0:
        return 0
    return max(len(sample), int(source_bytes / average + 0.5))


def _average_row_bytes(sample):
    if not sample:
        return 0
    return sum(len((json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
               for row in sample) / len(sample)


def _disk_full(exc):
    if isinstance(exc, OSError):
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)) or getattr(exc, "winerror", None) in (39, 112):
            return True
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, "sqlite_errorcode", None)
        if isinstance(code, int) and code & 0xFF == sqlite3.SQLITE_FULL:
            return True
    message = str(exc).casefold()
    return any(marker in message for marker in ("no space left", "disk is full", "database or disk is full"))


def _space_preflight(destination, left_sample, right_sample, estimated_rows):
    if estimated_rows is None:
        estimated_rows = {}
    counts = {}
    for side, sample in (("left", left_sample), ("right", right_sample)):
        value = estimated_rows.get(side)
        if value is None:
            value = len(sample)
        if type(value) is not int or value < 0:
            raise ValueError(f"Некорректная оценка числа записей для {side}")
        counts[side] = value

    data_bytes = sum(counts[side] * _average_row_bytes(sample)
                     for side, sample in (("left", left_sample), ("right", right_sample)))
    required = max(MINIMUM_ESTIMATE_BYTES,
                   int(data_bytes * INDEX_MULTIPLIER
                       + sum(counts.values()) * PER_ROW_OVERHEAD_BYTES))
    available = shutil.disk_usage(destination.parent).free
    estimate = dict(approximate=True, required_bytes=required, available_bytes=available,
                    estimated_rows=counts,
                    sample_rows={"left": len(left_sample), "right": len(right_sample)})
    return estimate


def _preflight_message(destination, estimate):
    return (f"Оценка места приблизительная: для запуска в каталоге {destination.parent} "
            f"нужно около {_format_bytes(estimate['required_bytes'])}, доступно "
            f"{_format_bytes(estimate['available_bytes'])}. Освободите место или выберите "
            "другой каталог и повторите запуск.")


def write_record(stream, data, checksum):
    line = (json.dumps(data, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    stream.write(line)
    checksum.update(line)


def export_run(destination, left, right, rules, sources, *, estimated_rows=None, source_bytes=None,
               on_preflight=None, on_progress=None):
    """Сохранить результат нового запуска и вернуть счётчики по статусам."""
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError(f"Файл уже существует: {destination}")
    left_sample, left = _sample(left)
    right_sample, right = _sample(right)
    estimated_rows = dict(estimated_rows or {})
    source_bytes = source_bytes or {}
    for side, sample in (("left", left_sample), ("right", right_sample)):
        if side not in estimated_rows and side in source_bytes:
            estimated_rows[side] = _estimate_rows(sample, source_bytes[side])
    estimate = _space_preflight(destination, left_sample, right_sample, estimated_rows)
    if on_preflight is not None:
        on_preflight(estimate)
    if estimate["available_bytes"] < estimate["required_bytes"]:
        raise InsufficientSpaceError(_preflight_message(destination, estimate))
    snapshot_id = uuid4().hex
    header = dict(type="run", version=1, rules=asdict(rules), sources=sources,
                  diagnostics={"version": VERSION, "id": snapshot_id},
                  space_estimate=estimate)
    checksum = sha256()
    counts = Counter()
    if on_progress is not None:
        on_progress(dict(stage="starting"))
    try:
        with TemporaryDirectory(prefix=".concord-run-", dir=destination.parent) as tmp:
            index = Path(tmp) / snapshot_name(snapshot_id)
            report = Path(tmp) / "result.jsonl"
            index.touch(mode=0o600)
            report.touch(mode=0o600)
            local_files = (index, report, Path(str(index) + "-journal"),
                           Path(str(index) + "-wal"), Path(str(index) + "-shm"))
            if on_progress is not None:
                on_progress(dict(stage="reading_left", local_files=local_files))
            with closing(sqlite3.connect(index)) as db, report.open("wb") as output:
                write_record(output, header, checksum)
                for row in match_in_database(db, left, right, rules, record_misses=True,
                                             on_progress=on_progress, local_files=local_files):
                    counts[row["status"]] += 1
                    write_record(output, {"type": "result", **row}, checksum)
                seal_snapshot(db, header, checksum.hexdigest())
            if on_progress is not None:
                on_progress(dict(stage="publishing", local_files=local_files))
            # Публикация JSONL последней гарантирует, что его снимок уже на месте.
            snapshot = destination.parent / index.name
            os.link(index, snapshot)
            try:
                os.link(report, destination)
            except BaseException:
                snapshot.unlink()
                raise
    except FileExistsError:
        # Другой запуск мог опубликовать тот же путь после начальной проверки.
        raise
    except (OSError, sqlite3.Error) as exc:
        if _disk_full(exc):
            try:
                available = shutil.disk_usage(destination.parent).free
            except OSError:
                available = None
            free = f" Доступно сейчас {_format_bytes(available)}." if available is not None else ""
            raise InsufficientSpaceError(
                f"Во время запуска закончилось место для записи в {destination.parent}.{free} "
                "Незавершённый результат не опубликован; предыдущие запуски не изменены. "
                "Освободите место и повторите запуск."
            ) from exc
        if isinstance(exc, OSError):
            raise OSError(f"Не удалось завершить запуск в каталоге {destination.parent}: {exc}. "
                           "Незавершённый результат не опубликован.") from exc
        raise
    if on_progress is not None:
        on_progress(dict(stage="completed", local_files=(destination, snapshot)))
    return counts
