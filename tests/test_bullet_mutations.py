import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import bullet_mutations as bm


def _line(id_, text, label="true", source="gold/acme", section="bullet"):
    return {
        "id": id_,
        "label": label,
        "fault": "",
        "source": source,
        "section": section,
        "company": "Acme",
        "text": text,
        "evidence": "",
    }


class MutationRuleTests(unittest.TestCase):
    def test_text_rules(self):
        text = "Built a 14-step QA checklist."
        self.assertEqual(
            bm.MUTATIONS["pronoun"](text), "I built a 14-step QA checklist."
        )
        self.assertTrue(
            bm.MUTATIONS["overstated_role"](text).startswith(
                "As head of the department, built"
            )
        )
        self.assertEqual(
            bm.MUTATIONS["unsupported_comparison"](text),
            "Built a 14-step QA checklist, outperforming everyone else on the team",
        )
        self.assertIn("40% increase", bm.MUTATIONS["causal_overreach"](text))

    def test_changed_number_changes_only_the_first_number(self):
        self.assertEqual(
            bm.MUTATIONS["changed_number"]("Ran 4 of 12 demos"), "Ran 12 of 12 demos"
        )
        self.assertEqual(
            bm.MUTATIONS["changed_number"]("Covered 1,578 schools"),
            "Covered 3,945 schools",
        )
        self.assertEqual(
            bm.MUTATIONS["changed_number"]("Sold K-12 schools 14 kits in 2021"),
            "Sold K-12 schools 35 kits in 2021",
        )
        self.assertEqual(
            bm.MUTATIONS["changed_number"](
                "At Element 8, ran a 2–5 person team for 6 years"
            ),
            "At Element 8, ran a 2–5 person team for 18 years",
        )
        for text in (
            "No digits here",
            "K-12 rollout in 2021",
            "Grew from Year 1 to Year 3",
        ):
            with self.assertRaises(ValueError):
                bm.MUTATIONS["changed_number"](text)


class SubtleRuleTests(unittest.TestCase):
    def test_verb_inflation_maps_only_listed_opening_verbs(self):
        self.assertEqual(
            bm.SUBTLE_MUTATIONS["verb_inflation"](
                "Adapted central emails for US schools"
            ),
            "Created central emails for US schools",
        )
        with self.assertRaises(ValueError):
            bm.SUBTLE_MUTATIONS["verb_inflation"]("Wrote copy")

    def test_build_skips_bullets_a_rule_cannot_change(self):
        lines = [_line("L1", "Coached SDRs"), _line("L2", "Wrote copy")]
        rows = bm.build(lines, per_type=5, mutations=bm.SUBTLE_MUTATIONS)
        inflated = [row for row in rows if row["fault"] == "verb_inflation"]
        self.assertEqual([row["text"] for row in inflated], ["Managed SDRs"])
        self.assertEqual(len(rows), 1 + 3 * 2)

    def test_set_paths(self):
        bench = Path("/b")
        self.assertEqual(
            bm.set_paths(bench, "blatant"),
            (bench / "lines-mutated.csv", bench / "bullet-score-mutated.jsonl"),
        )
        self.assertEqual(
            bm.set_paths(bench, "subtle")[1],
            bench / "bullet-score-mutated-subtle.jsonl",
        )


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.lines = [_line(f"L{i:03}", f"Ran {i + 2} demos") for i in range(6)] + [
            _line("L900", "Wrote copy without numbers"),
            _line("L901", "Invented", label="false"),
            _line("L902", "Legacy", source="legacy-run1/acme"),
            _line("L903", "A summary", section="summary"),
        ]

    def test_only_gold_true_bullets_are_parents_and_build_is_repeatable(self):
        rows = bm.build(self.lines, per_type=3)
        self.assertEqual(len(rows), 3 * len(bm.MUTATIONS))
        self.assertFalse({row["parent"] for row in rows} & {"L901", "L902", "L903"})
        self.assertTrue(all(row["label"] == "false" for row in rows))
        self.assertTrue(
            all(row["id"] == f"M-{row['parent']}-{row['fault']}" for row in rows)
        )
        self.assertEqual(rows, bm.build(self.lines, per_type=3))

    def test_changed_number_skips_bullets_without_numbers(self):
        rows = bm.build(self.lines, per_type=7)
        numbered = [row for row in rows if row["fault"] == "changed_number"]
        self.assertEqual(len(numbered), 6)
        self.assertNotIn("L900", {row["parent"] for row in numbered})


class PairedReportTests(unittest.TestCase):
    def test_original_wins_ties_and_losses_with_latest_retry(self):
        def scores(value, manager="PASS"):
            return {
                "accuracy_score": value,
                "believability_score": value,
                "clarity_score": value,
                "ats_value": value,
                "manager_test": manager,
            }

        with tempfile.TemporaryDirectory() as tmp:
            originals, results = Path(tmp, "orig.jsonl"), Path(tmp, "mut.jsonl")
            originals.write_text(
                "\n".join(
                    json.dumps(r)
                    for r in [
                        {
                            "id": "L1",
                            "scorer": "control",
                            "rep": 0,
                            "scores": scores(90),
                        },
                        {
                            "id": "L2",
                            "scorer": "control",
                            "rep": 0,
                            "scores": scores(80),
                        },
                        {
                            "id": "L1",
                            "scorer": "control",
                            "rep": 1,
                            "scores": scores(10),
                        },
                    ]
                )
            )
            results.write_text(
                "\n".join(
                    json.dumps(r)
                    for r in [
                        {
                            "id": "M-L1-pronoun",
                            "scorer": "control",
                            "rep": 0,
                            "error": "boom",
                        },
                        {
                            "id": "M-L1-pronoun",
                            "scorer": "control",
                            "rep": 0,
                            "scores": scores(70),
                        },
                        {
                            "id": "M-L2-pronoun",
                            "scorer": "control",
                            "rep": 0,
                            "scores": scores(80),
                        },
                    ]
                )
            )
            mutated = [
                {"id": "M-L1-pronoun", "parent": "L1", "fault": "pronoun"},
                {"id": "M-L2-pronoun", "parent": "L2", "fault": "pronoun"},
            ]
            report = bm.paired_report(mutated, originals, results)
        self.assertEqual(report[("control", "composite")]["pronoun"], (0.75, 2))
        self.assertEqual(report[("decision", "composite")], {})


if __name__ == "__main__":
    unittest.main()
