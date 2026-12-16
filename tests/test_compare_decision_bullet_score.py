import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import compare_decision_bullet_score as bench  # noqa: E402


def _level(level):
    return {
        "type": "score",
        "probabilities": {str(i): (1.0 if i == level - 1 else 0.0) for i in range(5)},
    }


def _scores(value, manager="PASS"):
    return {**dict.fromkeys(bench.DIMENSIONS, value), "manager_test": manager}


class TestBulletScoreBenchmark(unittest.TestCase):
    def test_questions_cover_the_production_schema(self):
        self.assertEqual(set(bench.QUESTIONS), {*bench.DIMENSIONS, "manager_test"})
        for key in bench.DIMENSIONS:
            self.assertEqual(len(bench.QUESTIONS[key]["criteria"]), 5)
        self.assertEqual(
            set(bench.QUESTIONS["manager_test"]["criteria"]), {"PASS", "FAIL"}
        )

    def test_decision_levels_map_onto_the_production_scale(self):
        answers = {key: _level(5) for key in bench.DIMENSIONS}
        answers["ats_value"] = _level(1)
        answers["manager_test"] = {
            "type": "choice",
            "choice": "PASS",
            "probabilities": {"PASS": 0.8, "FAIL": 0.2},
        }
        scores = bench.decision_scores({"answers": answers})
        self.assertEqual(scores["accuracy_score"], 100)
        self.assertEqual(scores["ats_value"], 0)
        self.assertEqual(scores["manager_test"], "PASS")
        self.assertEqual(scores["manager_pass_probability"], 0.8)
        self.assertEqual(bench.composite(scores), 310)

    def test_auc_counts_ties_as_half(self):
        self.assertEqual(bench.auc([2, 3], [1]), 1.0)
        self.assertEqual(bench.auc([1], [1]), 0.5)
        self.assertIsNone(bench.auc([], [1]))

    def test_summary_counts_faults_flips_and_keeps_latest_retry(self):
        lines = [
            {"id": "T1", "label": "true", "fault": ""},
            {"id": "F1", "label": "false", "fault": "pronoun"},
        ]
        rows = [
            {"id": "T1", "scorer": "control", "rep": 0, "scores": _scores(95)},
            {"id": "T1", "scorer": "control", "rep": 1, "scores": _scores(95)},
            {"id": "F1", "scorer": "control", "rep": 0, "scores": _scores(95)},
            {"id": "F1", "scorer": "control", "rep": 1, "error": "HTTPError: 503"},
            {"id": "F1", "scorer": "control", "rep": 1, "scores": _scores(40, "FAIL")},
        ]
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "results.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            results = bench.read_results(path)

        control = bench.summarize(lines, results)["control"]
        self.assertEqual(control["scored"], 4)
        self.assertEqual(control["errors"], 0)
        self.assertEqual(control["faults"], {"pronoun": {"caught": 1, "scored": 2}})
        self.assertEqual(control["repeat_action_flips"], 1)
        self.assertEqual(control["auc_true_over_false"], 0.75)


if __name__ == "__main__":
    unittest.main()
