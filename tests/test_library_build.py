"""Bullets, job titles and years come from files, never from the model."""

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

import library_build as lb  # noqa: E402
import story_picker  # noqa: E402
from story_library import Frame, FrameLine, Line, Story  # noqa: E402

TITLES = {"Acme": ["Writer", "Editor + Writer"]}


def story(id, text, **kw):
    return Story(id, "Acme", "facts", ["src"], "morgan", lines=[Line(text)], **kw)


STORIES = [story("a", "Wrote guides"), story("b", "Edited news")]


def roles(floor=1):
    role = story_picker.Role("Acme", 2, floor, 0)
    return story_picker.choose({}, [role], STORIES)


class YearsTest(unittest.TestCase):
    def test_whole_years_only(self):
        self.assertEqual(lb.years_at("08/2016 – 08/2024"), 8)
        self.assertEqual(lb.years_at("11/2006 – 05/2008"), 1)

    def test_two_contracts_or_bare_years_give_no_total(self):
        self.assertEqual(lb.years_at("08/2025 and 11/2026 – 12/2026"), 0)
        self.assertEqual(lb.years_at("2008 – 2010"), 0)
        self.assertEqual(lb.years_at(""), 0)


class StraysTest(unittest.TestCase):
    def strays(self, text, title):
        data = {"EXPERIENCE": [{"title": title, "achievements": [text]}]}
        return lb.strays(data, STORIES, TITLES)

    def test_library_text_passes_with_or_without_the_industry_tag(self):
        self.assertEqual(self.strays("Wrote guides", "Writer"), [])
        self.assertEqual(self.strays("Wrote guides", "Editor + Writer (SaaS)"), [])

    def test_one_changed_word_is_caught(self):
        self.assertEqual(len(self.strays("Wrote all guides", "Writer")), 1)
        self.assertEqual(len(self.strays("Wrote guides", "Head Writer (SaaS)")), 1)

    def test_a_held_line_is_not_approved(self):
        held = [Story("a", "Acme", "f", ["s"], "morgan", lines=[Line("X", hold="no")])]
        data = {"EXPERIENCE": [{"title": "Writer", "achievements": ["X"]}]}
        self.assertEqual(len(lb.strays(data, held, TITLES)), 1)


class TextTest(unittest.TestCase):
    def test_only_problems_the_writer_can_fix(self):
        found = [
            "Bullet is long: 'Wrote guides'",
            "'9' appears in both the Summary and a bullet: 'Wrote guides'",
            "Tagline too long",
        ]
        self.assertEqual(lb._text_issues(found, roles()), found[1:])

    def test_unverified_skills_are_dropped_and_empty_rows_go(self):
        data = {"SKILLS": ["**Tools:** Word, Magic", "**Odd:** Spells"]}
        bad = [
            f"Strict Semantic Guardrail: Hallucinated skill or tool detected: '{s}' (x)"
            for s in ("Magic", "Spells")
        ]
        self.assertEqual(lb._drop_unverified(data, bad)["SKILLS"], ["**Tools:** Word"])

    def test_a_phrase_that_is_not_a_skill_to_claim_goes_too(self):
        data = {"SKILLS": ["**CRM:** Reports, CRM Administration, Data Hygiene"]}
        self.assertEqual(
            lb._drop_unverified(data, [])["SKILLS"], ["**CRM:** Reports, Data Hygiene"]
        )

    def test_skills_are_tidied_without_asking_the_model(self):
        long = ", ".join(f"Skill Number {n}" for n in range(12))
        data = {"SKILLS": ["**A:** data entry, Editing And Proofing", f"**B:** {long}"]}
        rows = lb._tidy_skills(data)["SKILLS"]
        self.assertEqual(rows[0], "**A:** Data Entry, Editing and Proofing")
        self.assertLessEqual(len(rows[1].replace("*", "")), lb.MAX_SKILLS_ROW)
        again = lb._tidy_skills({"SKILLS": ["**A:** Word", "**B:** word"]})
        self.assertEqual(again["SKILLS"], ["**A:** Word"])

    def test_a_blocking_problem_outweighs_more_sentences(self):
        self.assertLess(
            lb._weight({"_said": [1]}, ["Vague count: y"]),
            lb._weight({"_said": [1, 2]}, ["Something fatal"]),
        )
        self.assertLess(
            lb._weight({"_said": [1, 2]}, []), lb._weight({"_said": [1]}, [])
        )


