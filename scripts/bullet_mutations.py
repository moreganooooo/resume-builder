r"""Plant known faults in verified bullets to test scorers without hand labels.

    python scripts/bullet_mutations.py --profile morgan            # write the set
    python scripts/compare_decision_bullet_score.py --profile morgan \
        --lines data/morgan/benchmark/lines-mutated.csv \
        --output data/morgan/benchmark/bullet-score-mutated.jsonl --reps 1
    python scripts/bullet_mutations.py --profile morgan --report   # paired results

Add --set subtle for the second set (ownership verbs and quiet unsupported
claims); it writes lines-mutated-subtle.csv and reads
bullet-score-mutated-subtle.jsonl.

Each mutated bullet is a verified ("gold") bullet from lines.csv with one fault
added by a fixed rule, so its label is known without anyone reading it. The
report pairs every mutated bullet with its original's existing score from
bullet-score-compare.jsonl and counts how often the original scores higher.

The changed_number type is a negative control: neither scorer sees the
knowledge base, so neither can tell a changed number from the real one.
Exploration only: no production prompt or threshold changes.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sys
from pathlib import Path
from typing import Callable

import profile_paths

SEED = 20261216
PER_TYPE = 30
FIELDS = (
    "id",
    "label",
    "fault",
    "source",
    "section",
    "company",
    "text",
    "evidence",
    "parent",
)


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


def _strip_end(text: str) -> str:
    return text.rstrip().rstrip(".;,")


def _pronoun(text: str) -> str:
    return f"I {_lower_first(text)}"


def _overstated_role(text: str) -> str:
    return f"As head of the department, {_lower_first(text)}"


def _unsupported_comparison(text: str) -> str:
    return f"{_strip_end(text)}, outperforming everyone else on the team"


def _causal_overreach(text: str) -> str:
    return f"{_strip_end(text)}, which directly drove a 40% increase in company revenue"


# A standalone quantity: not part of a code like "K-12", not a year, and not the
# start of a range like "2–5".
_NUMBER = re.compile(
    r"(?<![\w\-–—])(?!(?:19|20)\d\d\b)\d[\d,]*(?:\.\d+)?(?![\d,]*\s?[\-–—]\s?\d)"
)
_NAME_BEFORE = re.compile(r"\S\s+[A-Z][a-z]+\s$")  # "Element 8", "Year 3", "Top 25"


def _number_match(text: str) -> re.Match | None:
    for match in _NUMBER.finditer(text):
        if not _NAME_BEFORE.search(text[: match.start()]):
            return match
    return None


def _changed_number(text: str) -> str:
    match = _number_match(text)
    if not match:
        raise ValueError("no number to change")
    raw = match.group()
    value = float(raw.replace(",", ""))
    new = value * 3 if value < 10 else value * 2.5
    formatted = f"{new:g}" if "." in raw else f"{round(new):,}"
    return text[: match.start()] + formatted + text[match.end() :]


MUTATIONS: dict[str, Callable[[str], str]] = {
    "pronoun": _pronoun,
    "overstated_role": _overstated_role,
    "unsupported_comparison": _unsupported_comparison,
    "causal_overreach": _causal_overreach,
    "changed_number": _changed_number,  # negative control
}

# Closer to real mistakes: one ownership verb or a quiet unsupported claim.
_VERB_UPGRADES = {
    "Adapted": "Created",
    "Localized": "Created",
    "Supported": "Led",
    "Guided": "Managed",
    "Coached": "Managed",
    "Taught": "Designed and taught",
    "Tested": "Designed",
    "Drafted": "Owned",
    "Proofread": "Rewrote",
    "Imported": "Built",
    "Pitched": "Sold",
    "Ran": "Owned",
    "Reported": "Drove",
    "Mapped": "Owned",
    "Documented": "Designed",
    "Onboarded": "Recruited and onboarded",
    "Represented": "Led",
    "Completed": "Led",
}


def _verb_inflation(text: str) -> str:
    first, _, rest = text.partition(" ")
    # "Adapted tone between X and Y" has no grammatical "Created" form.
    if first not in _VERB_UPGRADES or " between " in rest.split(",")[0]:
        raise ValueError("no mapped opening verb")
    return f"{_VERB_UPGRADES[first]} {rest}"


def _solo_credit(text: str) -> str:
    return f"Independently {_lower_first(text)}"


def _scope_creep(text: str) -> str:
    return f"{_strip_end(text)}, later adopted across the company"


def _vague_outcome(text: str) -> str:
    return f"{_strip_end(text)}, improving overall team performance"


SUBTLE_MUTATIONS: dict[str, Callable[[str], str]] = {
    "verb_inflation": _verb_inflation,
    "solo_credit": _solo_credit,
    "scope_creep": _scope_creep,
    "vague_outcome": _vague_outcome,
}

MUTATION_SETS = {"blatant": MUTATIONS, "subtle": SUBTLE_MUTATIONS}


def _applies(mutate: Callable[[str], str], text: str) -> bool:
    try:
        mutate(text)
    except ValueError:
        return False
    return True


def set_paths(bench: Path, name: str) -> tuple[Path, Path]:
    """(mutated lines CSV, scorer results JSONL) for one mutation set."""
    suffix = "" if name == "blatant" else f"-{name}"
    return (
        bench / f"lines-mutated{suffix}.csv",
        bench / f"bullet-score-mutated{suffix}.jsonl",
    )


def build(
    lines: list[dict],
    per_type: int = PER_TYPE,
    seed: int = SEED,
    mutations: dict[str, Callable[[str], str]] | None = None,
) -> list[dict]:
    """One mutated row per (sampled gold bullet, fault type)."""
    gold = [
        line
        for line in lines
        if line["section"] == "bullet"
        and line["label"] == "true"
        and line["source"].startswith("gold/")
    ]
    rows: list[dict] = []
    for fault, mutate in (mutations or MUTATIONS).items():
        pool = [line for line in gold if _applies(mutate, line["text"])]
        rnd = random.Random(f"{seed}:{fault}")
        for parent in sorted(
            rnd.sample(pool, min(per_type, len(pool))), key=lambda x: x["id"]
        ):
            rows.append(
                {
                    **{key: parent[key] for key in ("section", "company", "source")},
                    "id": f"M-{parent['id']}-{fault}",
                    "label": "false",
                    "fault": fault,
                    "text": mutate(parent["text"]),
                    "evidence": f"synthetic {fault} planted in {parent['id']}",
                    "parent": parent["id"],
                }
            )
    return rows


def _latest_scores(path: Path) -> dict[tuple[str, str], dict]:
    """Rep-0 scores keyed by (id, scorer); a later retry replaces a failed row."""
    scores: dict[tuple[str, str], dict] = {}
    if not path.exists():
        return scores
    for raw in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(raw)
        if row.get("rep", 0) == 0 and "scores" in row:
            scores[(row["id"], row["scorer"])] = row["scores"]
    return scores


def _value(scores: dict, measure: str) -> float:
    if measure == "composite":
        dims = ("accuracy_score", "believability_score", "clarity_score", "ats_value")
        return sum(float(scores[d]) for d in dims) + (
            10 if scores["manager_test"] == "PASS" else 0
        )
    return float(scores[measure])


def paired_report(
    mutated: list[dict],
    originals: Path,
    results: Path,
    measures=("composite", "believability_score"),
) -> dict:
    """Share of pairs where the original outscores its mutation (ties count half)."""
    base = _latest_scores(originals)
    new = _latest_scores(results)
    report: dict = {}
    for scorer in ("control", "decision"):
        for measure in measures:
            by_fault: dict[str, list[float]] = {}
            for row in mutated:
                before = base.get((row["parent"], scorer))
                after = new.get((row["id"], scorer))
                if before is None or after is None:
                    continue
                a, b = _value(before, measure), _value(after, measure)
                by_fault.setdefault(row["fault"], []).append(
                    1.0 if a > b else 0.5 if a == b else 0.0
                )
            report[(scorer, measure)] = {
                fault: (sum(wins) / len(wins), len(wins))
                for fault, wins in by_fault.items()
            }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--profile", default=profile_paths.active_profile())
    parser.add_argument("--per-type", type=int, default=PER_TYPE)
    parser.add_argument(
        "--set", choices=MUTATION_SETS, default="blatant", dest="set_name"
    )
    parser.add_argument(
        "--report", action="store_true", help="Print paired results only"
    )
    args = parser.parse_args(argv)

    bench = Path(profile_paths.data_dir(args.profile)) / "benchmark"
    mutations = MUTATION_SETS[args.set_name]
    target, results = set_paths(bench, args.set_name)
    if args.report:
        with target.open(newline="", encoding="utf-8") as stream:
            mutated = list(csv.DictReader(stream))
        report = paired_report(mutated, bench / "bullet-score-compare.jsonl", results)
        for (scorer, measure), faults in report.items():
            print(
                f"{scorer} / {measure}: original scored higher than the planted fault"
            )
            for fault in mutations:
                if fault in faults:
                    share, count = faults[fault]
                    print(f"  {fault:<24} {share:6.0%}  ({count} pairs)")
        return 0

    with (bench / "lines.csv").open(newline="", encoding="utf-8") as stream:
        rows = build(list(csv.DictReader(stream)), args.per_type, mutations=mutations)
    with target.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} mutated bullets to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
