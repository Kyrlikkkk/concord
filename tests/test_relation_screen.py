from contextlib import closing
from html.parser import HTMLParser
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from concord.new_screen import create_run
from concord.source_connect import inspect_page
from concord.sources.profile import Profile
from concord.suggest_screen import suggest_page
from concord.viewer import detail_page
from concord.workspace import Workspace


class Inputs(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.data = {}
        self.feed(body)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("type") in ("hidden", "checkbox"):
            self.data.setdefault(attrs["name"], []).append(attrs["value"])


@unittest.skipUnless(importlib.util.find_spec("sqlalchemy"), "Нужны requirements-db.txt")
class RelationScreenTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = sqlite3.connect(self.root / "data.db")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE people(person_id TEXT PRIMARY KEY, area INTEGER);
            CREATE TABLE contacts(owner_id TEXT, region INTEGER, email TEXT);
            INSERT INTO people VALUES ('001', 1), ('002', 1), ('003', 2);
            INSERT INTO contacts VALUES ('001', 1, 'ira@example.test'), ('001', 1, 'ira@work.test'),
                                        ('003', 2, 'lev@example.test');
            CREATE TABLE registry(id INTEGER PRIMARY KEY, email TEXT);
            INSERT INTO registry VALUES (11, 'ira@work.test'), (13, 'lev@example.test');
        """)
        self.form = dict(side=["left"], mode=["direct"], database=[str(self.root / "data.db")],
                         driver=["sqlite"], table=["people"], password=["SECRET"],
                         relation_target=["new:contacts"], relation_id=["person_id"],
                         relation_from=["person_id"], relation_to=["owner_id"], relation_field=["email"])

    def submit(self, intent, **fields):
        page = inspect_page({**self.form, **fields, "intent": [intent]}, "token", self.root)
        self.assertNotIn("SECRET", page)
        return page

    def test_preview_save_reopen_match_and_explain(self):
        self.assertIn('value="new:contacts"', self.submit("inspect"))
        self.assertNotIn("confirm_relation", self.submit("relation"))
        preview = self.submit("preview_relation")
        for key, count, values in (("001", 2, "ira@example.test<br>ira@work.test"),
                                   ("002", 0, "—"), ("003", 1, "lev@example.test")):
            self.assertIn(f'<td>&quot;{key}&quot;</td><td>{count}</td><td>{values}</td>', preview)
        self.assertFalse((self.root / ".concord-profiles").exists())
        hidden = Inputs(preview).data
        saved = self.submit("confirm_relation", **hidden)
        self.assertIn("Профиль сохранён", saved)
        self.assertIn('value="main.people.person_id" selected', saved)
        self.submit("confirm_relation", **hidden)
        path, = (self.root / ".concord-profiles").glob("*.json")
        self.assertNotIn("SECRET", path.read_text())
        self.assertEqual(Profile.load(path).relations, [
            {"from_table": "people", "from": ["person_id"], "to_table": "contacts", "to": ["owner_id"]}])
        reopened = inspect_page(dict(profile=[str(path)]), "token", self.root)
        self.assertIn("people (person_id) → contacts (owner_id)", reopened)
        right = self.root / "right.json"
        right.write_text(json.dumps(dict(driver="sqlite", database="data.db", schema="main", table="registry")))
        form = dict(left_path=[str(path)], right_path=[str(right)], left_kind=["profile"], right_kind=["profile"],
                    left_id=["main.people.person_id"], right_id=["main.registry.id"], review=["65"], accept=["85"])
        data = Inputs(suggest_page(None, form, "token")).data
        choice = next(v for v in data["choice"] if json.loads(v)[1]["left"] == "main.people.contacts.email")
        index, _ = json.loads(choice)
        data.update({"choice": [choice], f"mode_{index}": ["text"], f"weight_{index}": ["1"]})
        with closing(Workspace(None, self.root)) as workspace:
            result = create_run(workspace, None, data)
        with closing(Workspace(result, self.root)) as workspace:
            run = workspace.open(result)
            pairs = [(n, json.loads(row)) for n, row in run.db.execute("SELECT n,body FROM result")]
            self.assertEqual({r["left_id"]: r["right_id"] for _, r in pairs}, {"001": 11, "002": None, "003": 13})
            n = next(n for n, r in pairs if r["left_id"] == "001")
            card = detail_page(run.db, run.rules, n, run.header)
            self.assertIn("people (person_id) → contacts (owner_id) → contacts.email", card)
            self.assertIn("ira@work.test", card)

    def test_empty_and_bounded_examples(self):
        self.db.executescript("DELETE FROM contacts;")
        self.assertIn("связанных записей не найдено", self.submit("preview_relation"))
        self.db.executemany("INSERT INTO contacts VALUES ('001', 1, ?)", [(f"<{i}>",) for i in range(8)])
        self.db.commit()
        preview = self.submit("preview_relation")
        self.assertIn("<td>8</td>", preview)
        self.assertIn("&lt;0&gt;", preview)
        self.assertNotIn("&lt;5&gt;", preview)
        self.assertIn("Ещё 3", preview)
        self.db.executescript("DELETE FROM people;")
        self.assertIn("Основная таблица пуста", self.submit("preview_relation"))

    def test_compound_key_changed_after_preview_and_invalid_column(self):
        self.db.executescript("INSERT INTO contacts VALUES ('001', 2, 'other@example.test');")
        self.assertEqual(self.submit("add_key").count('name="relation_from"'), 2)
        preview = self.submit("preview_relation")
        self.assertIn("other@example.test", preview)
        self.form.update(relation_from=["person_id", "area"], relation_to=["owner_id", "region"])
        changed = self.submit("confirm_relation", **Inputs(preview).data)
        self.assertIn("Проверьте новые примеры", changed)
        self.assertNotIn("other@example.test", changed)
        self.assertEqual(self.submit("remove_key").count('name="relation_from"'), 1)
        bad = self.submit("preview_relation", relation_to=["owner_id", "missing"])
        self.assertIn("нет колонки missing", bad)
        self.assertNotIn("confirm_relation", bad)
        self.assertFalse((self.root / ".concord-profiles").exists())
        self.submit("confirm_relation", **Inputs(changed).data)
        path, = (self.root / ".concord-profiles").glob("*.json")
        self.assertEqual(Profile.load(path).relations[0]["to"], ["owner_id", "region"])

    def test_cancel_edit_preserves_profile_and_wizard(self):
        self.submit("confirm_relation", **Inputs(self.submit("preview_relation")).data)
        path, = (self.root / ".concord-profiles").glob("*.json")
        before = path.read_bytes()
        form = dict(mode=["profile"], profile=[str(path)], relation_target=["edit:0"],
                    intent=["relation"], return_to_wizard=["1"], draft_right_id=["registry.id"])
        edit = inspect_page(form, "token", self.root)
        self.assertIn('value="owner_id" selected', edit)
        cancel = dict(Inputs(edit).data, intent=["inspect"], relation_to=["region"])
        page = inspect_page(cancel, "token", self.root)
        self.assertIn("people (person_id) → contacts (owner_id)", page)
        self.assertIn('name="draft_right_id" value="registry.id"', page)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.iterdir()), [path])
