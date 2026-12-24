"""A sentence may say only what the sources it names say."""

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"
    ),
)

import cited_text as ct  # noqa: E402

SOURCES = {"book": "Owned 1,400+ accounts.", "plays": "Made two triggered sequences."}


def claim(text, support, backed=True):
    return {"claim": text, "support": support, "backed": backed}


class CodeProblemTest(unittest.TestCase):
    def problem(self, text, *ids):
        return ct.code_problem(ct.Sentence(text, list(ids)), SOURCES, {"Acme Co": 8})

    def test_backed_sentence_passes(self):
        self.assertEqual(self.problem("I owned 1,400+ accounts.", "book"), "")
        self.assertEqual(self.problem("I'd love to help.", ct.HOPE), "")
        self.assertEqual(self.problem("I sold to B2B teams.", "book"), "")
        self.assertEqual(self.problem("I sold to K-12 schools.", "book"), "")

    def test_a_number_must_be_in_a_named_source(self):
        self.assertIn("1400", self.problem("Plays for 1,400+ accounts.", "plays"))
        self.assertIn("3", self.problem("I'd love to grow it 3x.", ct.HOPE))

    def test_sources_must_be_named_and_real(self):
        self.assertIn("no source", self.problem("I owned accounts."))
        self.assertIn("web-9", self.problem("I owned accounts.", "web-9"))

    def test_a_year_count_must_name_its_employer(self):
        self.assertEqual(self.problem("In 8 years at Acme, I sold.", "book"), "")
        self.assertEqual(self.problem("For eight years at Acme, I sold.", "book"), "")
        for text in (
            "I spent 8 years answering phones.",
            "I spent 10 years at Acme.",
            "I spent 8+ years at Acme.",
            "Many years at Acme taught me.",
        ):
            self.assertIn("same sentence", self.problem(text, "book"), text)

    def test_school_year_is_not_a_count(self):
        self.assertEqual(self.problem("I plan around the school year.", "book"), "")


class SplitTest(unittest.TestCase):
    def test_two_sentences_become_two(self):
        self.assertEqual(ct.split("I sold. I'd sell. "), ["I sold.", "I'd sell."])

    def test_a_number_or_handle_does_not_split(self):
        self.assertEqual(len(ct.split("Raised 8.7% at acme.com for all.")), 1)
        self.assertEqual(ct.split(""), [])


class JudgeTest(unittest.TestCase):
    def judge(self, reply, n=2):
        sentences = [ct.Sentence(f"Line {i}", ["book"]) for i in range(n)]
        with mock.patch.object(
            ct.GeminiClient, "generate", return_value=(reply, {})
        ) as call:
            return ct.judge(sentences, SOURCES, "always"), call.call_args[0][2]

    def test_results_follow_the_sentence_numbers(self):
        rows = [
            {"n": 2, "claims": [claim("every rep", "", False)]},
            {"n": 1, "claims": [claim("1,400+ accounts", "Owned 1,400+ accounts")]},
        ]
        found, asked = self.judge(json.dumps({"results": rows}))
        self.assertEqual(found[0], "")
        self.assertIn("every rep", found[1])
        self.assertIn("Owned 1,400+ accounts.", asked)
        self.assertNotIn("triggered", asked)

    def test_a_skipped_sentence_is_asked_about_again(self):
        first = {"results": [{"n": 1, "claims": []}]}
        second = {"results": [{"n": 1, "claims": [claim("x", "", False)]}]}
        replies = [(json.dumps(r), {}) for r in (first, second)]
        lines = [ct.Sentence("Line 0", ["book"]), ct.Sentence("Line 1", ["book"])]
        with mock.patch.object(ct.GeminiClient, "generate", side_effect=replies) as ask:
            found = ct.judge(lines, SOURCES, "")
        self.assertEqual((found[0], bool(found[1])), ("", True))
        self.assertNotIn("Line 0", ask.call_args.args[2])

    def test_a_bad_reply_is_an_error_not_a_pass(self):
        for reply in ('{"results": []}', "", "not json", '{"results": 3}'):
            with self.assertRaises(ct.JudgeError, msg=reply):
                self.judge(reply)

    def test_a_made_up_quote_is_no_support(self):
        rows = [{"n": 1, "claims": [claim("sold tea", "Sold fine tea abroad")]}]
        found, _ = self.judge(json.dumps({"results": rows}), n=1)
        self.assertIn("isn't in the sources", found[0])

    def test_the_new_jobs_title_needs_no_proof_but_more_than_that_does(self):
        title = "Senior Lifecycle Marketing Manager"
        for text, label in (
            ("I'm a lifecycle marketing manager", True),
            ("The applicant is a marketer.", True),
            ("I am a senior marketer", False),
            ("I'm a sales manager", False),
            ("I'm a marketer with eight years of experience", False),
            ("I managed lifecycle marketing", False),
        ):
            self.assertEqual(ct._is_job_title(text, title), label, text)

    def test_nothing_to_check_makes_no_call(self):
        with mock.patch.object(ct.GeminiClient, "generate") as call:
            self.assertEqual(ct.judge([], SOURCES, ""), [])
        call.assert_not_called()


class ReadTwiceTest(unittest.TestCase):
    ASKED = [
        ct.Sentence("I owned accounts.", ["book"]),
        ct.Sentence("I'd love to help.", [ct.HOPE]),
        ct.Sentence("I made plays.", ["plays"]),
    ]

    def read(self, replies):
        def judge(asked, sources, always, model=ct.JUDGE_MODEL, title=""):
            self.assertEqual(len(asked), 2)
            if isinstance(replies[model], Exception):
                raise replies[model]
            return replies[model]

        with mock.patch.object(ct, "judge", side_effect=judge):
            return ct.read_twice(self.ASKED, SOURCES, "")

    def test_either_reader_can_fail_a_sentence(self):
        second, spare = ct.SECOND_MODELS
        replies = {ct.JUDGE_MODEL: ["bad", ""], second: ["", "worse"], spare: None}
        self.assertEqual(self.read(replies), (["bad", "", "worse"], 2))

    def test_a_missing_second_reader_is_reported(self):
        busy = ct.JudgeError("busy")
        replies = {ct.JUDGE_MODEL: ["", ""], **{m: busy for m in ct.SECOND_MODELS}}
        self.assertEqual(self.read(replies), (["", "", ""], 1))
        with self.assertRaises(ct.JudgeError):
            self.read({**replies, ct.JUDGE_MODEL: busy})

    def test_a_hope_that_claims_a_past_is_still_checked(self):
        for text, ids, only in (
            ("I'd love to help your team.", [ct.HOPE], True),
            ("I'd love to bring my years in tax.", [ct.HOPE], False),
            ("I'd love to help.", [ct.HOPE, "book"], False),
            ("I ran the team.", [ct.HOPE], False),
        ):
            self.assertEqual(ct.is_only_hope(ct.Sentence(text, ids)), only, text)


if __name__ == "__main__":
    unittest.main()
