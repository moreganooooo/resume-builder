import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import kb_sanitize  # noqa: E402
import validate_resume  # noqa: E402


class SanitizeBulletBankTest(unittest.TestCase):
    def test_drops_verification_tags_and_hints(self):
        text = (
            "- [email] **Hit 85% open rate** on Spring 1st Touch (89 contacts). *(verified)*\n"
            "- [ops] **Founded the Content Committee** to unify voice. *(PREFERRED — signals systems)*\n"
        )
        out = kb_sanitize.sanitize("bullet-bank.md", text)
        self.assertNotIn("verified", out)
        self.assertNotIn("PREFERRED", out)
        self.assertIn("(89 contacts).", out)

    def test_drops_career_commentary_but_keeps_fact_clauses(self):
        text = (
            "- [ops] **Recruited directly by Treering's Head of Sales** for a full-time role "
            "based on top-class performance — one of the strongest validation signals in my career arc.\n"
            "- [mgmt] **Served as de facto SDR manager** — VP Sales formally acknowledged my "
            "responsibility to manage the team.\n"
        )
        out = kb_sanitize.sanitize("bullet-bank.md", text)
        self.assertIn("based on top-class performance.\n", out)
        self.assertNotIn("career arc", out)
        self.assertIn("VP Sales formally acknowledged", out)

    def test_other_files_pass_through_unchanged(self):
        text = "Claim *(verified)* — one of the strongest validation signals in my career arc."
        self.assertEqual(kb_sanitize.sanitize("cv.md", text), text)


class SanitizeBackgroundGuideTest(unittest.TestCase):
    GUIDE = (
        "## PROFESSIONAL IDENTITY\n\nCreative marketer.\n\n---\n\n"
        "## WHY I LEFT TREERING — INTERVIEW COACHING\n\n*For coaching only.*\nPrivate detail.\n\n"
        "## EMPLOYMENT GAP\n\n*For interview prep only. Never reference personal circumstances.*\n"
        "Private gap detail.\n\n"
        "## TECHNICAL SKILLS\n\nSalesforce\n"
    )

    def test_drops_interview_prep_sections_only(self):
        out = kb_sanitize.sanitize("user-background-guide.md", self.GUIDE)
        self.assertNotIn("Private detail", out)
        self.assertNotIn("Private gap detail", out)
        self.assertIn("Creative marketer.", out)
        self.assertIn("## TECHNICAL SKILLS\n\nSalesforce", out)


class InternalNoteCheckTest(unittest.TestCase):
    def test_flags_leaked_commentary_in_a_bullet(self):
        resume = {
            "EXPERIENCE": [
                {
                    "company": "Inside Sales Team",
                    "achievements": [
                        "Recruited by Treering's Head of Sales, one of the strongest "
                        "validation signals in the career arc of the author"
                    ],
                }
            ]
        }
        (violation,) = validate_resume._check_internal_notes(resume)
        self.assertTrue(violation.startswith("Internal note leaked into BULLET[0]"))

    def test_clean_resume_passes(self):
        resume = {
            "SUMMARY_TEXT": "<strong>Lifecycle marketer.</strong> I verified every number.",
            "EXPERIENCE": [{"achievements": ["Founded the Content Committee"]}],
            "SKILLS": ["**CRM:** Salesforce"],
        }
        self.assertEqual(validate_resume._check_internal_notes(resume), [])


if __name__ == "__main__":
    unittest.main()
