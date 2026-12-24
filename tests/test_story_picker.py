"""Code, not the model, keeps a story from being told twice."""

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

import story_picker  # noqa: E402
from story_library import Line, Story  # noqa: E402


def story(id, *texts, employer="Acme", also=(), **kw):
    lines = [Line(t, also=list(also)) for t in texts]
    return Story(id, employer, "facts", ["src"], "morgan", lines=lines, **kw)


def role(count=2, floor=1, name="Acme", trim=0):
    return story_picker.Role(name, count, floor, trim)


def texts(roles):
    return [p.line.text for r in roles for p in r.picks]


class ChooseTest(unittest.TestCase):
    def choose(self, ranked, stories, *roles):
        return texts(story_picker.choose({"Acme": ranked}, list(roles), stories))

    def test_two_wordings_of_one_story_never_both_appear(self):
        s = [story("a", "a1", "a2"), story("b", "b1")]
        self.assertEqual(self.choose(["a/2", "a/1", "b/1"], s, role()), ["a2", "b1"])

    def test_a_line_that_tells_two_stories_spends_both(self):
        s = [story("a", "a1", also=["b"]), story("b", "b1"), story("c", "c1")]
        self.assertEqual(self.choose(["a/1", "b/1", "c/1"], s, role()), ["a1", "c1"])
        self.assertEqual(self.choose(["b/1", "a/1", "c/1"], s, role()), ["b1", "c1"])

    def test_invented_ids_and_other_employers_are_ignored(self):
        s = [story("a", "a1"), story("b", "b1"), story("z", "z1", employer="Zed")]
        got = self.choose(["nope/9", "z/1", "b/1"], s, role())
        self.assertEqual(got, ["b1", "a1"])

    def test_held_lines_are_never_offered(self):
        s = [story("a", "a1"), story("b", "b1")]
        s[0].lines[0].hold = "waiting"
        self.assertEqual(self.choose(["a/1", "b/1"], s, role()), ["b1"])

    def test_same_opening_verb_or_number_gives_way(self):
        s = [
            story("a", "Wrote the guide"),
            story("b", "Wrote the plan", "Drafted the plan"),
            story("c", "Raised replies to 62%"),
            story("d", "Kept replies at 62%"),
        ]
        ranked = ["a/1", "b/1", "b/2", "c/1", "d/1"]
        self.assertEqual(
            self.choose(ranked, s, role(4)),
            ["Wrote the guide", "Drafted the plan", "Raised replies to 62%"],
        )

    def test_always_goes_first_and_needs_waits_for_its_story(self):
        s = [
            story("key", "k1", needs=["task"]),
            story("task", "t1"),
            story("new", "n1", always=True),
        ]
        got = self.choose(["key/1", "task/1", "new/1"], s, role(3))
        self.assertEqual(got, ["n1", "t1", "k1"])

    def test_too_few_lines_is_an_error(self):
        with self.assertRaises(story_picker.PickError):
            self.choose([], [story("a", "a1")], role(3, floor=2))


class DropTest(unittest.TestCase):
    def test_drops_the_last_bullet_of_the_role_that_can_spare_it(self):
        s = [
            story("a", "a1"),
            story("b", "b1"),
            story("c", "c1", employer="Zed"),
            story("d", "d1", employer="Zed"),
        ]
        roles = story_picker.choose({}, [role(), role(name="Zed", trim=3)], s)
        self.assertEqual(story_picker.drop_one(roles), "d1")
        self.assertEqual(story_picker.drop_one(roles), "b1")
        self.assertIsNone(story_picker.drop_one(roles))

    def test_keeps_always_and_the_story_another_needs(self):
        s = [
            story("task", "t1"),
            story("key", "k1", needs=["task"]),
            story("new", "n1", always=True),
        ]
        roles = story_picker.choose({}, [role(3)], s)
        self.assertEqual(story_picker.drop_one(roles), "k1")
        self.assertEqual(story_picker.drop_one(roles), "t1")
        self.assertIsNone(story_picker.drop_one(roles))


class RankTest(unittest.TestCase):
    def rank(self, reply):
        with mock.patch.object(
            story_picker.gemini_client.GeminiClient,
            "generate",
            return_value=(reply, {}),
        ) as gen:
            out = story_picker.rank(
                {"job_title": "Writer"}, [role()], [story("a", "a1")]
            )
        return out, gen.call_args.args[2]

    def test_the_model_sees_ids_and_text(self):
        out, sent = self.rank('{"roles": [{"employer": "Acme", "ids": ["a/1"]}]}')
        self.assertEqual(out, {"Acme": ["a/1"]})
        self.assertIn("a/1: a1", sent)

    def test_an_empty_answer_is_an_error(self):
        with self.assertRaises(story_picker.PickError):
            self.rank("{}")


if __name__ == "__main__":
    unittest.main()
