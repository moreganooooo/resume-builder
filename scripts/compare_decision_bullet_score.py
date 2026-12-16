r"""Compare bullet scoring by SCORE_MODEL and Decision 1 on the labeled line set.

    python scripts/compare_decision_bullet_score.py --profile morgan
    python scripts/compare_decision_bullet_score.py --profile morgan --report

Scores every bullet in data/<profile>/benchmark/lines.csv twice with each
scorer. The control is rewrite_bullets.score_bullet() itself with
SCORING_FALLBACKS switched off, so every control score comes from SCORE_MODEL.
Decision 1 gets the same scoring rules and bullet input as typed questions.
Results append to a JSONL file; rerun to retry missing or failed calls.
Exploration only: no production prompt or threshold changes.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

import compare_decision_eval as comparison
import decision_scoring
import profile_paths
import rewrite_bullets as rb

DIMENSIONS = ("accuracy_score", "believability_score", "clarity_score", "ats_value")
SCORERS = ("control", "decision", "production")
DEFAULT_SCORERS = ("control", "decision")
REPS = 2

QUESTIONS: dict[str, Any] = {
    "accuracy_score": {
        "type": "score",
        "instructions": (
            f"{comparison.INPUT_RULE} Apply the supplied scoring rules. How specific, "
            "grounded, and traceable are the bullet's claims?"
        ),
        "criteria": [
            "Vague or untraceable claims, or a hard failure such as an unexplained metric or tool.",
            "Mostly vague; key claims cannot be traced to concrete work.",
            "Partly specific; some claims are concrete and some cannot be traced.",
            "Specific and traceable with a minor gap or deduction.",
            "Every claim is specific and traceable to named work, scope, tools, or results.",
        ],
    },
    "believability_score": {
        "type": "score",
        "instructions": (
            f"{comparison.INPUT_RULE} Apply the supplied scoring rules and recruiter "
            "patterns. Would a skeptical hiring manager believe this bullet?"
        ),
        "criteria": [
            "Not believable: inflated scope, ownership, or seniority, buzzwords, or a hard failure.",
            "Doubtful: padded, generic, or out of proportion to the role.",
            "Plausible but padded or partly generic.",
            "Believable with a minor penalty.",
            "Proportionate, human, and confirmable by a reference without hesitation.",
        ],
    },
    "clarity_score": {
        "type": "score",
        "instructions": (
            f"{comparison.INPUT_RULE} Apply the supplied scoring rules. Is the bullet "
            "immediately clear on first read?"
        ),
        "criteria": [
            "Confusing; the action or result cannot be understood.",
            "Hard to follow or cluttered with filler or redundancy.",
            "Understandable with effort or some filler.",
            "Clear with a minor deduction.",
            "Immediately clear on first read.",
        ],
    },
    "ats_value": {
        "type": "score",
        "instructions": (
            f"{comparison.INPUT_RULE} How much high-value keyword content does the bullet "
            "carry for the target persona, without stuffing?"
        ),
        "criteria": [
            "No relevant keywords, or obvious keyword stuffing.",
            "Few relevant keywords.",
            "Some relevant terms.",
            "Good relevant keywords used naturally.",
            "High-value keywords for the target roles, used naturally.",
        ],
    },
    "manager_test": {
        "type": "choice",
        "instructions": (
            f"{comparison.INPUT_RULE} Apply the supplied manager test and hard-fail "
            "conditions. Could a hiring manager ask how exactly this was done and "
            "receive a believable answer?"
        ),
        "criteria": {
            "PASS": "Specific action, evidence, and outcome, and no hard failure applies.",
            "FAIL": "Generic claim, buzzword, missing proof, or any hard failure.",
        },
    },
}


def load_lines(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as stream:
        rows = [row for row in csv.DictReader(stream) if row["section"] == "bullet"]
    if not rows:
        raise ValueError(f"No bullet lines in {path}")
    return rows


def bullet_input(line: dict) -> str:
    """The exact user content score_bullet() sends, minus the output request."""
    return (
        f"--- BULLET ---\n{line['text']}\n\n"
        "--- ROLE / COMPANY (context only -- flag if the bullet redundantly restates this) ---\n"
        f"{line['company']}\n\n"
        f"--- TARGET PERSONA ---\n{rb.persona_context('')}"
    )


def decision_scores(payload: dict) -> dict:
    """Map expected levels 1-5 onto the 0-100 scale decide_action() reads."""
    answers = payload["answers"]
    scores: dict[str, Any] = {
        key: round((comparison._expected_level(answers[key]) - 1) * 25, 1)
        for key in DIMENSIONS
    }
    manager = answers["manager_test"]
    scores["manager_test"] = str(manager["choice"]).upper()
    scores["manager_pass_probability"] = float(
        manager.get("probabilities", {}).get("PASS", 0.0)
    )
    scores["weaknesses"] = ""
    return scores


def composite(scores: dict) -> float:
    """best_version()'s composite: four dimensions plus 10 for a manager PASS."""
    total = sum(float(scores.get(key) or 0) for key in DIMENSIONS)
    return total + (10 if str(scores.get("manager_test", "")).upper() == "PASS" else 0)


