"""Tests for approved_frame.py, which finishes a resume without a model."""

import os
import sys
import unittest
from dataclasses import replace

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import approved_frame as af  # noqa: E402
import gemini_client  # noqa: E402
import story_picker  # noqa: E402
from cited_text import Sentence  # noqa: E402
from story_library import Frame, FrameLine, Line, Story  # noqa: E402

TEA = Frame(
    "tea",
    "TEA WRITER | LABELS & LEAFLETS",
    [
        FrameLine("Tea writer who loves labels.", ["labels"], opens=True),
        FrameLine("I know every leaf by its smell.", ["labels", "nose"]),
        FrameLine("I steep before I speak.", ["calm"]),
        FrameLine("I won 9 medals.", ["medals"], hold="no proof"),
    ],
    ["**Tea:** Labels, Leaflets, Blending"],
)
DESK = Frame(
    "desk",
    "DESK CLERK | FILES & PHONES",
    [
        FrameLine("Desk clerk who keeps files tidy.", ["files"], opens=True),
        FrameLine("I steep before I speak, at every desk.", ["calm"]),
        FrameLine("I answer phones with care.", ["phones"]),
    ],
    ["**Desk:** Files, Phones"],
    office=True,
)
JOB = {"job_title": "Tea Label Writer", "description": "Write labels for our teas."}


def texts(slots):
    return [s.text for _, slot in sorted(slots.items()) for s in slot]


class SummaryTest(unittest.TestCase):
    def fill(self, kept, want=3, fits=lambda s: True):
        return texts(af.summary(kept, [TEA, DESK], want, fits))

    def test_from_nothing_it_opens_once_and_tells_nothing_twice(self):
        self.assertEqual(
            self.fill({}, want=9),
            [
                "Tea writer who loves labels.",
                "I steep before I speak.",
                "I answer phones with care.",
            ],
        )

    def test_the_writers_own_sentences_stay_and_only_the_gap_is_filled(self):
        kept = {0: [Sentence("I write.", ["x"])], 2: [Sentence("I nap.", ["y"])]}
        self.assertEqual(
            self.fill(kept),
            ["I write.", "I nap.", "I know every leaf by its smell."],
        )
        self.assertEqual(len(kept), 2)

    def test_a_missing_opening_goes_first(self):
        kept = {1: [Sentence("I nap.", ["y"])], 2: [Sentence("I row.", ["z"])]}
        self.assertEqual(self.fill(kept)[0], "Tea writer who loves labels.")

    def test_the_opening_uses_the_jobs_title_and_never_another_kind_of_job(self):
        frames, yes = [TEA, DESK], lambda s: True
        self.assertEqual(
            texts(af.summary({}, frames, 1, yes, "Label Maker")),
            ["Label Maker who loves labels."],
        )
        shut = lambda s: "who" not in s.text  # noqa: E731
        self.assertNotIn(0, af.summary({}, [TEA, DESK], 2, shut))

    def test_a_full_summary_still_gets_an_opening(self):
        kept = {n: [Sentence(f"I nap {n}.", [str(n)])] for n in (1, 2, 3)}
        self.assertEqual(len(self.fill(kept)), 4)

    def test_a_held_or_unfit_sentence_is_never_used(self):
        got = self.fill({}, want=9, fits=lambda s: "steep" not in s.text)
        self.assertFalse([t for t in got if "medals" in t or "steep" in t])


class ChoiceTest(unittest.TestCase):
    def test_the_closest_frame_comes_first_but_office_jobs_keep_theirs(self):
        self.assertEqual(af.nearest(JOB, [DESK, TEA], office=False)[0].id, "tea")
        self.assertEqual(af.nearest(JOB, [DESK, TEA], office=True)[0].id, "desk")

    def test_a_word_in_the_title_outweighs_the_wording_of_the_posting(self):
        job = {"job_title": "Phone Host", "description": "labels leaflets blending"}
        desk = replace(DESK, office=False, titles=["phone"])
        self.assertEqual(af.nearest(job, [TEA, desk], office=False)[0].id, "desk")

    def test_lines_are_ranked_by_the_words_they_share_with_the_job(self):
        def told(id, text):
            return Story(id, "Tea Co", text, ["x"], "morgan", lines=[Line(text)])

        ranked = af.rank_lines(
            JOB,
            [story_picker.Role("Tea Co", 1, 1, 0)],
            [told("a", "Swept floors"), told("b", "Wrote tea labels")],
        )
        self.assertEqual(ranked, {"Tea Co": ["b/1", "a/1"]})

    def test_only_skills_the_posting_names_whole_count_as_keywords(self):
        job = {"description": "Must know Excel and copywriting."}
        self.assertEqual(
            af.keywords(job, ["Excel", "Copy", "Copywriting"])["hard_skills"],
            ["Excel", "Copywriting"],
        )


class TaglineTest(unittest.TestCase):
    def tagline(self, title, limit=56):
        return af.written({"job_title": title}, TEA, limit)["TAGLINE"]

    def test_uses_the_jobs_title_unless_it_claims_a_rank(self):
        self.assertEqual(
            self.tagline("Label Writer (Remote)"), "LABEL WRITER | LABELS & LEAFLETS"
        )
        self.assertEqual(self.tagline("Senior Label Writer"), TEA.tagline)

    def test_always_fits_the_template(self):
        long = "Writer of Extremely Long Labels"
        self.assertEqual(self.tagline(long, 32), TEA.tagline)
        self.assertEqual(self.tagline(long, 12), "TEA WRITER")


class WithoutAiTest(unittest.TestCase):
    def test_no_call_leaves_the_program(self):
        # Under tests a real call raises, so an answer proves none was made.
        with gemini_client.without_ai():
            client = gemini_client.GeminiClient
            self.assertEqual(client.generate("m", "s", "c"), (None, {}))
            self.assertIsNone(client.embed("text"))
            self.assertIsNone(gemini_client.generate_first_free(["m"], "s", "c"))
            with gemini_client.without_ai(False):  # an inner "on" can't undo it
                self.assertEqual(client.generate("m", "s", "c"), (None, {}))
        self.assertFalse(gemini_client._AI_OFF[0])


if __name__ == "__main__":
    unittest.main()
