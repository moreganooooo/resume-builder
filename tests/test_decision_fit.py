"""Decision 1 fit scoring (scripts/decision_fit.py) and its evaluate_fit() step."""

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import decision_fit  # noqa: E402
import orchestrator  # noqa: E402

PROMPTS = os.path.join(ROOT, "resume-engine", "prompts")


def _prompt(name):
    with open(os.path.join(PROMPTS, name), encoding="utf-8") as f:
        return f.read()


def _score_answer(level):
    return {
        "type": "score",
        "probabilities": {str(i): (0.9 if i == level - 1 else 0.025) for i in range(5)},
    }


def _choice_answer(choice, confidence):
    return {"type": "choice", "choice": choice, "confidence": confidence}


def _answers(
    level=2,
    years=("not_flagged", 0.9),
    degree=("not_flagged", 0.9),
    field=("not_flagged", 0.9),
):
    answers = {
        dimension: _score_answer(level)
        for dimensions in decision_fit.SCORE_GROUPS.values()
        for dimension in dimensions
    }
    answers["years_experience"] = _choice_answer(*years)
    answers["degree"] = _choice_answer(*degree)
    answers["field_domain"] = _choice_answer(*field)
    return answers


def _narrative_evaluation(level=5, blockers=()):
    return {
        "fit_subscores": {k: level for k in decision_fit.SCORE_GROUPS["fit_subscores"]},
        "interview_odds_subscores": {
            k: level for k in decision_fit.SCORE_GROUPS["interview_odds_subscores"]
        },
        "practical_pursue_subscores": {
            k: level for k in decision_fit.SCORE_GROUPS["practical_pursue_subscores"]
        },
        "hard_blockers": list(blockers),
    }


class TestQuestions(unittest.TestCase):
    def setUp(self):
        self.questions, self.policy = decision_fit.build_questions(
            _prompt("evaluate_capability.md"), _prompt("evaluate_recruiter.md")
        )

    def test_production_prompts_still_yield_the_measured_question_set(self):
        # A failure here means a prompt edit changed what Decision 1 is asked.
        # Rerun scripts/compare_decision_eval.py against the labels before
        # updating MEASURED_RUBRIC_SHA256.
        self.assertEqual(
            decision_fit.rubric_sha256(self.questions, self.policy),
            decision_fit.MEASURED_RUBRIC_SHA256,
        )
        self.assertEqual(len(self.questions), 21)

    def test_score_groups_match_the_composite_weights(self):
        self.assertEqual(
            decision_fit.SCORE_GROUPS["fit_subscores"],
            tuple(orchestrator.FIT_SUBSCORE_WEIGHTS),
        )
        self.assertEqual(
            decision_fit.SCORE_GROUPS["interview_odds_subscores"],
            tuple(orchestrator.INTERVIEW_ODDS_WEIGHTS),
        )
        self.assertEqual(
            decision_fit.SCORE_GROUPS["practical_pursue_subscores"],
            tuple(orchestrator.PRACTICAL_PURSUE_WEIGHTS),
        )
        self.assertEqual(
            decision_fit.BLOCKER_CATEGORIES, orchestrator.EXPERIENCE_BLOCKER_CATEGORIES
        )


