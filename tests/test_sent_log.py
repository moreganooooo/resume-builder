import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import cli  # noqa: E402
import jd_manager  # noqa: E402
import sent_log  # noqa: E402
from click.testing import CliRunner  # noqa: E402


class SentLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _jd(self, name, title, company, **extra):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"job_title": title, "company_name": company, **extra}, f)
        return path

    def test_record_send_tags_the_jd_and_marks_it_applied(self):
        path = self._jd("a.json", "Lifecycle Marketing Manager", "Acme")
        sent_log.record_send(path, "Marketing ", "Campaign", 12)
        sent = jd_manager.read_sent_record(path)
        self.assertEqual(
            (sent["kind"], sent["angle"], sent["review_minutes"]),
            ("marketing", "campaign", 12),
        )
        self.assertEqual(jd_manager.read_application_status(path)["status"], "Applied")

    def test_record_send_keeps_a_status_already_past_applied(self):
        path = self._jd("a.json", "Role", "Acme", _application={"status": "Interview"})
        sent_log.record_send(path, "sales", "sales", 5)
        self.assertEqual(
            jd_manager.read_application_status(path)["status"], "Interview"
        )

    def test_find_jobs_needs_every_word_in_title_company_or_file_name(self):
        hit = self._jd("acme_lifecycle.json", "Lifecycle Marketing Manager", "Acme")
        self._jd("other.json", "Lifecycle Marketing Manager", "Globex")
        found = sent_log.find_jobs(
            "ACME lifecycle", paths=[hit, os.path.join(self.tmp, "other.json")]
        )
        self.assertEqual([r["path"] for r in found], [hit])

    def test_recent_untagged_leaves_out_logged_resumes(self):
        logged = self._jd("a.json", "Role A", "Acme", _sent={"kind": "sales"})
        fresh = self._jd("b.json", "Role B", "Globex")
        rows = sent_log.recent_untagged(paths=[logged, fresh])
        self.assertEqual([r["path"] for r in rows], [fresh])

    def test_report_groups_replies_and_minutes_by_angle_and_kind(self):
        paths = [
            self._jd(
                "a.json",
                "A",
                "A",
                _sent={"kind": "marketing", "angle": "campaign", "review_minutes": 10},
                _application={"status": "Interview"},
            ),
            self._jd(
                "b.json",
                "B",
                "B",
                _sent={"kind": "marketing", "angle": "campaign", "review_minutes": 20},
                _application={"status": "Applied"},
            ),
            self._jd(
                "c.json",
                "C",
                "C",
                _sent={"kind": "admin", "angle": "operations", "review_minutes": 4},
                _application={"status": "Rejected"},
            ),
            self._jd("d.json", "D", "D"),
        ]
        rows = {r["group"]: r for r in sent_log.report(paths=paths)}
        self.assertEqual(rows["all"]["sent"], 3)
        self.assertEqual(rows["all"]["replies"], 2)
        campaign = rows["angle: campaign"]
        self.assertEqual(
            (campaign["sent"], campaign["interviews"], campaign["median_minutes"]),
            (2, 1, 15),
        )
        self.assertEqual(rows["kind: admin"]["replies"], 1)


class SentCommandTest(unittest.TestCase):
    def test_flags_log_a_single_match_without_prompting(self):
        row = {
            "path": "/x.json",
            "title": "Role",
            "company": "Acme",
            "status": None,
            "sent": None,
        }
        with (
            patch("sent_log.find_jobs", return_value=[row]),
            patch("sent_log.record_send") as record,
        ):
            result = CliRunner().invoke(
                cli.cli,
                [
                    "sent",
                    "acme",
                    "--kind",
                    "marketing",
                    "--angle",
                    "campaign",
                    "--minutes",
                    "12",
                ],
            )
        self.assertEqual(result.exit_code, 0, result.output)
        record.assert_called_once_with("/x.json", "marketing", "campaign", 12)

    def test_report_prints_the_framing_table(self):
        rows = [
            {
                "group": "all",
                "sent": 0,
                "replies": 0,
                "interviews": 0,
                "median_minutes": None,
            }
        ]
        with patch("sent_log.report", return_value=rows):
            result = CliRunner().invoke(cli.cli, ["sent", "--report"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Sent resumes by framing", result.output)


if __name__ == "__main__":
    unittest.main()
