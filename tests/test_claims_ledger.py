import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import claims_ledger  # noqa: E402

PROFILE = {
    "claims_ledger": {
        "banned_topics": [
            {
                "name": "renewals",
                "pattern": r"\brenewals?\b",
                "instead": "retention campaigns",
            },
            {"name": "Iterable", "pattern": r"\biterable\b"},
            {"name": "broken", "pattern": "("},
            {"pattern": "missing name"},
        ],
        "banned_phrases": [
            {"text": "resonates deeply", "pattern": r"\bresonates? deeply\b"}
        ],
        "notes": ["No manager framing."],
        "anchors": {"clerical": "2,900+ accounts"},
    }
}


class ClaimsLedgerTest(unittest.TestCase):
    def setUp(self):
        self.ledger = claims_ledger.load(PROFILE)

    def test_load_skips_malformed_entries(self):
        self.assertEqual(
            [t[0] for t in self.ledger["topics"]], ["renewals", "Iterable"]
        )
        self.assertEqual(self.ledger["anchors"], {"clerical": "2,900+ accounts"})

    def test_empty_profile_is_empty_ledger(self):
        ledger = claims_ledger.load({})
        self.assertEqual(claims_ledger.prompt_block(ledger), "")
        self.assertEqual(
            claims_ledger.check_resume({"SUMMARY_TEXT": "renewals"}, ledger), []
        )

    def test_prompt_block_lists_topics_substitutes_phrases_notes(self):
        block = claims_ledger.prompt_block(self.ledger)
        self.assertIn("- renewals -> instead: retention campaigns", block)
        self.assertIn('"resonates deeply"', block)
        self.assertIn("No manager framing.", block)

    def test_retention_is_not_a_hit(self):
        self.assertEqual(
            claims_ledger.find_in_text("Ran retention campaigns", self.ledger), []
        )

    def test_check_resume_covers_every_section(self):
        data = {
            "SUMMARY_TEXT": "Drove renewals.",
            "WHY_TEXT": "Your mission resonates deeply with me.",
            "EXPERIENCE": [
                {"company": "Treering", "achievements": ["Built Iterable flows"]}
            ],
            "SKILLS": [{"Tools": "Salesforce, Iterable"}],
        }
        violations = claims_ledger.check_resume(data, self.ledger)
        self.assertEqual(len(violations), 4)
        self.assertTrue(all(v.startswith("Claims ledger:") for v in violations))
        self.assertIn("Use retention campaigns instead", violations[0])
        self.assertIn("Treering bullet", violations[2])

    def test_filter_texts_splits_clean_and_dropped(self):
        clean, dropped = claims_ledger.filter_texts(
            ["Add renewal metrics", "Lead with 2,900+ accounts"], self.ledger
        )
        self.assertEqual(clean, ["Lead with 2,900+ accounts"])
        self.assertEqual(dropped, ["Add renewal metrics"])

    def test_ledger_violation_is_soft(self):
        import orchestrator

        fatal, soft = orchestrator.partition_violations(
            ["Claims ledger: Summary claims 'renewals'"]
        )
        self.assertEqual(fatal, [])
        self.assertEqual(len(soft), 1)

    def test_anchor_for_picks_track(self):
        self.assertEqual(claims_ledger.anchor_for(self.ledger, True), "2,900+ accounts")
        self.assertEqual(claims_ledger.anchor_for(self.ledger, False), "")
        self.assertEqual(claims_ledger.anchor_block(""), "")

    def test_anchor_is_offered_not_required(self):
        block = claims_ledger.anchor_block("Owned 2,900+ accounts")
        self.assertIn("OPTIONAL", block)
        self.assertIn("Owned 2,900+ accounts", block)

    def test_banned_skill_is_dropped_and_the_rest_kept(self):
        data = {
            "SKILLS": [
                "**Accounts:** Territory Management, Renewals, Outreach",
                "**Retention:** Renewals",
                "**Tools:** Salesforce",
            ]
        }
        cleaned, removed = claims_ledger.drop_banned_skills(data, self.ledger)
        self.assertEqual(
            cleaned["SKILLS"],
            ["**Accounts:** Territory Management, Outreach", "**Tools:** Salesforce"],
        )
        self.assertEqual(removed, ["Renewals", "Renewals"])
        self.assertEqual(len(data["SKILLS"]), 3)  # input untouched

    def test_clean_skills_are_returned_unchanged(self):
        data = {"SKILLS": ["**Tools:** Salesforce; Outreach.io"]}
        self.assertEqual(
            claims_ledger.drop_banned_skills(data, self.ledger), (data, [])
        )

    def test_never_claim_hit_blocks_the_finished_file_but_not_a_fix_attempt(self):
        import orchestrator

        hit = "Claims ledger: Skills claims 'Upselling', ..."
        widow = "Bullet is 110 chars and leaves only a short widow"
        self.assertEqual(orchestrator.partition_violations([hit])[0], [])
        self.assertEqual(
            orchestrator.blocking_violations([hit, widow, "Metric '17%' twice"]),
            ["Metric '17%' twice", hit],
        )

    def test_unsupported_asks_names_jd_gaps(self):
        asks = claims_ledger.unsupported_asks(
            "Own renewals and expansion.", self.ledger
        )
        self.assertEqual(asks, [("renewals", "retention campaigns")])
        block = claims_ledger.asks_block(asks)
        self.assertIn("- renewals: use retention campaigns instead", block)
        self.assertEqual(claims_ledger.asks_block([]), "")


if __name__ == "__main__":
    unittest.main()
