from hashlib import sha256
import json
import sqlite3
from tempfile import TemporaryDirectory


AUTOMATIC_STATUSES = ("not_candidate", "below_threshold", "review", "accepted")


def _key(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _update(checksum, *values):
    for value in values:
        data = str(value).encode("utf-8")
        checksum.update(len(data).to_bytes(8, "big"))
        checksum.update(data)


def _projection(run):
    return json.dumps(dict(
        sources=run.header.get("sources", {}),
        left_id=run.rules.left_id,
        right_id=run.rules.right_id,
        fields=sorted((field.left, field.right) for field in run.rules.fields),
    ), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fingerprint(run):
    checksum = sha256()
    _update(checksum, _projection(run))
    for side, entity_id in run.snapshot.execute("SELECT side,id FROM entity ORDER BY side,id"):
        _update(checksum, "entity", side, entity_id)
    fields = [(field.left, field.right) for field in run.rules.fields]
    values = [sha256() for field in fields]
    for side, entity_id, field, raw in run.snapshot.execute("""
        SELECT side,id,field,raw FROM observation
        GROUP BY side,id,field,raw ORDER BY side,id,field,raw
    """):
        _update(values[field], side, entity_id, raw)
    for field, value in sorted(zip(fields, values)):
        _update(checksum, "field", field[0], field[1], value.hexdigest())
    return checksum.hexdigest()


def _snapshot_version(run):
    return run.snapshot.execute("SELECT version FROM snapshot_metadata").fetchone()[0]


def _automatic_rows(run):
    for (body,) in run.db.execute("SELECT body FROM result WHERE status IN ('accepted','review') ORDER BY n"):
        row = json.loads(body)
        yield _key(row["left_id"]), _key(row["right_id"]), row["status"]
    for left_key, right_key in run.snapshot.execute("SELECT left_id,right_id FROM missed ORDER BY left_id,right_id"):
        yield left_key, right_key, "below_threshold"


class RunComparison:
    def __init__(self, before, after):
        self.folder = None
        self.db = None
        self.compatible = False
        self.complete = False
        self.messages = ()
        self.unknown_count = 0
        if before.snapshot is None or after.snapshot is None:
            missing = []
            if before.snapshot is None:
                missing.append("первого")
            if after.snapshot is None:
                missing.append("второго")
            self.messages = ("Нельзя сравнить запуски: нет диагностического снимка " + " и ".join(missing) + " запуска",)
            return
        try:
            if _fingerprint(before) != _fingerprint(after):
                self.messages = ("Нельзя сравнить запуски: сохранённые исходные данные или проекция полей различаются",)
                return
            self._build(before, after, _snapshot_version(before), _snapshot_version(after))
        except sqlite3.Error:
            self.close()
            self.messages = ("Нельзя прочитать сохранённые данные для сравнения",)

    def _build(self, before, after, before_version, after_version):
        self.folder = TemporaryDirectory(prefix="concord-comparison-")
        self.db = sqlite3.connect(self.folder.name + "/comparison.sqlite3")
        self.db.execute("""CREATE TABLE pair (
            left_key TEXT NOT NULL, right_key TEXT NOT NULL,
            before_status TEXT, after_status TEXT,
            PRIMARY KEY(left_key,right_key)
        ) WITHOUT ROWID""")
        self._insert(before, "before_status")
        self._insert(after, "after_status")
        if before_version >= 2:
            self.db.execute("UPDATE pair SET before_status='not_candidate' WHERE before_status IS NULL")
        if after_version >= 2:
            self.db.execute("UPDATE pair SET after_status='not_candidate' WHERE after_status IS NULL")
        self.db.execute("CREATE INDEX transition_page ON pair(before_status,after_status,left_key,right_key)")
        self.unknown_count, = self.db.execute("""
            SELECT COUNT(*) FROM pair WHERE before_status IS NULL OR after_status IS NULL
        """).fetchone()
        self.compatible = True
        self.complete = self.unknown_count == 0
        messages = []
        if before_version == 1 or after_version == 1:
            messages.append("Снимок версии 1 не сохраняет все сравнения ниже порога для уже сопоставленных ID")
        if self.unknown_count:
            messages.append(f"Для {self.unknown_count} пар нельзя установить полный переход статуса")
        self.messages = tuple(messages)

    def _insert(self, run, column):
        query = f"""INSERT INTO pair(left_key,right_key,{column}) VALUES (?,?,?)
            ON CONFLICT(left_key,right_key) DO UPDATE SET {column}=excluded.{column}"""
        self.db.executemany(query, _automatic_rows(run))

    def transition_counts(self):
        if self.db is None:
            return {}
        return {(before, after): count for before, after, count in self.db.execute("""
            SELECT before_status,after_status,COUNT(*) FROM pair
            WHERE before_status IS NOT NULL AND after_status IS NOT NULL
            GROUP BY before_status,after_status ORDER BY before_status,after_status
        """)}

    def page(self, before_status, after_status, page=1, page_size=50):
        if before_status not in AUTOMATIC_STATUSES or after_status not in AUTOMATIC_STATUSES:
            raise ValueError("Неизвестный статус перехода")
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 500:
            raise ValueError("Некорректная страница сравнения")
        if self.db is None:
            return [], False
        rows = self.db.execute("""
            SELECT left_key,right_key FROM pair WHERE before_status=? AND after_status=?
            ORDER BY left_key,right_key LIMIT ? OFFSET ?
        """, (before_status, after_status, page_size + 1, (page - 1) * page_size)).fetchall()
        return [dict(left_id=json.loads(left), right_id=json.loads(right),
                     before=before_status, after=after_status) for left, right in rows[:page_size]], len(rows) > page_size

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        if self.folder is not None:
            self.folder.cleanup()
            self.folder = None