class TestVerdicts(unittest.TestCase):
    def test_score_level_is_the_most_likely_level(self):
        self.assertEqual(decision_fit.score_level(_score_answer(4)), 4)
        with self.assertRaises(ValueError):
            decision_fit.score_level({"probabilities": {str(i): 0 for i in range(5)}})

    def test_a_flag_below_its_cutoff_is_unclear(self):
        verdict = decision_fit.blocker_verdict
        self.assertEqual(verdict(_choice_answer("flagged", 0.59), 0.60), "unclear")
        self.assertEqual(verdict(_choice_answer("flagged", 0.60), 0.60), "flagged")
        self.assertEqual(verdict(_choice_answer("flagged", 0.74), 0.75), "unclear")
        self.assertEqual(
            verdict(_choice_answer("not_flagged", 0.3), 0.75), "not_flagged"
        )
        with self.assertRaises(ValueError):
            verdict(_choice_answer("maybe", 0.9), 0.6)

    @patch.object(decision_fit.decision_scoring, "request")
    def test_score_maps_answers_and_applies_each_cutoff(self, request):
        request.return_value = {
            "answers": _answers(
                level=3, years=("flagged", 0.62), field=("flagged", 0.70)
            )
        }
        result = decision_fit.score("context", {"q": {}}, "policy")
        request.assert_called_once_with("context", {"q": {}}, "policy")
        self.assertEqual(
            result["subscores"]["fit_subscores"]["functional_alignment"], 3
        )
        self.assertEqual(
            result["verdicts"],
            {
                "years_experience": "flagged",
                "degree": "not_flagged",
                "field_domain": "unclear",
            },
        )
        self.assertEqual(result["confidence"]["field_domain"], 0.7)

    @patch.object(decision_fit.decision_scoring, "request")
    def test_a_missing_answer_raises(self, request):
        answers = _answers()
        del answers["growth_value"]
        request.return_value = {"answers": answers}
        with self.assertRaises(KeyError):
            decision_fit.score("context", {}, "policy")


class TestApply(unittest.TestCase):
    def _result(self, years="not_flagged", degree="not_flagged", field="not_flagged"):
        return {
            "subscores": {
                group: {k: 2 for k in dims}
                for group, dims in decision_fit.SCORE_GROUPS.items()
            },
            "verdicts": {
                "years_experience": years,
                "degree": degree,
                "field_domain": field,
            },
            "confidence": {"years_experience": 0.9, "degree": 0.8, "field_domain": 0.7},
        }

    def test_replaces_every_subscore(self):
        evaluation = _narrative_evaluation(level=5)
        decision_fit.apply(evaluation, self._result())
        for group, dims in decision_fit.SCORE_GROUPS.items():
            self.assertEqual(evaluation[group], {k: 2 for k in dims})

    def test_drops_narrative_flags_decision_1_did_not_confirm(self):
        evaluation = _narrative_evaluation(
            blockers=[
                {"text": "5+ years", "category": "years_experience"},
                {"text": "BS required", "category": "degree", "direction": "n/a"},
                {"text": "Healthcare background", "category": "field_domain"},
                {"text": "Active PMP", "category": "certification"},
            ]
        )
        decision_fit.apply(evaluation, self._result())
        self.assertEqual(
            evaluation["hard_blockers"],
            [{"text": "Active PMP", "category": "certification"}],
        )
        self.assertEqual(
            evaluation["_decision_blockers"]["field_domain"],
            {"verdict": "not_flagged", "confidence": 0.7},
        )

    def test_a_confirmed_flag_keeps_the_narrative_wording(self):
        evaluation = _narrative_evaluation(
            blockers=[{"text": "Healthcare background", "category": "field_domain"}]
        )
        decision_fit.apply(evaluation, self._result(field="flagged", years="flagged"))
        self.assertEqual(
            evaluation["hard_blockers"],
            [
                {
                    "text": decision_fit.BLOCKER_TEXT["years_experience"],
                    "category": "years_experience",
                    "direction": "under_qualified",
                },
                {
                    "text": "Healthcare background",
                    "category": "field_domain",
                    "direction": "n/a",
                },
            ],
        )

    def test_over_qualification_note_stays_unless_years_are_flagged(self):
        note = {
            "text": "Entry level",
            "category": "years_experience",
            "direction": "over_qualified",
        }
        evaluation = _narrative_evaluation(blockers=[note])
        decision_fit.apply(evaluation, self._result())
        self.assertEqual(evaluation["hard_blockers"], [note])

        evaluation = _narrative_evaluation(blockers=[note])
        decision_fit.apply(evaluation, self._result(years="flagged"))
        self.assertEqual(
            [b["direction"] for b in evaluation["hard_blockers"]], ["under_qualified"]
        )

    def test_flagged_categories_never_force_a_skip(self):
        evaluation = _narrative_evaluation()
        decision_fit.apply(
            evaluation, self._result(years="flagged", degree="flagged", field="flagged")
        )
        experience, disqualifying = orchestrator._split_blockers(
            evaluation["hard_blockers"]
        )
        self.assertEqual(len(experience), 3)
        self.assertEqual(disqualifying, [])


