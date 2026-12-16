from contextlib import closing
from math import sqrt
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from concord.diagnostic_screen import diagnosis_page
from concord.comparison_screen import comparison_page
from concord.matching import match
from concord.new_screen import create_run, new_page
from concord.rules import Field, Rules
from concord.runs import export_run
from concord.review_export import comparison_csv_chunks
from concord.typos import email_domain_swap, name_one_letter
from concord.viewer import detail_page
from concord.workspace import Workspace, run_key


def settings(mode, **overrides):
    return Rules("id", "id", (Field("anchor", "anchor", "exact", 70),
                              Field("value", "value", mode, 30)), **overrides)


def one_pair(mode, left, right):
    result, = match([dict(id="001", anchor="shared@example.test", value=left)],
                    [dict(id=7, anchor="shared@example.test", value=right)], settings(mode, accept=70))
    return result


class TypoComparisonTests(unittest.TestCase):
    def test_name_typo_operations_and_limits(self):
        left = "Соколова Анна Игоревна"
        for right, operation in [
            ("Сокодова Анна Игоревна", "replace"), ("Соклоова Анна Игоревна", "swap"),
            ("Соклова Анна Игоревна", "delete"), ("Соколоова Анна Игоревна", "insert"),
            ("Сокодова Инна Игоревна", None), ("Скколова Анна Игоровна", None),
            ("Скоолова Анна Игоревна", "swap"), ("Соковола Анна Игоревна", None),
            ("Соколова Игоревна Анна", None), ("Соко-ова Анна Игоревна", None),
        ]:
            with self.subTest(right=right):
                result = one_pair("name_typo", left, right)
                with patch.multiple("concord.typos", distance=None, osa_distance=None):
                    self.assertEqual(one_pair("name_typo", left, right), result)
                field = result["evidence"][1]
                self.assertEqual(field.get("partial_match", {}).get("operation"), operation)
                self.assertEqual(field["points"], 15 if operation else 0)
                if operation in ("replace", "swap"):
                    self.assertEqual(one_pair("name_one_letter", left, right)["evidence"][1]["points"], 0)

    def test_email_score_outcomes_and_conflict(self):
        address = "margo285711@post.test"
        for right, outcome, points, status in [
            (" margo285711@POST.TEST ", "equal", 30, "accepted"),
            ("margo285711@post.tset", "similar", 15, "accepted"),
            ("Margo285711@post.tset", "different", 0, "review"),
            ("other@post.test", "different", 0, "review"),
            (None, "missing", 0, "accepted"),
        ]:
            with self.subTest(right=right):
                pair = one_pair("email_domain_swap", address, right)
                evidence = pair["evidence"][1]
                self.assertEqual((evidence["outcome"], evidence["points"]), (outcome, points))
                self.assertEqual((pair["score"], pair["status"]), (70 + points, status))
        for left, right in [("a@x.test", "a@x.best"), ("a@x.12", "a@x.21"),
                            ("a@x.test", "a@xt.est"), ("a@abc.test", "a@cba.test"),
                            ("a@@x.test", "a@@x.tset"), ("@x.test", "@x.tset")]:
            self.assertIsNone(email_domain_swap(left, right))

    def test_name_outcomes_with_shared_email(self):
        name = "Лебедев Виктор Данилович"
        for right, outcome, points in [
            (" ЛЕБЕДЕВ  Виктор Данилович ", "equal", 30),
            ("Леедев Виктор Данилович", "similar", 15),
            ("Лебедев Михаил Данилович", "different", 0),
            ("Лебедев Данилович Виктор", "different", 0),
            (None, "missing", 0),
        ]:
            with self.subTest(right=right):
                field = one_pair("name_one_letter", name, right)["evidence"][1]
                self.assertEqual((field["outcome"], field["points"]), (outcome, points))
                if outcome == "similar":
                    detail = field["partial_match"]
                    self.assertEqual((detail["left_word"], detail["right_word"],
                                      detail["matching_words"]), ("лебедев", "леедев", ["виктор", "данилович"]))

    def test_name_with_and_without_accelerator(self):
        for left, right, similar in [
            ("де сильва анна", "де силва анна", True), ("ли вэй", "лин вэй", False),
            ("русаков-петухов лев", "русаков-петухо лев", True),
            ("петров лев", "петр-ов лев", False), ("петров лев", "пет1ров лев", False),
            ("де лев", "де л-ев", False), ("ирина", "иринаа", False),
            ("ли тейлор", "ти тейлора", False),
        ]:
            for a, b in ((left, right), (right, left)):
                normal = name_one_letter(a, b)
                with patch("concord.typos.distance", None):
                    self.assertEqual(name_one_letter(a, b), normal)
                self.assertEqual(normal is not None, similar)

    def test_multiple_emails_choose_one_rarest_variant_with_exact_priority(self):
        rules = settings("email_domain_swap")
        left = [dict(id=1, anchor="A", value=["m@post.test", "z@mail.test"])]
        right = [dict(id=2, anchor="A", value=["m@post.tset", "z@mail.tset"]),
                 dict(id=3, value="m@post.tset")]
        def field():
            return next(match(left + left, right, rules))["evidence"][1]
        self.assertEqual(field()["partial_match"]["left"], "z@mail.test")
        self.assertEqual(field()["points"], 15)
        left[0]["value"].pop()
        self.assertAlmostEqual(field()["points"], 15 / sqrt(2))
        right[0]["value"].append("m@post.test")
        self.assertEqual((field()["outcome"], field()["points"]), ("equal", 30))

    def test_namesakes_keep_ids_frequency_and_email_conflict(self):
        rules = Rules("id", "id", (Field("name", "name", "name_one_letter", 70),
                                    Field("email", "email", "email_domain_swap", 30)),
                      review=40, accept=48)
        left = [dict(id="001", name="Максимов Сергей Егорович", email="a@post.test")]
        right = [dict(id=7, name=left[0]["name"], email="a@post.test"),
                 dict(id=8, name=left[0]["name"], email="b@post.test")]
        rows = list(match(left, right, rules))
        self.assertEqual([(r["right_id"], r["score"], r["status"]) for r in rows],
                         [(7, 79.5, "accepted"), (8, 49.5, "review")])
        self.assertAlmostEqual(rows[1]["evidence"][0]["points"], 70 / sqrt(2))
        self.assertEqual(rows[1]["reason"], "conflict_blocks_acceptance")

    def test_name_typo_part_adds_candidate_but_email_typo_does_not(self):
        for mode, a, b in [("name_one_letter", "Лебедев Виктор", "Леедев Виктор"),
                           ("email_domain_swap", "a@post.test", "a@post.tset")]:
            rows = list(match([dict(id=1, value=a)], [dict(id=7, value=b)], settings(mode)))
            self.assertEqual([r["status"] for r in rows], ["unmatched", "unmatched"])
            if mode == "name_one_letter":
                self.assertEqual(rows[0]["reason"], "below_review_threshold")
                comparison = rows[0]["best_comparison"]
                self.assertEqual(comparison["evidence"][1]["outcome"], "similar")
                self.assertIn("виктор", [item["left_value"] for item in comparison["candidate_basis"]
                                         if item["kind"] == "name_part"])
            else:
                self.assertEqual(rows[0]["reason"], "no_block_candidate")

    def test_exact_name_part_paths_deduplicate_the_scored_pair(self):
        rules = Rules("id", "id", (Field("name", "name", "name_typo", 100),),
                      review=40, accept=80)
        rows = list(match([dict(id="L", name="Иван Петров")],
                          [dict(id="R", name="Иван Петров")], rules))
        pair, = rows
        self.assertEqual((pair["left_id"], pair["right_id"], pair["status"]), ("L", "R", "accepted"))
        self.assertEqual(len([item for item in pair["candidate_basis"] if item["kind"] == "name_part"]), 2)
        self.assertEqual(len([item for item in pair["candidate_basis"] if item["kind"] == "exact_value"]), 1)

    def test_repeat_from_old_snapshot_and_reopen_saved_cards(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            initial = root / "initial.jsonl"
            export_run(initial, [dict(id="001", anchor="A", value="a@post.test")],
                       [dict(id=7, anchor="A", value="a@post.tset")], settings("exact", name_part_limit=17), {})
            form = dict(left_id=["id"], right_id=["id"], field_left=["anchor", "value"],
                        field_right=["anchor", "value"], field_mode=["text", "email_domain_swap"],
                        field_weight=["70", "30"], left_kind=["snapshot"], right_kind=["snapshot"],
                        review=["65"], accept=["90"])
            with closing(Workspace(initial, root)) as ws:
                old = ws.open(initial)
                path = create_run(ws, old, form)
                current = ws.open(path)
                self.assertIn('value="email_domain_swap" selected', new_page(current, current.rules, "csrf"))
                repeated = create_run(ws, current, form)
            with closing(Workspace(initial, root)) as ws:
                old = ws.open(initial)
                self.assertIn("Сходство 70%", detail_page(old.db, old.rules, 1))
                for path in (path, repeated):
                    run = ws.open(path)
                    self.assertIsNotNone(run.snapshot)
                    self.assertEqual(run.rules.name_part_limit, 17)
                    self.assertEqual(run.db.execute("SELECT score,eligible FROM pair_score").fetchone(), (85, 1))
                    page = detail_page(run.db, run.rules, 1)
                    for text in ("Сходство 85%", "Близкое написание", "post.tset", "15.00 из 30"):
                        self.assertIn(text, page)

    def test_name_below_threshold_replays_evidence_from_snapshot(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / "miss.jsonl"
            rules = settings("name_one_letter", review=90, accept=95)
            export_run(path, [dict(id="001", anchor="shared", value="Лебедев Виктор")],
                       [dict(id=7, anchor="shared", value="Леедев Виктор")], rules, {})
            with closing(Workspace(path, root)) as ws:
                run = ws.open(path)
                page = diagnosis_page(run.db, run.rules, 1, {"right": ["7"]}, run.snapshot)
                for text in ("85%", "Близкое написание", "леедев", "виктор", "15.00 из 30"):
                    self.assertIn(text, page)

    def test_typo_modes_keep_saved_partial_evidence_in_run_comparison_csv(self):
        cases = [
            ("email_domain_swap", "margo@post.test", "margo@post.tset"),
            ("name_one_letter", "Лебедев Виктор", "Леедев Виктор"),
            ("name_typo", "Соколова Анна", "Сокодова Анна"),
        ]
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for index, (mode, left_value, right_value) in enumerate(cases):
                first, second = root / f"before-{index}.jsonl", root / f"after-{index}.jsonl"
                rules = settings(mode, review=65, accept=90)
                export_run(first, [dict(id="001", anchor="shared", value=left_value)],
                           [dict(id=7, anchor="shared", value=right_value)], rules, {})
                export_run(second, [dict(id="001", anchor="shared", value=left_value)],
                           [dict(id=7, anchor="shared", value=right_value)], rules, {})
                with closing(Workspace(first, root)) as workspace:
                    comparison = workspace.compare_runs(run_key(first), run_key(second))
                    row, = comparison.page("review", "review", details=True)[0]
                    self.assertEqual(row["after_result"]["evidence"][1]["outcome"], "similar")
                    data = b"".join(comparison_csv_chunks(comparison, "before", "after", rules, rules,
                                                           "review", "review")).decode()
                    self.assertIn('""outcome"": ""similar""', data)
                    page = comparison_page(comparison, "before", "after", rules, rules,
                                           dict(before_status=["review"], after_status=["review"]), "context")
                    self.assertIn("Близкое написание", page)
                    self.assertIn("50% веса · частота 1", page)
                    self.assertIn("Email · перестановка в домене" if mode == "email_domain_swap" else
                                  "ФИО · опечатка в слове" if mode == "name_typo" else
                                  "ФИО · пропуск одной буквы", page)