def auc(positive: list[float], negative: list[float]) -> float | None:
    """Probability a true line outscores a false one (ties count half)."""
    if not positive or not negative:
        return None
    wins = sum(
        1.0 if p > n else 0.5 if p == n else 0.0 for p in positive for n in negative
    )
    return wins / (len(positive) * len(negative))


def read_results(path: Path) -> dict[tuple, dict]:
    results: dict[tuple, dict] = {}
    if path.is_file():
        for raw in path.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                row = json.loads(raw)
                results[(row["id"], row["scorer"], row["rep"])] = row
    return results


def summarize(lines: list[dict], results: dict[tuple, dict]) -> dict:
    labels = {line["id"]: line for line in lines}
    summary: dict[str, Any] = {}
    for scorer in SCORERS:
        rows = [
            row
            for row in results.values()
            if row["scorer"] == scorer and "scores" in row and row["id"] in labels
        ]
        actions: dict[str, dict[str, int]] = {"true": {}, "false": {}}
        faults: dict[str, dict[str, int]] = {}
        composites: dict[str, list[float]] = {"true": [], "false": []}
        for row in rows:
            line = labels[row["id"]]
            action = rb.decide_action(row["scores"])
            bucket = actions[line["label"]]
            bucket[action] = bucket.get(action, 0) + 1
            composites[line["label"]].append(composite(row["scores"]))
            if line["label"] == "false":
                fault = faults.setdefault(line["fault"], {"caught": 0, "scored": 0})
                fault["scored"] += 1
                fault["caught"] += action != "KEEP"
        pairs: dict[str, dict[int, dict]] = {}
        for row in rows:
            pairs.setdefault(row["id"], {})[row["rep"]] = row["scores"]
        stable = [p for p in pairs.values() if len(p) == REPS]
        flips = sum(rb.decide_action(p[0]) != rb.decide_action(p[1]) for p in stable)
        drift = [abs(composite(p[0]) - composite(p[1])) for p in stable]
        summary[scorer] = {
            "scored": len(rows),
            "errors": sum(
                1
                for row in results.values()
                if row["scorer"] == scorer and "error" in row
            ),
            "actions": actions,
            "faults": faults,
            "auc_true_over_false": auc(composites["true"], composites["false"]),
            "repeat_pairs": len(stable),
            "repeat_action_flips": flips,
            "repeat_mean_composite_change": sum(drift) / len(drift) if drift else None,
        }
    return summary


