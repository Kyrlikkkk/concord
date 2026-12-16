from hashlib import sha256
import json
from pathlib import Path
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
        yield _key(row["left_id"]), _key(row["right_id"]), row["status"], body
    for left_key, right_key, score in run.snapshot.execute("SELECT left_id,right_id,score FROM missed ORDER BY left_id,right_id"):
        yield left_key, right_key, "below_threshold", json.dumps(dict(score=score, reason="below_review_threshold"))


def truth_signature(path):
    if not path:
        return None
    raw_path = Path(path).expanduser()
    if raw_path.is_symlink():
        raise ValueError("Выберите существующий файл независимой разметки")
    try:
        path = raw_path.resolve(strict=True)
    except OSError as exc:
        raise ValueError("Выберите существующий файл независимой разметки") from exc
    if not path.is_file():
        raise ValueError("Выберите существующий файл независимой разметки")
    checksum = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return str(path), checksum.hexdigest()


class RunComparison:
    def __init__(self, before, after, truth_path=None):
        self.folder = None
        self.db = None
        self.compatible = False
        self.complete = False
        self.messages = ()
        self.unknown_count = 0
        self.truth_signature = truth_signature(truth_path)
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
            if self.truth_signature is not None:
                self._load_truth(self.truth_signature[0])
        except sqlite3.Error:
            self.close()
            self.messages = ("Нельзя прочитать сохранённые данные для сравнения",)
        except (OSError, ValueError):
            self.close()
            raise

    def _build(self, before, after, before_version, after_version):
        self.folder = TemporaryDirectory(prefix="concord-comparison-")
        # Запросы истории выполняются в разных потоках под общей блокировкой Workspace.
        self.db = sqlite3.connect(self.folder.name + "/comparison.sqlite3", check_same_thread=False)
        self.db.execute("""CREATE TABLE pair (
            left_key TEXT NOT NULL, right_key TEXT NOT NULL,
            before_status TEXT, after_status TEXT, before_body TEXT, after_body TEXT,
            truth TEXT NOT NULL DEFAULT 'unknown',
            PRIMARY KEY(left_key,right_key)
        ) WITHOUT ROWID""")
        self._insert(before, "before_status")
        self._insert(after, "after_status")
        if before_version >= 2:
            self.db.execute("UPDATE pair SET before_status='not_candidate' WHERE before_status IS NULL")
        if after_version >= 2:
            self.db.execute("UPDATE pair SET after_status='not_candidate' WHERE after_status IS NULL")
        self.db.execute("CREATE INDEX transition_page ON pair(before_status,after_status,truth,left_key,right_key)")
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
        body = column.replace("status", "body")
        query = f"""INSERT INTO pair(left_key,right_key,{column},{body}) VALUES (?,?,?,?)
            ON CONFLICT(left_key,right_key) DO UPDATE SET {column}=excluded.{column},{body}=excluded.{body}"""
        self.db.executemany(query, _automatic_rows(run))

    def _load_truth(self, path):
        self.db.execute("CREATE TEMP TABLE truth_import(left_key TEXT, right_key TEXT, truth TEXT, PRIMARY KEY(left_key,right_key)) WITHOUT ROWID")
        try:
            with Path(path).open(encoding="utf-8") as stream:
                for number, line in enumerate(stream, 1):
                    if len(line.encode("utf-8")) > 1024 * 1024:
                        raise ValueError(f"Строка {number} независимой разметки слишком велика")
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise ValueError(f"Некорректный JSON в строке {number} независимой разметки") from exc
                    if not isinstance(item, dict) or set(item) != {"left_id", "right_id", "correct"}:
                        raise ValueError(f"Строка {number} независимой разметки должна содержать left_id, right_id и correct")
                    left, right, correct = item["left_id"], item["right_id"], item["correct"]
                    if type(left) not in (str, int) or type(right) not in (str, int) or type(correct) is not bool:
                        raise ValueError(f"Некорректные типы в строке {number} независимой разметки")
                    key = _key(left), _key(right)
                    label = "correct" if correct else "false"
                    old = self.db.execute("SELECT truth FROM truth_import WHERE left_key=? AND right_key=?", key).fetchone()
                    if old is not None and old[0] != label:
                        raise ValueError("Независимая разметка содержит противоречивые метки одной пары")
                    self.db.execute("INSERT OR IGNORE INTO truth_import VALUES (?,?,?)", (*key, label))
            self.db.execute("""UPDATE pair SET truth=(
                SELECT truth FROM truth_import
                WHERE truth_import.left_key=pair.left_key AND truth_import.right_key=pair.right_key
            ) WHERE EXISTS (
                SELECT 1 FROM truth_import
                WHERE truth_import.left_key=pair.left_key AND truth_import.right_key=pair.right_key
            )""")
        finally:
            self.db.execute("DROP TABLE IF EXISTS truth_import")

    def _conditions(self, before=None, after=None, truth="", query=""):
        if before is not None and before not in AUTOMATIC_STATUSES:
            raise ValueError("Неизвестный статус перехода")
        if after is not None and after not in AUTOMATIC_STATUSES:
            raise ValueError("Неизвестный статус перехода")
        if truth not in ("", "correct", "false", "unknown"):
            raise ValueError("Неизвестный фильтр независимой разметки")
        conditions, values = ["before_status IS NOT NULL", "after_status IS NOT NULL"], []
        if before is not None:
            conditions.append("before_status=?")
            values.append(before)
        if after is not None:
            conditions.append("after_status=?")
            values.append(after)
        if truth:
            conditions.append("truth=?")
            values.append(truth)
        if query:
            keys = [json.dumps(query, ensure_ascii=False)]
            try:
                number = int(query)
            except ValueError:
                pass
            else:
                if str(number) == query:
                    keys.append(str(number))
            marks = ",".join("?" for key in keys)
            conditions.append(f"(left_key IN ({marks}) OR right_key IN ({marks}))")
            values.extend(keys + keys)
        return " WHERE " + " AND ".join(conditions), values

    def transition_counts(self, truth="", query=""):
        if self.db is None:
            return {}
        where, values = self._conditions(truth=truth, query=query)
        return {(before, after): count for before, after, count in self.db.execute("""
            SELECT before_status,after_status,COUNT(*) FROM pair
        """ + where + """
            GROUP BY before_status,after_status ORDER BY before_status,after_status
        """, values)}

    def page(self, before_status, after_status, page=1, page_size=50, truth="", query="", details=False):
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 500:
            raise ValueError("Некорректная страница сравнения")
        if self.db is None:
            return [], False
        where, values = self._conditions(before_status, after_status, truth, query)
        rows = self.db.execute("""
            SELECT left_key,right_key,before_body,after_body,truth FROM pair
        """ + where + " ORDER BY left_key,right_key LIMIT ? OFFSET ?",
                               [*values, page_size + 1, (page - 1) * page_size]).fetchall()
        if not details:
            return [dict(left_id=json.loads(left), right_id=json.loads(right), before=before_status, after=after_status)
                    for left, right, _, _, _ in rows[:page_size]], len(rows) > page_size
        return [dict(left_id=json.loads(left), right_id=json.loads(right), before=before_status, after=after_status,
                     before_result=json.loads(before_body) if before_body else None,
                     after_result=json.loads(after_body) if after_body else None, truth=label)
                for left, right, before_body, after_body, label in rows[:page_size]], len(rows) > page_size

    def total(self, before_status, after_status, truth="", query=""):
        if self.db is None:
            return 0
        where, values = self._conditions(before_status, after_status, truth, query)
        return self.db.execute("SELECT COUNT(*) FROM pair" + where, values).fetchone()[0]

    def rows(self, before_status, after_status, truth="", query=""):
        if self.db is None:
            return ()
        where, values = self._conditions(before_status, after_status, truth, query)
        records = self.db.execute("""
            SELECT left_key,right_key,before_body,after_body,truth FROM pair
        """ + where + " ORDER BY left_key,right_key", values)
        return (dict(left_id=json.loads(left), right_id=json.loads(right), before=before_status, after=after_status,
                     before_result=json.loads(before_body) if before_body else None,
                     after_result=json.loads(after_body) if after_body else None, truth=label)
                for left, right, before_body, after_body, label in records)

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        if self.folder is not None:
            self.folder.cleanup()
            self.folder = None
