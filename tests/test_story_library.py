import copy
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import benchmark  # noqa: E402
import claims_ledger  # noqa: E402
import story_library as lib  # noqa: E402

NO_LEDGER = claims_ledger.load({})
RAW = {
    "stories": [
        {
            "id": "pod",
            "employer": "Acme",
            "facts": "Coached a pod of 4-6 reps. Connect rate 14% vs 8%.",
            "sources": ["notes"],
            "basis": "document",
            "lines": [{"text": "Coached a pod that beat the team, 14% to 8%"}],
        },
        {
            "id": "map",
            "employer": "Acme",
            "facts": "Built a ten-step process map.",
            "sources": ["site"],
            "basis": "morgan",
            "lines": [{"text": "Built a 10-step process map"}],
        },
    ]
}


def raw(**line):
    data = copy.deepcopy(RAW)
    data["stories"][0]["lines"] = [line]
    return data


class ParseTest(unittest.TestCase):
    def test_a_typo_is_an_error_not_a_dropped_hold(self):
        for line in ({"text": "x", "hodl": "why"}, {"text": "x", "hold": ""}, {}):
            with self.subTest(line=line), self.assertRaises(lib.LibraryError):
                lib.parse(raw(**line))

    def test_stories_need_facts_sources_and_a_known_basis(self):
        for key, value in (("facts", ""), ("sources", []), ("basis", "guess")):
            data = copy.deepcopy(RAW)
            data["stories"][0][key] = value
            with self.subTest(key=key), self.assertRaises(lib.LibraryError):
                lib.parse(data)

    def test_repeated_id_and_wrong_shape(self):
        data = copy.deepcopy(RAW)
        data["stories"][1]["id"] = "pod"
        for bad in (data, None, [], {"stories": None}, {"stories": ["x"]}):
            with self.assertRaises(lib.LibraryError):
                lib.parse(bad)

    def test_held_lines_are_not_usable(self):
        story = lib.parse(raw(text="x", hold="unsure"))[0]
        self.assertEqual(story.usable(), [])
        self.assertEqual(len(story.lines), 1)


class ProblemsTest(unittest.TestCase):
    def check(self, data, **kw):
        return lib.problems(lib.parse(data), ledger=NO_LEDGER, **kw)

    def test_clean_and_number_words_match_digits(self):
        self.assertEqual(self.check(RAW), [])

    def test_number_missing_from_the_facts(self):
        found = self.check(raw(text="Coached a pod to a 41% connect rate"))
        self.assertEqual(len(found), 1)
        self.assertIn("41", found[0])

    def test_a_held_line_is_not_checked_for_numbers(self):
        self.assertEqual(self.check(raw(text="Hit 41%", hold="unsure")), [])

    def test_also_brings_in_the_other_storys_facts(self):
        text = "Coached a pod on a ten-step process map"
        self.assertEqual(len(self.check(raw(text=text))), 1)
        self.assertEqual(self.check(raw(text=text, also=["map"])), [])

    def test_also_must_name_another_story_at_the_same_employer(self):
        self.assertIn("unknown", self.check(raw(text="x", also=["nope"]))[0])
        self.assertIn("unknown", self.check(raw(text="x", also=["pod"]))[0])
        data = raw(text="x", also=["map"])
        data["stories"][1]["employer"] = "Other"
        self.assertIn("another employer", self.check(data)[0])

    def test_same_line_twice(self):
        found = self.check(raw(text="Built a 10-step process map"))
        self.assertTrue(any("also under" in f for f in found))

    def test_never_claim_phrase(self):
        ledger = claims_ledger.load(
            {
                "claims_ledger": {
                    "banned_phrases": [{"text": "bag", "pattern": r"carried a bag"}]
                }
            }
        )
        found = lib.problems(lib.parse(raw(text="Carried a bag")), ledger=ledger)
        self.assertIn("never-claim", found[0])

    def test_fit(self):
        text = RAW["stories"][0]["lines"][0]["text"]
        other = {"Built a 10-step process map": [1, 5]}
        for shape, words in (
            ([3, 9], "3 lines"),
            ([2, 4], "4-word"),
            (None, "measured"),
        ):
            measured = {**other, **({text: shape} if shape else {})}
            with self.subTest(shape=shape):
                self.assertIn(words, self.check(RAW, measured=measured)[0])
        self.assertEqual(self.check(RAW, measured={**other, text: [2, 5]}), [])


class ShapesTest(unittest.TestCase):
    def test_lines_that_share_an_opening(self):
        a, b = "Led a team on outreach and tone", "Led a team on outreach and call flow"
        printed = ["Name", "Led a team on outreach", "and tone"]
        printed += ["Led a team on outreach", "and call flow"]
        self.assertEqual(lib.shapes(printed, [a, b]), {a: [2, 2], b: [2, 3]})

    def test_quotes_dashes_and_a_break_after_a_hyphen(self):
        text = "Ran “Sample Sent” for 4–6 reps with long-untouched records"
        printed = ['Ran "Sample Sent" for 4-6 reps with long-', "untouched records"]
        self.assertEqual(lib.shapes(printed, [text]), {text: [2, 2]})

    def test_a_missing_line_does_not_hide_the_next(self):
        self.assertEqual(
            lib.shapes(["Second"], ["First", "Second"]), {"Second": [1, 1]}
        )


class RenderedWidowsTest(unittest.TestCase):
    def test_a_bullet_with_curly_quotes_is_checked(self):
        """These matched nothing in the PDF's plain text, so they passed."""
        bullet = "Created “Sample Sent” plays for prospects and former customers"
        data = {"EXPERIENCE": [{"achievements": [bullet]}]}
        printed = ['Created "Sample Sent" plays for prospects and', "former customers"]
        with mock.patch.object(benchmark, "_pdf_lines", return_value=printed):
            self.assertEqual(
                benchmark.rendered_widows("x.pdf", data), [(bullet, "former customers")]
            )


class AboutTest(unittest.TestCase):
    def load(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            where = os.path.join(tmp, "library.yml")
            with open(where, "w", encoding="utf-8") as f:
                f.write(body)
            with mock.patch.object(lib, "path", return_value=where):
                return lib.load_about(), lib.load_skills()

    def test_reads_facts_and_skills(self):
        about, skills = self.load("about: [{id: a, facts: Likes tea}]\nskills: [Tea]\n")
        self.assertEqual((about[0].id, about[0].lines), ("a", []))
        self.assertEqual(skills, ["Tea"])
        self.assertEqual(self.load("stories: []"), ([], []))

    def test_a_typo_is_an_error(self):
        for body in ("about: [{id: a, fact: x}]", "about: [{id: a}]", "skills: Tea"):
            with self.assertRaises(lib.LibraryError, msg=body):
                self.load(body)


if __name__ == "__main__":
    unittest.main()