class FactCheckTest(unittest.TestCase):
    SOURCES = {"a": "Wrote two guides.", "web-1": 'The company says: "Tea first."'}

    def check(self, written, verdicts, failed=None, kept=None):
        failed = {} if failed is None else failed
        kept = kept or {p: {} for p in lb.PARTS}
        with mock.patch.object(lb.cited_text, "read_twice", return_value=(verdicts, 2)):
            return lb._fact_check(written, self.SOURCES, {}, "", failed, kept)[:2]

    def test_only_backed_sentences_are_kept(self):
        written = {
            "SUMMARY": [
                {"text": "I wrote two guides. I wrote all guides.", "sources": ["a"]},
                {"text": "I wrote nine guides.", "sources": ["a"]},
            ]
        }
        said, wrong = self.check(written, ["", "'all guides': says two"])
        texts = {n: [s.text for s in slot] for n, slot in said["SUMMARY"].items()}
        self.assertEqual(texts, {0: ["I wrote two guides."]})
        self.assertEqual(set(wrong), {("SUMMARY", 0), ("SUMMARY", 1)})

    def test_a_sentence_caught_once_stays_caught(self):
        written = {"SUMMARY": [{"text": "I wrote all guides.", "sources": ["a"]}]}
        failed = {}
        self.check(written, ["says two"], failed)
        said, wrong = self.check(written, [], failed)
        self.assertEqual((said["SUMMARY"], len(wrong)), ({}, 1))

    def test_a_finished_sentence_is_not_read_again(self):
        line = lb.cited_text.Sentence("I wrote two guides.", ["a"])
        written = {"SUMMARY": [{"text": line.text, "sources": ["a"]}]}
        kept = {p: {} for p in lb.PARTS} | {"SUMMARY": {0: [line]}}
        with mock.patch.object(lb.cited_text, "read_twice") as read:
            said, wrong, _ = lb._fact_check(written, self.SOURCES, {}, "", {}, kept)
        read.assert_not_called()
        self.assertEqual((said["SUMMARY"], wrong), ({0: [line]}, {}))

    def merge(self, kept, said, wrong=None):
        """SUMMARY only, as {place: (text, source)} in and {place: text} out."""
        wrong = {} if wrong is None else wrong
        empty = {p: {} for p in lb.PARTS}
        slots = [
            empty
            | {
                "SUMMARY": {
                    n: [lb.cited_text.Sentence(t, [i])] for n, (t, i) in d.items()
                }
            }
            for d in (kept, said)
        ]
        bullets = [{"company": "Acme", "achievements": ["Sold 40 kilos of tea"]}]
        out = lb._merge(*slots, wrong, bullets, {"calm"})["SUMMARY"]
        return {n: slot[0].text for n, slot in out.items()}

    def test_an_older_sentence_fills_a_place_the_new_draft_got_wrong(self):
        kept = {0: ("Old one.", "a"), 1: ("Old two.", "b")}
        self.assertEqual(
            self.merge(kept, {0: ("New one.", "c")}), {0: "New one.", 1: "Old two."}
        )

    def test_no_story_is_told_twice_but_a_trait_may_come_up_again(self):
        self.assertEqual(
            self.merge({1: ("Old.", "a")}, {0: ("New.", "a")}), {0: "New."}
        )
        self.assertEqual(
            len(self.merge({1: ("Old.", "calm")}, {0: ("New.", "calm")})), 2
        )

    def test_a_sentence_that_repeats_a_bullet_is_sent_back(self):
        wrong = {}
        self.assertEqual(self.merge({}, {0: ("I sold 40 kilos.", "a")}, wrong), {})
        self.assertIn("repeats a finished bullet", wrong[("SUMMARY", 0)][0])

    def test_a_why_that_repeats_the_summary_is_sent_back(self):
        def slots(summary, why):
            made = {part: {} for part in lb.PARTS}
            for part, text in (("SUMMARY", summary), ("WHY_SECOND", why)):
                if text:
                    made[part][0] = [lb.cited_text.Sentence(text, ["calm"])]
            return made

        shared = "I am curious about what good tea can do for a team."
        # Whichever of the two was finished first, the Why gives way.
        for kept, said in (
            (slots("", ""), slots(shared, shared)),
            (slots(shared, ""), slots("", shared)),
            (slots("", shared), slots(shared, "")),
        ):
            wrong = {}
            out = lb._merge(kept, said, wrong, [], {"calm"})
            self.assertEqual(len(out["SUMMARY"]), 1)
            self.assertEqual(out["WHY_SECOND"], {})
            self.assertIn("repeats the Summary", wrong[("WHY_SECOND", 0)][0])

    def assemble(self, *why):
        said = {p: [] for p in lb.PARTS}
        said["SUMMARY"] = [lb.cited_text.Sentence(t, ["a"]) for t in ("One.", "Two.")]
        said["WHY_FIRST"] = [lb.cited_text.Sentence(t, [i]) for t, i in why]
        written = {"TITLE_1": "Chief", "SUMMARY": "raw", "SKILLS": []}
        with mock.patch.object(lb.normalize_resume, "normalize", side_effect=dict):
            return lb._assemble(
                written, said, roles(), TITLES, {"company_name": "Tea Co"}
            )

    def test_an_invented_title_falls_back_to_an_approved_one(self):
        data = self.assemble()
        self.assertEqual(data["EXPERIENCE"][0]["title"], "Writer")
        self.assertNotIn("TITLE_1", data)
        self.assertNotIn("SUMMARY", data)
        self.assertEqual(data["SUMMARY_TEXT"], "<strong>One.</strong> Two.")

    def test_a_why_needs_something_about_the_company(self):
        self.assertEqual(
            self.assemble(("I write.", "a"), ("I care.", "a"))["WHY_TEXT"], ""
        )
        data = self.assemble(("Tea comes first.", "web-1"), ("I write.", "a"))
        self.assertEqual(data["SECTION_WHY"], "Why Tea Co?")
        self.assertEqual(
            data["WHY_TEXT"], "<p><em>Tea comes first.</em> <em>I write.</em></p>"
        )

    def test_a_short_summary_blocks_the_resume(self):
        said = [{"part": "SUMMARY"}] * 2
        self.assertEqual(len(lb._too_short(said)), 1)
        self.assertEqual(lb._too_short(said * 2), [])


