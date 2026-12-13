from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from concord.review_store import set_decision
from concord.rules import Rules
from concord.run_snapshot import snapshot_name
from concord.runs import export_run
from concord.workspace import OpenRun, Workspace, run_key


class RunComparisonTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.left = [dict(id="007", code="same"), dict(id=7, code="same")]
        self.right = [dict(key=1, code="same"), dict(key="1", code="same")]

    def rules(self, weight, mode="exact"):
        fields = [dict(left="code", right="code", mode=mode, weight=weight)]
        if weight < 100:
            fields.append(dict(left="other", right="other", mode="exact", weight=100 - weight))
        return Rules.parse(dict(left_id="id", right_id="key", fields=fields, review=40, accept=60))

    def create_run(self, name, rules, left=None, right=None):
        path = self.root / name
        export_run(path, self.left if left is None else left, self.right if right is None else right, rules, {})
        return path

    def compare(self, first, second):
        workspace = Workspace(first, self.root)
        self.addCleanup(workspace.close)
        return workspace.compare_runs(run_key(first), run_key(second))

    def test_transitions_keep_typed_ids_duplicates_and_pages(self):
        first = self.create_run("first.jsonl", self.rules(50))
        second = self.create_run("second.jsonl", self.rules(90))
        comparison = self.compare(first, second)
        self.assertTrue(comparison.compatible)
        self.assertTrue(comparison.complete)
        self.assertEqual(comparison.transition_counts(), {("below_threshold", "accepted"): 4})
        rows, more = comparison.page("below_threshold", "accepted", page_size=3)
        self.assertTrue(more)
        self.assertEqual(rows, [
            dict(left_id="007", right_id="1", before="below_threshold", after="accepted"),
            dict(left_id="007", right_id=1, before="below_threshold", after="accepted"),
            dict(left_id=7, right_id="1", before="below_threshold", after="accepted"),
        ])
        rows, more = comparison.page("below_threshold", "accepted", page=2, page_size=3)
        self.assertFalse(more)
        self.assertEqual(rows, [dict(left_id=7, right_id=1, before="below_threshold", after="accepted")])
        self.assertEqual(sum(comparison.transition_counts().values()), 4)

    def test_manual_decision_does_not_change_automatic_transition(self):
        left = [dict(id="007", code="same")]
        right = [dict(key=1, code="same")]
        first_rules = Rules.parse(dict(left_id="id", right_id="key", review=65, accept=85, fields=[
            dict(left="code", right="code", mode="exact", weight=70),
            dict(left="other", right="other", mode="exact", weight=30),
        ]))
        second_rules = Rules.parse(dict(left_id="id", right_id="key", review=65, accept=85, fields=[
            dict(left="code", right="code", mode="exact", weight=90),
            dict(left="other", right="other", mode="exact", weight=10),
        ]))
        first = self.create_run("first.jsonl", first_rules, left, right)
        second = self.create_run("second.jsonl", second_rules, left, right)
        workspace = Workspace(first, self.root)
        self.addCleanup(workspace.close)
        before = workspace.open(first)
        set_decision(before.db, 1, "confirmed", "проверено", 0)
        comparison = workspace.compare_runs(run_key(first), run_key(second))
        self.assertEqual(comparison.transition_counts(), {("review", "accepted"): 1})

    def test_changed_projection_is_incompatible(self):
        first = self.create_run("first.jsonl", self.rules(50))
        changed = [dict(id="007", code="changed"), dict(id=7, code="same")]
        second = self.create_run("second.jsonl", self.rules(90), left=changed)
        comparison = self.compare(first, second)
        self.assertFalse(comparison.compatible)
        self.assertFalse(comparison.complete)
        self.assertEqual(comparison.transition_counts(), {})
        self.assertIn("исходные данные", comparison.messages[0])

    def test_old_snapshot_reports_unknown_transitions(self):
        left = [dict(id="007", code=" X ")]
        right = [dict(key=1, code="x")]
        with patch("concord.runs.VERSION", 1), patch("concord.run_snapshot.VERSION", 1):
            first = self.create_run("first.jsonl", self.rules(100, "exact"), left, right)
        second = self.create_run("second.jsonl", self.rules(100, "text"), left, right)
        comparison = self.compare(first, second)
        self.assertTrue(comparison.compatible)
        self.assertFalse(comparison.complete)
        self.assertEqual(comparison.unknown_count, 1)
        self.assertEqual(comparison.transition_counts(), {})
        self.assertTrue(any("версии 1" in message for message in comparison.messages))

    def test_exact_mode_can_turn_candidate_into_not_candidate(self):
        left = [dict(id="007", code=" X ")]
        right = [dict(key=1, code="x")]
        first = self.create_run("first.jsonl", self.rules(100, "text"), left, right)
        second = self.create_run("second.jsonl", self.rules(100, "exact"), left, right)
        comparison = self.compare(first, second)
        self.assertTrue(comparison.complete)
        self.assertEqual(comparison.transition_counts(), {("accepted", "not_candidate"): 1})

    def test_reordered_fields_have_same_projection(self):
        left = [dict(id="007", code="same", city="Moscow")]
        right = [dict(key=1, code="same", city=" MOSCOW ")]
        first_rules = Rules.parse(dict(left_id="id", right_id="key", fields=[
            dict(left="code", right="code", mode="exact", weight=70),
            dict(left="city", right="city", mode="exact", weight=30),
        ]))
        second_rules = Rules.parse(dict(left_id="id", right_id="key", fields=[
            dict(left="city", right="city", mode="text", weight=10),
            dict(left="code", right="code", mode="exact", weight=90),
        ]))
        first = self.create_run("first.jsonl", first_rules, left, right)
        second = self.create_run("second.jsonl", second_rules, left, right)
        comparison = self.compare(first, second)
        self.assertTrue(comparison.compatible)
        self.assertEqual(comparison.transition_counts(), {("review", "accepted"): 1})

    def test_missing_snapshot_is_reported(self):
        first = self.create_run("first.jsonl", self.rules(50))
        second = self.create_run("second.jsonl", self.rules(90))
        with closing(Workspace(first, self.root)) as workspace:
            opened = workspace.open(first)
            opened.snapshot.close()
            (self.root / snapshot_name(opened.header["diagnostics"]["id"])).unlink()
            comparison = workspace.compare_runs(run_key(first), run_key(second))
            self.assertFalse(comparison.compatible)
            self.assertFalse(comparison.complete)
            self.assertIn("нет диагностического снимка", comparison.messages[0])

    def test_next_comparison_closes_previous_temporary_index(self):
        first = self.create_run("first.jsonl", self.rules(50))
        second = self.create_run("second.jsonl", self.rules(90))
        workspace = Workspace(first, self.root)
        self.addCleanup(workspace.close)
        comparison = workspace.compare_runs(run_key(first), run_key(second))
        folder = Path(comparison.folder.name)
        workspace.compare_runs(run_key(second), run_key(first))
        self.assertIsNone(comparison.db)
        self.assertFalse(folder.exists())

    def test_failed_second_open_closes_first_resources(self):
        first = self.create_run("first.jsonl", self.rules(50))
        second = self.create_run("second.jsonl", self.rules(90))
        workspace = Workspace(first, self.root)
        self.addCleanup(workspace.close)
        opened = OpenRun(first)
        with patch.object(opened.resources, "close", wraps=opened.resources.close) as close:
            with patch("concord.workspace.OpenRun", side_effect=[opened, ValueError("broken run")]):
                with self.assertRaisesRegex(ValueError, "broken run"):
                    workspace.compare_runs(run_key(first), run_key(second))
            close.assert_called_once()
