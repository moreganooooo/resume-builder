"""Tests for paste_writer.py, which lets a chat app stand in for the API."""

import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import gemini_client  # noqa: E402
import paste_writer as pw  # noqa: E402

SCHEMA = {"type": "object", "properties": {"TEA": {}}, "required": ["TEA"]}
GOOD = 'Sure!\n```json\n{"TEA": "green"}\n```'


class AskTest(unittest.TestCase):
    def ask(self, replies, typed=None):
        typed = typed or [""] * len(replies)
        with (
            mock.patch.object(pw, "_copy") as copy,
            mock.patch.object(pw, "_paste", side_effect=replies),
            mock.patch("builtins.input", side_effect=typed),
        ):
            return pw.ask("Rules", "Job", SCHEMA), copy

    def test_a_reply_wrapped_in_chat_is_still_an_answer(self):
        got, copy = self.ask([GOOD])
        self.assertEqual(gemini_client.GeminiClient.parse_json(got), {"TEA": "green"})
        self.assertIn('"required": ["TEA"]', copy.call_args[0][0])

    def test_it_asks_again_until_the_reply_is_whole(self):
        question = pw.prompt("Rules", "Job", SCHEMA)
        got, _ = self.ask([question, "hello", '{"OTHER": 1}', '{"TEA": "black"}'])
        self.assertIn("black", got)

    def test_skipping_or_a_closed_terminal_gives_no_answer(self):
        self.assertIsNone(self.ask([], ["s"])[0])
        self.assertIsNone(self.ask([], [EOFError()])[0])


class ByHandTest(unittest.TestCase):
    def test_the_stand_in_is_only_asked_inside_the_block(self):
        self.assertIsNone(gemini_client.ask_by_hand("s", "c", SCHEMA))
        with gemini_client.by_hand(lambda *a: "answer"):
            self.assertEqual(gemini_client.ask_by_hand("s", "c", SCHEMA), "answer")
        self.assertIsNone(gemini_client.ask_by_hand("s", "c", SCHEMA))


if __name__ == "__main__":
    unittest.main()