class ApprovedTextTest(unittest.TestCase):
    """What a build falls back on when the models leave a gap."""

    def drafts(self, written, kept):
        frame = Frame(
            "tea",
            "TEA WRITER | LABELS",
            [
                FrameLine("I love labels.", ["a"], opens=True),
                FrameLine("I sold 40 kilos.", ["b"]),  # repeats a bullet
                FrameLine("I steep before I speak.", ["c"]),
                FrameLine("I nap at noon.", ["d"]),
            ],
            ["**Tea:** Labels"],
        )
        bullets = [{"company": "Tea Co", "achievements": ["Sold 40 kilos of tea"]}]
        sources = {"a": "", "b": "Sold 40 kilos.", "c": "", "d": "", "x": ""}
        job = {"job_title": "Label Writer", "description": "labels"}
        with mock.patch.object(lb.story_library, "load_frames", return_value=[frame]):
            return list(
                lb._from_approved(job, False, written, kept, sources, {}, bullets, 56)
            )

    def said(self, draft):
        return [s.text for _, x in sorted(draft[1]["SUMMARY"].items()) for s in x]

    def test_a_short_draft_is_topped_up_before_it_is_replaced(self):
        kept = {part: {} for part in lb.PARTS}
        kept["SUMMARY"][0] = [lb.cited_text.Sentence("I write.", ["x"])]
        kept["WHY_FIRST"][0] = [lb.cited_text.Sentence("Tea is good.", ["x"])]
        written = {"TAGLINE": "MINE"}
        (first, level, gap), (second, last, _) = self.drafts(written, kept)
        self.assertEqual((level, last), ("filled", "basic"))
        self.assertIs(first[0], written)
        self.assertEqual(
            self.said(first), ["I write.", "I steep before I speak.", "I nap at noon."]
        )
        self.assertIn("2 of the Summary", gap)
        self.assertEqual(first[1]["WHY_FIRST"], kept["WHY_FIRST"])
        self.assertEqual(second[1]["WHY_FIRST"], {})

    def test_with_no_draft_at_all_the_resume_is_approved_text(self):
        ((draft, _, _),) = self.drafts({}, {part: {} for part in lb.PARTS})
        self.assertEqual(draft[0]["TAGLINE"], "LABEL WRITER | LABELS")
        self.assertEqual(
            self.said(draft),
            ["I love labels.", "I steep before I speak.", "I nap at noon."],
        )

    def test_a_writer_that_never_answers_is_not_an_error(self):
        with mock.patch.object(lb, "generate_first_free", return_value=None):
            for answer in (
                {"return_value": (None, {})},
                {"side_effect": lb.SustainedFailureError("quota")},
            ):
                with mock.patch.object(lb.GeminiClient, "generate", **answer):
                    self.assertIsNone(lb._write("s", "ask", {"response_schema": {}}))


class FitTest(unittest.TestCase):
    def fit(self, pages, floor=1):
        """Renders as the given page counts, one per attempt."""
        picked = roles(floor)
        data = {
            "WHY_TEXT": "why",
            "SECTION_WHY": "Why?",
            "EXPERIENCE": [{"achievements": [p.line.text for p in picked[0].picks]}],
        }
        engine = mock.Mock()
        engine._run_pdf_render.side_effect = [(n, None, "") for n in pages]
        with (
            mock.patch.object(lb, "render_html"),
            mock.patch.object(lb.orc, "_page1_overflow_roles", return_value=[]),
        ):
            got = lb._fit(engine, data, picked, {}, {"html": "h", "pdf": "p"})
        return got, data

    def test_drops_the_least_useful_bullet_first(self):
        got, data = self.fit([3, 2])
        self.assertEqual(got, 2)
        self.assertEqual(data["EXPERIENCE"][0]["achievements"], ["Wrote guides"])
        self.assertTrue(data["WHY_TEXT"])

    def test_the_why_goes_only_when_no_bullet_can(self):
        got, data = self.fit([3, 2], floor=2)
        self.assertEqual(got, 2)
        self.assertEqual(len(data["EXPERIENCE"][0]["achievements"]), 2)
        self.assertEqual(data["WHY_TEXT"], "")

    def test_gives_up_instead_of_looping(self):
        self.assertEqual(self.fit([3, 3], floor=2)[0], 3)


if __name__ == "__main__":
    unittest.main()