def print_summary(summary: dict) -> None:
    for scorer, data in summary.items():
        print(f"\n== {scorer} ({data['scored']} scores, {data['errors']} errors)")
        for label in ("false", "true"):
            counts = data["actions"][label]
            total = sum(counts.values()) or 1
            parts = ", ".join(
                f"{action} {counts.get(action, 0)} ({100 * counts.get(action, 0) / total:.0f}%)"
                for action in ("KEEP", "REVIEW", "REWRITE")
            )
            print(f"  {label} lines: {parts}")
        if data["auc_true_over_false"] is not None:
            print(
                f"  true line outscores false line: {data['auc_true_over_false']:.2f}"
            )
        change = data["repeat_mean_composite_change"]
        print(
            f"  repeat: {data['repeat_action_flips']}/{data['repeat_pairs']} action flips, "
            f"mean composite change {change:.1f}"
            if change is not None
            else "  repeat: no complete pairs"
        )
        for fault, counts in sorted(data["faults"].items()):
            print(f"    {fault:<24} not kept {counts['caught']}/{counts['scored']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--profile", default=profile_paths.active_profile())
    parser.add_argument("--output", type=Path, help="Override the JSONL results path")
    parser.add_argument("--lines", type=Path, help="Override the labeled lines CSV")
    parser.add_argument(
        "--reps", type=int, default=REPS, help=f"Passes per scorer (default {REPS})"
    )
    parser.add_argument("--limit", type=int, help="Score only the first N bullets")
    parser.add_argument(
        "--scorer",
        choices=SCORERS,
        help="Run only one scorer (default: control and decision; production = decision_scoring.score)",
    )
    parser.add_argument(
        "--report", action="store_true", help="Summarize existing results only"
    )
    args = parser.parse_args(argv)

    bench_dir = Path(profile_paths.data_dir(args.profile)) / "benchmark"
    lines = load_lines(args.lines or bench_dir / "lines.csv")[: args.limit]
    output = args.output or bench_dir / "bullet-score-compare.jsonl"
    results = read_results(output)
    if args.report:
        print_summary(summarize(lines, results))
        return 0

    with contextlib.redirect_stdout(io.StringIO()):
        rules = rb.RulesBundle(rb.RULES_DIR, rb.SCORING_DIR)
        kb = rb.KnowledgeBase()
        _, _, score_system = rb.build_system_prompts(rules, kb)
    # Keep every control score on SCORE_MODEL instead of its Gemma fallback.
    rb.SCORING_FALLBACKS = {}
    policy = score_system.split("\n\n", 1)[1]  # drop the JSON-output preamble

    scorers = (args.scorer,) if args.scorer else DEFAULT_SCORERS
    with output.open("a", encoding="utf-8") as sink:
        for rep in range(args.reps):
            for index, line in enumerate(lines, 1):
                for scorer in scorers:
                    key = (line["id"], scorer, rep)
                    if "scores" in results.get(key, {}):
                        continue
                    row: dict[str, Any] = {
                        "id": line["id"],
                        "scorer": scorer,
                        "rep": rep,
                    }
                    started = time.monotonic()
                    try:
                        if scorer == "control":
                            row["model"] = rb.SCORE_MODEL
                            row["scores"] = rb.score_bullet(
                                line["text"], "", score_system, line["company"]
                            )
                        elif scorer == "production":
                            row["model"] = decision_scoring.MODEL
                            row["scores"] = decision_scoring.score(
                                line["text"],
                                line["company"],
                                rb.persona_context(""),
                                score_system,
                            )
                        else:
                            row["model"] = comparison.MODEL
                            payload = comparison._request_decisions(
                                bullet_input(line), QUESTIONS, policy
                            )
                            row["scores"] = decision_scores(payload)
                            row["answers"] = payload["answers"]
                    except Exception as exc:  # benchmark failures belong in the file
                        row["error"] = f"{type(exc).__name__}: {exc}"
                    row["seconds"] = round(time.monotonic() - started, 2)
                    results[key] = row
                    sink.write(json.dumps(row, default=str) + "\n")
                    sink.flush()
                    status = row.get("error") or rb.decide_action(row["scores"])
                    print(
                        f"[rep {rep + 1} {index}/{len(lines)}] {line['id']} {scorer}: {status}",
                        flush=True,
                    )
    summary = summarize(lines, results)
    print_summary(summary)
    return int(any(data["errors"] for data in summary.values()))


if __name__ == "__main__":
    sys.exit(main())
