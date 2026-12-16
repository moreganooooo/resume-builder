"""Tests for scripts/decision_scoring.py. Network is always mocked."""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"
    ),
)

import decision_scoring as ds  # noqa: E402


def _score(level):
    probabilities = {str(i): 0.0 for i in range(5)}
    probabilities[str(level)] = 1.0
    return {"type": "score", "probabilities": probabilities}


def _answers(problem="none"):
    return {
        "accuracy_score": _score(4),
        "believability_score": {
            "type": "score",
            "probabilities": {"0": 0, "1": 0, "2": 0.5, "3": 0.5, "4": 0},
        },
        "clarity_score": _score(0),
        "ats_value": _score(2),
        "manager_test": {
            "type": "choice",
            "choice": "FAIL",
            "probabilities": {"PASS": 0.3, "FAIL": 0.7},
        },
        "main_problem": {"type": "choice", "choice": problem},
    }


def _response(status, payload=None, text="", headers=None):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = payload or {}
    response.text = text
    response.headers = headers or {}
    if status >= 400:
        response.raise_for_status.side_effect = RuntimeError(f"HTTP {status}")
    return response


class ScoresFromAnswersTests(unittest.TestCase):
    def test_maps_expected_levels_and_choices(self):
        scores = ds.scores_from_answers(_answers("vague"))
        self.assertEqual(scores["accuracy_score"], 100.0)
        self.assertEqual(scores["believability_score"], 62.5)  # level 3.5
        self.assertEqual(scores["clarity_score"], 0.0)
        self.assertEqual(scores["manager_test"], "FAIL")
        self.assertEqual(scores["manager_pass_probability"], 0.3)
        self.assertEqual(scores["main_problem"], "vague")
        self.assertEqual(scores["weaknesses"], ds.WEAKNESS_NOTES["vague"])
        self.assertEqual(scores["score_model"], ds.MODEL)

    def test_no_problem_means_no_weakness_note(self):
        self.assertEqual(ds.scores_from_answers(_answers("none"))["weaknesses"], "")

    def test_bad_answers_raise(self):
        for broken in (
            {**_answers(), "main_problem": {"type": "choice", "choice": "other"}},
            {
                **_answers(),
                "clarity_score": {
                    "type": "score",
                    "probabilities": {str(i): 0 for i in range(5)},
                },
            },
        ):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                ds.scores_from_answers(broken)

    def test_every_problem_has_a_note(self):
        self.assertEqual(set(ds.MAIN_PROBLEMS), set(ds.WEAKNESS_NOTES))


class DecideTests(unittest.TestCase):
    def test_cutoff_and_missing_scores(self):
        cut = ds.BELIEVABILITY_CUTOFF
        self.assertEqual(ds.decide({"believability_score": cut}), "KEEP")
        self.assertEqual(ds.decide({"believability_score": cut - 0.1}), "REWRITE")
        self.assertEqual(ds.decide({"believability_score": "nan"}), "NEEDS_AUDIT")
        self.assertEqual(ds.decide({}), "NEEDS_AUDIT")

    def test_is_decision_scored(self):
        self.assertTrue(ds.is_decision_scored({"score_model": ds.MODEL}))
        self.assertFalse(ds.is_decision_scored({"score_model": float("nan")}))
        self.assertFalse(ds.is_decision_scored({}))


class PolicyTests(unittest.TestCase):
    def test_drops_only_a_json_preamble(self):
        self.assertEqual(
            ds.policy_from_score_system("Respond with JSON only.\n{...}\n\nRULES"),
            "RULES",
        )
        self.assertEqual(ds.policy_from_score_system("RULES\n\nMORE"), "RULES\n\nMORE")


@patch("decision_scoring.gemini_client._get_auth_headers", return_value={})
@patch("decision_scoring.time.sleep")
class RequestTests(unittest.TestCase):
    QUESTIONS = {"main_problem": {"type": "choice"}}
    OK = {"answers": {"main_problem": {"type": "choice", "choice": "none"}}}

    def test_success(self, sleep, _):
        with patch(
            "decision_scoring.requests.post", return_value=_response(200, self.OK)
        ) as post:
            self.assertEqual(ds.request("ctx", self.QUESTIONS, "rules"), self.OK)
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["model"], ds.MODEL)
        self.assertIn("rules", body["input"])
        sleep.assert_not_called()

    def test_retries_transient_and_rate_limit_then_succeeds(self, sleep, _):
        responses = [
            _response(503),
            _response(429, text="per minute", headers={"Retry-After": "7"}),
            _response(200, self.OK),
        ]
        with (
            patch("decision_scoring.requests.post", side_effect=responses),
            patch(
                "decision_scoring.gemini_client._server_retry_delay_secs",
                return_value=None,
            ),
        ):
            ds.request("ctx", self.QUESTIONS, "rules")
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [10.0, 8.0])

    def test_daily_cap_is_not_retried(self, sleep, _):
        with (
            patch(
                "decision_scoring.requests.post",
                return_value=_response(429, text="GenerateRequestsPerDay"),
            ) as post,
            self.assertRaises(RuntimeError),
        ):
            ds.request("ctx", self.QUESTIONS, "rules")
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    def test_missing_answer_raises(self, sleep, _):
        with (
            patch(
                "decision_scoring.requests.post",
                return_value=_response(200, {"answers": {}}),
            ),
            self.assertRaises(ValueError),
        ):
            ds.request("ctx", self.QUESTIONS, "rules")


if __name__ == "__main__":
    unittest.main()
