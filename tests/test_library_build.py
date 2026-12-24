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
from story_library import Line, Story  # noqa: E402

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

    def problems(self, text):
        return len(lb.year_problems({"SUMMARY_TEXT": text}, {"Acme Co": 8}))

    def test_a_year_count_must_name_its_employer(self):
        self.assertEqual(self.problems("In 8 years at Acme, I wrote."), 0)
        self.assertEqual(self.problems("<b>I led.</b> Over eight years at Acme."), 0)
        self.assertEqual(self.problems("I spent 8 years answering phones."), 1)
        self.assertEqual(self.problems("I was at Acme. I filed for eight years."), 1)

    def test_a_wrong_or_rounded_up_count_is_caught(self):
        self.assertEqual(self.problems("I spent 10 years at Acme."), 1)
        self.assertEqual(self.problems("I spent 8+ years at Acme."), 1)
        self.assertEqual(self.problems("Many years at Acme taught me."), 1)
        self.assertEqual(self.problems("I start the school year early."), 0)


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

    def test_a_blocking_problem_outweighs_small_ones(self):
        self.assertLess(
            lb._weight(["Date anchor: x", "Vague count: y"]), lb._weight(["Bad"])
        )

    def test_an_invented_title_falls_back_to_an_approved_one(self):
        with mock.patch.object(lb.normalize_resume, "normalize", side_effect=dict):
            data = lb._assemble(
                {"TITLE_1": "Chief", "WHY_TEXT": "w"}, roles(), TITLES, {}, False
            )
        self.assertEqual(data["EXPERIENCE"][0]["title"], "Writer")
        self.assertEqual(data["WHY_TEXT"], "")
        self.assertNotIn("TITLE_1", data)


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
