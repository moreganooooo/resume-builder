import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import kb_history  # noqa: E402


@unittest.skipUnless(shutil.which("git"), "git not installed")
class KbHistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.profile_dir = os.path.join(self.tmp, "profiles", "sam")
        self.data_dir = os.path.join(self.tmp, "data", "sam")
        for folder in (os.path.join(self.profile_dir, "knowledge_base"), self.data_dir):
            os.makedirs(folder)
        for patcher in (
            patch.dict(
                os.environ, {"RESUME_HISTORY_DIR": os.path.join(self.tmp, "history")}
            ),
            patch(
                "kb_history.profile_paths.profile_root", return_value=self.profile_dir
            ),
            patch("kb_history.profile_paths.data_dir", return_value=self.data_dir),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cv = self._write("knowledge_base/cv.md", "one\n")

    def _write(self, rel, text, root=None):
        path = os.path.join(root or self.profile_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def _read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def _tracked(self, label="profile"):
        return set(kb_history._git(label, "sam", "ls-files").split())

    def test_saves_only_when_something_changed(self):
        self.assertEqual(kb_history.save("first", "sam")["profile"], 1)
        self.assertEqual(kb_history.save("again", "sam")["profile"], 0)
        self.assertEqual([r[2] for r in kb_history.versions("cv.md", "sam")], ["first"])

    def test_secrets_databases_and_backups_are_never_saved(self):
        for name in (
            ".env",
            ".env.json",
            ".linkedin_cookie",
            "session_cookies.json",
            "access_token.txt",
            "data.db",
            "signature.png",
            "knowledge_base/cv.bak-20261001.md",
            "knowledge_base/verified_tools.json.backup-20260820",
            "knowledge_base/embedding_cache_ge2_d768.keys.json",
            "knowledge_base/backups/old.csv",
        ):
            self._write(name, "x")
        self._write("kb_snapshots/20261012/cv.md", "x", self.data_dir)
        self._write("benchmark/lines.csv", "x", self.data_dir)
        kb_history.save("first", "sam")
        self.assertEqual(self._tracked(), {"knowledge_base/cv.md"})
        self.assertEqual(self._tracked("data"), {"benchmark/lines.csv"})

    def test_nothing_is_written_inside_the_synced_folders(self):
        kb_history.save("first", "sam")
        self.assertEqual(os.listdir(self.profile_dir), ["knowledge_base"])
        self.assertEqual(os.listdir(self.data_dir), [])

    def test_restore_brings_back_a_version_and_can_be_undone(self):
        kb_history.save("first", "sam")
        first = kb_history.versions("cv.md", "sam")[0][0]
        self._write("knowledge_base/cv.md", "two, never saved\n")
        kb_history.restore("cv.md", first, "sam")
        self.assertEqual(self._read(self.cv), "one\n")
        before = [
            r[0]
            for r in kb_history.versions("cv.md", "sam")
            if r[2].startswith("before restoring")
        ]
        kb_history.restore("cv.md", before[0], "sam")
        self.assertEqual(self._read(self.cv), "two, never saved\n")

    def test_restore_brings_back_a_deleted_file(self):
        kb_history.save("first", "sam")
        first = kb_history.versions("cv.md", "sam")[0][0]
        os.remove(self.cv)
        kb_history.save("deleted", "sam")
        kb_history.restore("cv.md", first, "sam")
        self.assertEqual(self._read(self.cv), "one\n")

    def test_unknown_file_or_version_is_an_error_and_changes_nothing(self):
        kb_history.save("first", "sam")
        for path, version in (
            ("nope.md", "HEAD"),
            ("cv.md", "abc123"),
            ("cv.md", "--force"),
        ):
            with self.assertRaises(kb_history.HistoryError):
                kb_history.restore(path, version, "sam")
        self.assertEqual(self._read(self.cv), "one\n")

    def test_bare_name_means_the_live_knowledge_base_file(self):
        self._write("archive/cv.md", "old copy\n", self.data_dir)
        kb_history.save("first", "sam")
        self.assertEqual(
            kb_history._locate("cv.md", "sam"), ("profile", "knowledge_base/cv.md")
        )

    def test_name_in_two_other_places_asks_which(self):
        self._write("a/notes.md", "x\n", self.data_dir)
        self._write("b/notes.md", "x\n", self.data_dir)
        kb_history.save("first", "sam")
        with self.assertRaisesRegex(kb_history.HistoryError, "more than one"):
            kb_history.versions("notes.md", "sam")
        self.assertEqual(len(kb_history.versions("a/notes.md", "sam")), 1)

    def test_missing_git_warns_instead_of_stopping_a_build(self):
        with patch("kb_history.subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertIn("Could not save", kb_history.save_quietly("run", "sam"))


if __name__ == "__main__":
    unittest.main()
