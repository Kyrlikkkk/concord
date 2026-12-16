from contextlib import closing
from dataclasses import asdict, replace
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from concord.matching import match
from concord.rules import Rules

from concord.sources.adapters import connect
from concord.sources.profile import Profile
from concord.sources.reader import catalog, projection, projection_count


@unittest.skipUnless(importlib.util.find_spec("sqlalchemy"), "Нужны requirements-db.txt")
class SourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        with closing(sqlite3.connect(self.path / "base.db")) as db:
            db.executescript("""
                CREATE TABLE parent (first int, second text, primary key(first, second));
                CREATE TABLE people (
                    key text PRIMARY KEY, "full name" text, part int, code text,
                    FOREIGN KEY(part, code) REFERENCES parent(first, second));
                INSERT INTO people(key, "full name") VALUES ('001', 'Test person');
            """)
        self.config = {"driver": "sqlite", "database": "base.db", "schema": "main", "table": "people"}
        self.profile_path = self.path / "profile.json"
        self.profile_path.write_text(json.dumps(self.config))
        self.profile = Profile.load(self.profile_path)

    def test_read_schema_and_composite_key(self):
        with connect(self.profile) as conn:
            tables = catalog(conn, "main")["tables"]
            parent, people = tables
            self.assertEqual(parent["primary_key"], ["first", "second"])
            fk, = people["foreign_keys"]
            self.assertEqual((fk["columns"], fk["target_columns"]), (["part", "code"], ["first", "second"]))
            self.assertEqual(next(projection(conn, self.profile, "main.people.key",
                                             ["main.people.full name"]))["main.people.key"], "001")

    def test_read_only_and_missing_files(self):
        with self.assertRaises(ValueError):
            with connect(self.profile) as conn:
                conn.exec_driver_sql("UPDATE people SET key = 'bad'")
        self.profile_path.write_text(json.dumps({**self.config, "database": "missing.db"}))
        with self.assertRaises(ValueError):
            with connect(Profile.load(self.profile_path)):
                pass
        self.assertFalse((self.path / "missing.db").exists())

    def test_unknown_identifier(self):
        with connect(self.profile) as conn, self.assertRaisesRegex(ValueError, "Не найден идентификатор"):
            list(projection(conn, self.profile, "main.people.missing", []))

    def test_multihop_and_duplicate_membership(self):
        with closing(sqlite3.connect(self.path / "base.db")) as db:
            db.executescript("""
                CREATE TABLE tags (id int primary key, label text);
                CREATE TABLE membership (person text REFERENCES people(key), tag int REFERENCES tags(id));
                INSERT INTO people(key) VALUES ('002');
                INSERT INTO tags VALUES(3, 'A'), (4, 'B');
                INSERT INTO membership VALUES ('001',3), ('001',3), ('001',4);
            """)
        path = "main.people.membership.tags.label"
        route = [dict(table="membership", **{"from": ["key"], "to": ["person"]}),
                 dict(table="tags", **{"from": ["tag"], "to": ["id"]})]
        profile = replace(self.profile, routes={path: {"via": route, "column": "label"}})
        rules = Rules.parse(dict(left_id="main.people.key", right_id="k",
                                 fields=[dict(left=path, right="tag", mode="exact", weight=100)]))
        with connect(profile) as conn:
            left = projection(conn, profile, rules.left_id, [path])
            result, orphan = match(left, [{"k": 9, "tag": "A"}], rules)
        self.assertEqual((result["score"], orphan["left_id"]), (100, "002"))
        values = result["evidence"][0]["left_values"]
        self.assertEqual(set(values), {"A", "B"})
        self.assertEqual(values["A"]["counts"], [1, 1])
        copied_id = replace(profile, routes={path: {"via": route[:1], "column": "person"}})
        with connect(copied_id) as conn, self.assertRaisesRegex(ValueError, "повторяет выбранный"):
            list(projection(conn, copied_id, rules.left_id, [path]))

    def test_profile_relation_without_foreign_key_reads_multiple_values(self):
        with closing(sqlite3.connect(self.path / "base.db")) as db:
            db.executescript("""
                UPDATE people SET part=1, code='A' WHERE key='001';
                INSERT INTO people(key, part, code) VALUES ('002', 2, 'B');
                CREATE TABLE contacts (
                    owner_part int, owner_code text, email text, phone text
                );
                INSERT INTO contacts VALUES
                    (1, 'A', 'person@example.test', '111'),
                    (1, 'A', 'person@example.test', '111'),
                    (1, 'A', 'person@example.test', '222');
            """)

        id_path = "main.people.key"
        email_path = "main.people.contacts.email"
        phone_path = "main.people.contacts.phone"
        hop = {"table": "contacts", "from": ["part", "code"],
               "to": ["owner_part", "owner_code"]}
        routes = {
            email_path: {"via": [hop], "column": "email"},
            phone_path: {"via": [hop], "column": "phone"},
        }
        relations = [{
            "from_table": "people", "from": ["part", "code"],
            "to_table": "contacts", "to": ["owner_part", "owner_code"],
        }]
        self.profile_path.write_text(json.dumps({
            **self.config, "routes": routes, "relations": relations,
        }))
        profile = Profile.load(self.profile_path)
        saved = self.path / "saved-profile.json"
        saved.write_text(json.dumps({key: value for key, value in asdict(profile).items() if value is not None}), encoding="utf-8")
        reopened = Profile.load(saved)
        self.assertEqual(reopened.routes, routes)
        self.assertEqual(reopened.relations, relations)

        with connect(reopened) as conn:
            rows = list(projection(conn, reopened, id_path, [email_path, phone_path]))
            self.assertEqual(projection_count(conn, reopened, id_path, [email_path, phone_path]), len(rows))
            values = {}
            for row in rows:
                item = values.setdefault(row[id_path], {"email": set(), "phone": set()})
                if email_path in row:
                    item["email"].add(row[email_path])
                if phone_path in row:
                    item["phone"].add(row[phone_path])
            self.assertEqual(values["001"], {
                "email": {"person@example.test"}, "phone": {"111", "222"},
            })
            self.assertEqual(values["002"], {"email": set(), "phone": set()})

            rules = Rules.parse(dict(left_id=id_path, right_id="id", fields=[
                dict(left=email_path, right="email", mode="exact", weight=50),
                dict(left=phone_path, right="phone", mode="exact", weight=50),
            ]))
            result = list(match(
                projection(conn, reopened, id_path, [email_path, phone_path]),
                [{"id": 9, "email": "person@example.test", "phone": ["111", "222"]}],
                rules,
            ))
        self.assertIn(("001", 9, "accepted"),
                      [(row["left_id"], row["right_id"], row["status"])
                       for row in result])
        self.assertTrue(any(row["left_id"] == "002" and row["right_id"] is None
                            for row in result))

    def test_count_with_profile_relation_and_only_direct_fields(self):
        with closing(sqlite3.connect(self.path / "base.db")) as db:
            db.execute("CREATE TABLE contacts (owner text, phone text)")
        relation = {"from_table": "people", "from": ["key"],
                    "to_table": "contacts", "to": ["owner"]}
        profile = replace(self.profile, relations=[relation])
        with connect(profile) as conn:
            args = (conn, profile, "main.people.key", ["main.people.full name"])
            self.assertEqual(projection_count(*args), len(list(projection(*args))))

    def test_profile_rejects_malformed_or_stale_manual_relation(self):
        mismatch = {
            "from_table": "people", "from": ["part", "code"],
            "to_table": "contacts", "to": ["owner_part"],
        }
        self.profile_path.write_text(json.dumps({
            **self.config, "relations": [mismatch],
        }))
        with self.assertRaisesRegex(ValueError, "число колонок"):
            Profile.load(self.profile_path)

        with closing(sqlite3.connect(self.path / "base.db")) as db:
            db.execute("CREATE TABLE contacts (owner_part int, owner_code text, email text)")
        stale = {
            "from_table": "people", "from": ["missing"],
            "to_table": "contacts", "to": ["owner_part"],
        }
        self.profile_path.write_text(json.dumps({
            **self.config, "relations": [stale],
        }))
        profile = Profile.load(self.profile_path)
        with connect(profile) as conn, self.assertRaisesRegex(ValueError, "нет колонки missing"):
            list(projection(conn, profile, "main.people.key", []))

    def test_unverified_relation_rejected(self):
        route = {"via": [{"table": "parent", "from": ["part"], "to": ["first"]}], "column": "second"}
        profile = replace(self.profile, routes={"label": route})
        with connect(profile) as conn, self.assertRaisesRegex(ValueError, "Связь"):
            list(projection(conn, profile, "main.people.key", ["label"]))

    def test_source_to_export(self):
        rules = {"left_id": "main.people.key", "right_id": "pk",
                 "fields": [dict(left="main.people.full name", right="label", mode="text", weight=100)]}
        (self.path / "rules").write_text(json.dumps(rules))
        (self.path / "rows").write_text(json.dumps(dict(pk=9, label="TEST PERSON")))
        output = self.path / "export"
        run = subprocess.run([sys.executable, "-m", "concord", "--left-source", str(self.profile_path),
                              "--right", str(self.path / "rows"), "--rules", str(self.path / "rules"),
                              "--output", str(output)], capture_output=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        header, row = map(json.loads, output.read_text().splitlines())
        self.assertEqual(header["sources"]["left"]["table"], "people")
        self.assertEqual((row["left_id"], row["right_id"], row["status"]), ("001", 9, "accepted"))
