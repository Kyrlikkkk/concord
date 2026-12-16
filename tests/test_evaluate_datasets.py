import csv
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from benchmarks.evaluate_datasets import evaluate_manifest, update_untracked_hash


class DatasetEvaluationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self._csv("truth.csv", ["left_id", "right_id"], [
            ["L1", "R1"], ["L1", "R2"], ["L2", "R3"], ["L3", "R4"],
        ])
        self._csv("groups.csv", ["left_id", "group"], [
            ["L1", "missing_email"], ["L2", "missing_email"],
            ["L4", "missing_email"],
            ["L1", "common_name"], ["L3", "common_name"],
            ["L1", "duplicate_left_id"],
        ])
        self._csv("rules-a.csv", ["left_id", "right_id", "status"], [
            ["L1", "R1", "accepted"], ["L1", "R2", "review"],
            ["L2", "R3", "accepted"], ["L2", "RX", "accepted"],
        ])
        self._csv("rules-b.csv", ["left_id", "right_id", "status"], [
            ["L1", "R1", "accepted"], ["L1", "R2", "accepted"],
            ["L3", "R4", "accepted"], ["L2", "RX", "accepted"],
        ])
        (self.root / "data-alpha.json").write_text('{"source": "alpha"}', encoding="utf-8")
        self._csv("truth-beta.csv", ["left_id", "right_id"], [["X1", "Y1"], ["X2", "Y2"]])
        self._csv("groups-beta.csv", ["left_id", "group"], [["X1", "missing_email"],
                                                              ["X2", "common_name"]])
        self._csv("rules-a-beta.csv", ["left_id", "right_id", "status"], [["X1", "Y1", "accepted"]])
        self._csv("rules-b-beta.csv", ["left_id", "right_id", "status"], [
            ["X1", "Y1", "accepted"], ["X2", "Y2", "accepted"]])
        (self.root / "data-beta.json").write_text('{"source": "beta"}', encoding="utf-8")
        manifest = {
            "format_version": 1,
            "datasets": [
                {"name": "set-alpha", "version": "alpha-v1", "data": "data-alpha.json",
                 "truth": "truth.csv", "groups": "groups.csv",
                 "group_definitions": {"missing_email": "Missing email", "common_name": "Common name",
                                       "duplicate_left_id": "Left ID has multiple true right IDs"},
                 "runs": [{"name": "strict", "predictions": "rules-a.csv", "rules": {"block": True}},
                          {"name": "relaxed", "predictions": "rules-b.csv", "rules": {"block": False}}]},
                {"name": "set-beta", "version": "beta-v2", "data": "data-beta.json",
                 "truth": "truth-beta.csv", "groups": "groups-beta.csv",
                 "group_definitions": {"missing_email": "Missing email", "common_name": "Common name"},
                 "runs": [{"name": "strict", "predictions": "rules-a-beta.csv", "rules": {"block": True}},
                          {"name": "relaxed", "predictions": "rules-b-beta.csv", "rules": {"block": False}}]},
            ],
        }
        (self.root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def _csv(self, name, headers, rows):
        with (self.root / name).open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(headers)
            writer.writerows(rows)

    def test_multiple_datasets_configs_groups_and_reproducibility(self):
        first = evaluate_manifest(self.root / "manifest.json")
        second = evaluate_manifest(self.root / "manifest.json")
        self.assertEqual(first, second)
        self.assertEqual(len(first["datasets"]), 2)
        dataset = first["datasets"][0]
        self.assertEqual(dataset["duplicate_left_entities"], 1)
        self.assertEqual(dataset["group_intersections"]["missing_email"]["common_name"], 1)
        strict = dataset["runs"][0]
        self.assertEqual(strict["overall"]["true_positive"], 2)
        self.assertEqual(strict["overall"]["false_positive"], 1)
        self.assertEqual(strict["overall"]["false_negative"], 2)
        self.assertEqual(strict["overall"]["precision"],
                         {"numerator": 2, "denominator": 3, "value": 2 / 3})
        self.assertEqual(strict["overall"]["recall"],
                         {"numerator": 2, "denominator": 4, "value": 0.5})
        self.assertEqual(strict["groups"]["missing_email"]["positive_pairs"], 3)
        self.assertEqual(strict["groups"]["missing_email"]["group_entities"], 3)
        self.assertEqual(strict["groups"]["missing_email"]["evaluated_left_entities"], 2)
        self.assertEqual(len(first["inputs"]["set-alpha"]["truth"]["sha256"]), 64)
        self.assertEqual(len(first["inputs"]["set-alpha"]["data"]["sha256"]), 64)
        self.assertIn("duplicate_left_id", dataset["group_definitions"])
        self.assertEqual(len(first["evaluator_sha256"]), 64)

    def test_duplicate_truth_pairs_are_rejected(self):
        self._csv("truth.csv", ["left_id", "right_id"], [["L1", "R1"], ["L1", "R1"]])
        with self.assertRaisesRegex(ValueError, "повторная истинная пара"):
            evaluate_manifest(self.root / "manifest.json")

    def test_unknown_prediction_status_is_rejected(self):
        self._csv("rules-a.csv", ["left_id", "right_id", "status"], [["L1", "R1", "accepte"]])
        with self.assertRaisesRegex(ValueError, "неизвестный статус"):
            evaluate_manifest(self.root / "manifest.json")

    def test_existing_untracked_output_does_not_change_report_version(self):
        repository = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=repository) as folder:
            output = Path(folder) / "report.json"
            first = evaluate_manifest(self.root / "manifest.json", output_path=output)
            output.write_text(json.dumps(first), encoding="utf-8")
            second = evaluate_manifest(self.root / "manifest.json", output_path=output)
        self.assertEqual(first, second)

    def test_output_must_not_overwrite_an_input(self):
        truth = self.root / "truth.csv"
        original = truth.read_bytes()
        with self.assertRaisesRegex(ValueError, "совпадает с входным файлом"):
            evaluate_manifest(self.root / "manifest.json", output_path=truth)
        self.assertEqual(truth.read_bytes(), original)

    def test_output_hardlink_to_input_is_rejected(self):
        output = self.root / "linked-output.csv"
        output.write_bytes(b"not actually linked")
        with patch("benchmarks.evaluate_datasets.os.path.samefile", return_value=True):
            with self.assertRaisesRegex(ValueError, "совпадает с входным файлом"):
                evaluate_manifest(self.root / "manifest.json", output_path=output)

    def test_untracked_file_hash_has_unambiguous_boundaries(self):
        first = self.root / "first"
        first.mkdir()
        (first / "a").write_bytes(b"abc\0untracked\0b\0def")
        second = self.root / "second"
        second.mkdir()
        (second / "a").write_bytes(b"abc")
        (second / "b").write_bytes(b"def")

        def digest(folder):
            result = hashlib.sha256()
            for name in sorted(p.name for p in folder.iterdir()):
                path = folder / name
                update_untracked_hash(result, name.encode(), path)
            return result.hexdigest()

        self.assertNotEqual(digest(first), digest(second))


if __name__ == "__main__":
    unittest.main()
