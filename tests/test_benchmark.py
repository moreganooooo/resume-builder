import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import benchmark  # noqa: E402


class BenchmarkHelpersTest(unittest.TestCase):
    def test_bank_match_is_share_of_bullet_words(self):
        bank = [benchmark._content_words("Audited 2,900 school accounts in Salesforce")]
        self.assertEqual(
            benchmark._bank_match("Audited school accounts in Salesforce", bank), 1.0
        )
        self.assertEqual(benchmark._bank_match("Wrote a podcast", bank), 0.0)

    def test_numbers_normalize_commas_and_trailing_period(self):
        self.assertEqual(benchmark._norm_number("2,900"), "2900")
        self.assertEqual(benchmark._norm_number("12."), "12")

    def test_summarize_means_over_successful_runs_only(self):
        rows = [
            {"jd": "a", "ok": True, "pages": 2, "fatal_violations": 1},
            {"jd": "a", "ok": True, "pages": 2, "fatal_violations": 3},
            {"jd": "a", "ok": False},
        ]
        (summary,) = benchmark.summarize(rows)
        self.assertEqual(summary["ok"], "2/3")
        self.assertEqual(summary["fatal_violations"], "2.00 (1-3)")


class BenchmarkRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.makedirs(os.path.join(self.tmp.name, "jds"))
        self.frozen = os.path.join(self.tmp.name, "jds", "acme.json")
        with open(self.frozen, "w", encoding="utf-8") as f:
            json.dump({"source_job_id": "real-123", "job_title": "Writer"}, f)
        patcher = patch.object(
            benchmark.profile_paths, "benchmark_dir", return_value=self.tmp.name
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, build):
        engine = MagicMock()
        engine.build_tailored_resume.side_effect = build
        with (
            patch.object(benchmark, "_engine_for", return_value=engine),
            patch.object(benchmark.jd_manager, "delete_checkpoint") as delete,
        ):
            result = benchmark.run_one("t", {"id": "acme", "jd": "jds/acme.json"}, 1)
        return result, engine, delete

    def test_run_builds_a_copy_with_its_own_job_id(self):
        result, engine, delete = self._run(lambda **kw: {"ok": 1})
        self.assertTrue(result["ok"])
        jd_path = engine.build_tailored_resume.call_args.kwargs["jd_path"]
        self.assertNotEqual(jd_path, self.frozen)
        with open(jd_path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["source_job_id"], "bench-t-acme-run1")
        with open(self.frozen, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["source_job_id"], "real-123")
        # Never the real JD's checkpoint.
        for call in delete.call_args_list:
            self.assertNotEqual(call.args[0], "real-123")

    def test_a_crashing_build_is_recorded_not_raised(self):
        def boom(**kw):
            raise RuntimeError("Gemini 503")

        result, _, _ = self._run(boom)
        self.assertFalse(result["ok"])
        self.assertIn("Gemini 503", result["error"])
        self.assertTrue(
            os.path.exists(
                os.path.join(self.tmp.name, "runs", "t", "acme", "run1", "result.json")
            )
        )


class GoldResumeDataTest(unittest.TestCase):
    PAGE = (
        '<style>/* <span class="skill-item">…</span> */</style>'
        '<div class="header-tagline">WRITER <span class="tagline-sep">|</span> CONTENT</div>'
        '<div class="summary-text"><strong>Writer who edits.</strong> More.</div>'
        '<div class="job"><div class="job-title">Lead</div>'
        '<div class="job-meta">Treering Yearbooks (~120 employees; $17M+ revenue) '
        '<span class="sep">|</span> Remote <span class="sep">|</span> 08/2016 – 08/2024</div>'
        "<ul><li>Wrote 129 sequences</li><li>Ran A&amp;B tests</li></ul></div>"
        '<span class="skill-item"><strong>Writing:</strong> Copy, Editing</span>'
    )

    def test_reads_the_fields_the_checks_use(self):
        data = benchmark.gold_resume_data(self.PAGE)
        self.assertEqual(data["TAGLINE"], "WRITER | CONTENT")
        self.assertIn("<strong>Writer who edits.</strong>", data["SUMMARY_TEXT"])
        (job,) = data["EXPERIENCE"]
        self.assertEqual(job["company"], "Treering Yearbooks")
        self.assertEqual(job["period"], "08/2016 – 08/2024")
        self.assertEqual(job["achievements"], ["Wrote 129 sequences", "Ran A&B tests"])
        # The stylesheet comment's example skill-item is not a skill.
        self.assertEqual(data["SKILLS"], ["**Writing:** Copy, Editing"])


class LineAttributionTest(unittest.TestCase):
    def test_a_quoted_line_opening_flags_that_line(self):
        msg = "Bullet is 113 chars and wraps: 'Built auto-color-coded Google Sheets that refreshed'"
        self.assertTrue(
            benchmark._flags_line(
                msg, "Built auto-color-coded Google Sheets that refreshed"
            )
        )

    def test_a_quoted_item_flags_lines_holding_it(self):
        msg = "Strict Semantic Guardrail: Hallucinated skill or tool detected: 'Multi-Line Phones'"
        self.assertTrue(
            benchmark._flags_line(msg, "**Front Desk:** Reception, Multi-Line Phones")
        )
        self.assertFalse(benchmark._flags_line(msg, "**Software:** Excel, QuickBooks"))

    def test_check_names_group_messages(self):
        self.assertEqual(
            benchmark._check_name("Claims ledger: Why claims 'resonates deeply'"),
            "never-claim list",
        )
        self.assertEqual(
            benchmark._check_name("Bullet count: 'Mercor' has 2 bullets"),
            "Bullet count",
        )


class RenderedWidowsTest(unittest.TestCase):
    RESUME = {
        "EXPERIENCE": [
            {
                "achievements": [
                    "Solved the challenge by hand as its answer key and wrote the rubric reviewers used",
                    "Ran pod trainings and a full-day team training to roll out new sequences and processes",
                    "Fits on one line",
                ]
            }
        ]
    }

    def test_counts_wrapped_bullets_whose_last_line_is_short(self):
        printed = [
            "Solved the challenge by hand as its answer key and wrote the rubric",
            "reviewers used",
            "Ran pod trainings and a full-day team training to roll out new",
            "sequences and processes plus more",
            "Fits on one line",
        ]
        with patch.object(benchmark, "_pdf_lines", return_value=printed):
            widows = benchmark.rendered_widows("x.pdf", self.RESUME)
        self.assertEqual([last for _, last in widows], ["reviewers used"])


if __name__ == "__main__":
    unittest.main()
