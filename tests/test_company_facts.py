"""A quote about an employer is kept only if one of its pages really has it."""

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

import company_facts as cf  # noqa: E402

PAGES = [
    (
        "https://acme.com/about",
        "Acme began with one nurse’s idea in 2006. We sell tea.",
    ),
    (cf.POSTING, "Join a team of 40 people who love good tea and long walks."),
]


class CheckedTest(unittest.TestCase):
    def quotes(self, *texts):
        return cf.checked([{"page": 1, "quote": t} for t in texts], PAGES)

    def test_real_quote_gets_the_page_it_is_on(self):
        got = self.quotes("a team of 40 people who love good tea")
        self.assertEqual([f.url for f in got], [cf.POSTING])

    def test_quote_marks_and_spacing_may_differ(self):
        got = self.quotes("“Acme began with one nurse's  idea in 2006.”")
        self.assertEqual(got[0].url, "https://acme.com/about")

    def test_changed_made_up_or_tiny_quotes_are_dropped(self):
        self.assertEqual(
            self.quotes(
                "Acme began with two nurses' idea in 2006.",
                "Acme is the best tea company in the world.",
                "We sell tea.",
            ),
            [],
        )

    def test_the_same_quote_is_kept_once(self):
        got = self.quotes(
            "Acme began with one nurse's idea in 2006.",
            "began with one nurse's idea in 2006",
        )
        self.assertEqual(len(got), 1)

    def test_odd_rows_are_ignored(self):
        self.assertEqual(cf.checked([None, {}, {"quote": None}], PAGES), [])


class GatherTest(unittest.TestCase):
    def test_a_bad_reply_means_no_facts(self):
        with (
            mock.patch.object(cf, "_site", return_value={}),
            mock.patch.object(cf.GeminiClient, "generate", return_value=("", {})),
        ):
            self.assertEqual(cf.gather("Acme", "", "posting"), [])


if __name__ == "__main__":
    unittest.main()
