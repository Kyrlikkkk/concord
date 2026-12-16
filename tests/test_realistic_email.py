import sqlite3
import unittest

from benchmarks.realistic_email import TARGET_PAIRS, candidate_paths_without_name_parts, variants
from benchmarks.realistic_people import synthetic_row
from concord.matching import INDEX, SCHEMA, _left_records, candidate_paths, ingest


class RealisticEmailBenchmarkTests(unittest.TestCase):
    def test_variants_isolate_the_three_changes(self):
        configs = {key: (rules, name_blocking) for key, _, rules, name_blocking in variants()}
        self.assertEqual(configs["baseline"][0].fields[0].mode, "text")
        self.assertEqual(configs["baseline"][0].fields[1].mode, "exact")
        self.assertEqual(configs["email_domain_swap"][0].fields[1].mode, "email_domain_swap")
        self.assertEqual(configs["name_typo_scoring"][0].fields[0].mode, "name_typo")
        self.assertFalse(configs["name_typo_scoring"][1])
        self.assertTrue(configs["name_part_candidates"][1])
        self.assertEqual(configs["combined"][0].fields[1].mode, "email_domain_swap")
        self.assertEqual(configs["combined"][0].fields[0].mode, "name_typo")
        self.assertEqual(configs["baseline"][0].accept, 66.82)
        self.assertTrue(configs["baseline"][0].fields[1].block_on_conflict)

    def test_name_typo_score_only_does_not_add_candidates(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        rules = next(rules for key, _, rules, _ in variants() if key == "name_part_candidates")
        ingest(db, 0, [{"id": "1", "full_name": "Лебедев Виктор Данилович", "email": None}], rules)
        ingest(db, 1, [{"id": "2", "full_name": "Леедев Виктор Данилович", "email": None}], rules)
        db.executescript(INDEX)
        _, fields = next(_left_records(db))

        self.assertEqual(list(candidate_paths(db, fields, rules))[0][0], '"2"')
        self.assertEqual(list(candidate_paths_without_name_parts(db, fields, rules)), [])

    def test_synthetic_rows_reproduce_control_examples(self):
        self.assertIn(("0000160", 1_390_760), TARGET_PAIRS)
        left_rusakov = synthetic_row("left", 265711)
        right_rusakov = synthetic_row("right", 9)
        self.assertEqual(left_rusakov["full_name"], "Русаков-Петухов Александр Егорович")
        self.assertEqual(right_rusakov["full_name"], left_rusakov["full_name"])
        self.assertEqual(left_rusakov["email"], "margo285711@post.test")
        self.assertEqual(right_rusakov["email"], "margo285711@post.tset")

        left_lebedev = synthetic_row("left", 487165)
        right_lebedev = synthetic_row("right", 23)
        self.assertEqual((left_lebedev["full_name"], right_lebedev["full_name"], right_lebedev["email"]),
                         ("Лебедев Виктор Данилович", "Леедев Виктор Данилович", None))

        left_maximov = synthetic_row("left", 160)
        right_maximov = synthetic_row("right", 390760)
        self.assertEqual(left_maximov["full_name"], "Максимов Сергей Егорович")
        self.assertEqual(right_maximov["full_name"], left_maximov["full_name"])
        self.assertEqual((left_maximov["email"], right_maximov["email"]),
                         ("nick562746@example.test", "marina100909@example.test"))


if __name__ == "__main__":
    unittest.main()
