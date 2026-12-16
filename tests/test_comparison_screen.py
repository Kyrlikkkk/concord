from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from concord.comparison_screen import comparison_page
from concord.rules import Rules
from concord.runs import export_run
from concord.workspace import Workspace, run_key


class ComparisonScreenTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        first = root / "before.jsonl"
        second = root / "after.jsonl"
        left = [dict(id="<001>", code=" X ")]
        right = [dict(key="2", code="x")]
        exact = Rules.parse(dict(left_id="id", right_id="key", fields=[dict(left="code", right="code", mode="exact", weight=100)]))
        text = Rules.parse(dict(left_id="id", right_id="key", fields=[dict(left="code", right="code", mode="text", weight=100)]))
        export_run(first, left, right, exact, {})
        export_run(second, left, right, text, {})
        self.workspace = Workspace(first, root)
        self.addCleanup(self.workspace.close)
        self.comparison = self.workspace.compare_runs(run_key(first), run_key(second))
        self.before = self.workspace.by_key(run_key(first))
        self.after = self.workspace.by_key(run_key(second))

    def test_renders_both_results_and_not_candidate_without_score(self):
        page = comparison_page(self.comparison, self.before.path.name, self.after.path.name,
                               self.before.rules, self.after.rules,
                               dict(before=[run_key(self.before.path)], after=[run_key(self.after.path)],
                                    before_status=["not_candidate"], after_status=["accepted"]), "context")
        self.assertIn("Пара не попала в кандидаты", page)
        self.assertIn("Достигнут порог автоматического совпадения", page)
        self.assertIn("&lt;001&gt;", page)
        self.assertIn("Нет метки", page)

    def test_defaults_to_available_transition_and_links_below_threshold_details(self):
        page = comparison_page(self.comparison, self.before.path.name, self.after.path.name,
                               self.before.rules, self.after.rules,
                               dict(before=[run_key(self.before.path)], after=[run_key(self.after.path)]), "context",
                               run_key(self.before.path), run_key(self.after.path))
        self.assertIn("Не была кандидатом → Автосовпадение", page)
