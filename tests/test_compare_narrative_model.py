import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import compare_narrative_model as bench  # noqa: E402


def _result(composite, skip=False, tier="Tier-2", gaps=2, blockers=()):
    return {
        "composite_score": composite,
        "fit_score": 3.0,
        "interview_odds_score": 3.0,
        "practical_pursue_score": 3.0,
        "recommendation": "Skip" if skip else "Selective pursue",
        "skip": skip,
        "disqualifying_blockers": list(blockers),
        "prestige_tier": tier,
        "posting_legitimacy": "High Confidence",
        "capability_gap_count": gaps,
        "role_track": "ic",
    }


def _row(reference, arm):
    return {
        "arms": {
            "ref": {"status": "ok", "seconds": 10, "result": reference},
            "new": {"status": "ok", "seconds": 30, "result": arm},
        }
    }


class TestCompareArm(unittest.TestCase):
    def test_deltas_reversals_and_skips(self):
        rows = [
            _row(_result(3.0), _result(3.0)),
            _row(_result(2.0), _result(3.5, tier="Tier-1")),
            _row(_result(1.0), _result(0.0, skip=True, blockers=["certification"])),
        ]
        stats = bench.compare_arm(rows, "ref", "new")
        self.assertEqual(stats["paired"], 3)
        self.assertEqual(stats["composite_score"]["changed_by_0.5_or_more"], 2)
        self.assertAlmostEqual(stats["composite_score"]["mean_delta"], 0.167, places=3)
        # 3.0 vs 2.0 reverses (3.0 < 3.5); the other two pairs keep their order.
        self.assertEqual(
            stats["composite_pairs"], {"same_order": 2, "reversed": 1, "tied": 0}
        )
        self.assertEqual(stats["skips"]["arm_only"], 1)
        self.assertEqual(stats["disqualifying_categories"], {"certification": 1})
        self.assertAlmostEqual(stats["prestige_tier_agreement"], 0.667, places=3)

    def test_failed_arms_are_counted_but_not_paired(self):
        row = _row(_result(3.0), _result(3.0))
        row["arms"]["new"] = {"status": "error", "seconds": 5, "error": "boom"}
        stats = bench.compare_arm([row], "ref", "new")
        self.assertEqual((stats["attempts"], stats["ok"], stats["paired"]), (1, 0, 0))


class TestDecisionCache(unittest.TestCase):
    def test_decision_1_is_called_once_per_posting(self):
        row: dict = {}
        with patch.object(
            bench.decision_fit, "score", return_value={"verdicts": {}}
        ) as real:
            score = bench._cached_decision_score(row)
            first = score("context", {"q": {"type": "score"}}, "policy")
            second = bench._cached_decision_score(row)(
                "context", {"q": {"type": "score"}}, "policy"
            )
        self.assertEqual(real.call_count, 1)
        self.assertIs(first, second)
        with self.assertRaisesRegex(RuntimeError, "differs between arms"):
            bench._cached_decision_score(row)("other", {"q": {}}, "policy")


if __name__ == "__main__":
    unittest.main()