class TestEvaluateFitStep(unittest.TestCase):
    """orchestrator._apply_decision_fit, inside the real evaluate_fit()."""

    def setUp(self):
        self.engine = orchestrator.ResumeEngine()
        self.engine.load_yaml = MagicMock(return_value={})
        self.engine.load_prompt = MagicMock(side_effect=_prompt)
        self.engine.build_fit_evaluation_context = MagicMock(
            return_value="=== CONTEXT ==="
        )

    def _narrative_replies(self):
        evaluation = _narrative_evaluation(
            level=5,
            blockers=[{"text": "Healthcare background", "category": "field_domain"}],
        )
        capability = {
            "archetype": "Lifecycle Marketing Specialist",
            "fit_subscores": evaluation["fit_subscores"],
            "capability_gaps": [],
        }
        recruiter = {
            "hard_blockers": evaluation["hard_blockers"],
            "interview_odds_subscores": evaluation["interview_odds_subscores"],
            "practical_pursue_subscores": evaluation["practical_pursue_subscores"],
            "prestige_tier": "Tier-2",
            "recommendation": "Strong pursue",
            "why": "Good match.",
            "recruiter_read": "Legible.",
            "posting_legitimacy": "High Confidence",
            "posting_legitimacy_notes": "Active.",
            "ghost_job_red_flags": [],
        }
        return [capability, recruiter]

    def _evaluate(self, decision_request):
        jd = json.dumps(
            {
                "job_title": "Marketing Manager",
                "company_name": "Acme Co",
                "is_remote": True,
                "work_model": "remote",
                "description": "Full job description text goes here.",
            }
        )
        with (
            patch("orchestrator.GeminiClient.generate", return_value=("raw", {})),
            patch(
                "orchestrator.GeminiClient.parse_json",
                side_effect=self._narrative_replies(),
            ),
            patch("orchestrator.jd_manager.read_jd_text", return_value=jd),
            patch("orchestrator.jd_manager.compute_posting_age_days", return_value=0),
            patch.object(decision_fit.decision_scoring, "request", decision_request),
        ):
            return self.engine.evaluate_fit("fake_path.txt")

    def test_decision_1_supplies_subscores_and_blocker_verdicts(self):
        request = MagicMock(return_value={"answers": _answers(level=2)})
        result = self._evaluate(request)

        context, questions, _policy = request.call_args.args
        self.assertEqual(context, "=== CONTEXT ===")
        self.assertEqual(len(questions), 21)
        self.assertEqual(result["_eval_scorer"], "gemini-decision-1")
        self.assertEqual(result["fit_subscores"]["functional_alignment"], 2)
        self.assertEqual(result["practical_pursue_subscores"]["growth_value"], 2)
        self.assertEqual(result["experience_blockers"], [])

    def test_a_failed_call_keeps_the_narrative_scores(self):
        request = MagicMock(side_effect=RuntimeError("503 from Decisions"))
        with self.assertLogs("resume_pipeline", level="WARNING"):
            result = self._evaluate(request)

        self.assertEqual(result["_eval_scorer"], "narrative")
        self.assertEqual(result["fit_subscores"]["functional_alignment"], 5)
        self.assertEqual(
            [b["text"] for b in result["experience_blockers"]],
            ["Healthcare background"],
        )


if __name__ == "__main__":
    unittest.main()
