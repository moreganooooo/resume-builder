"""Compare narrative models for fit evaluation, with Decision 1 held fixed.

    python scripts/compare_narrative_model.py --holdout --limit 3
    python scripts/compare_narrative_model.py --holdout \\
        --models gemini:gemini-3.5-flash-lite gemini:gemma-4-31b-it

Since SCORING_VERSION 10 the subscores and the years/degree/field_domain
blocker verdicts come from Gemini Decision 1 (scripts/decision_fit.py). The
narrative calls on EVAL_MODEL still set prestige_tier (funnel friction),
capability_gaps (stretch penalty), posting_legitimacy (legitimacy penalty),
role_track, and every blocker that forces a Skip. This measures how much a
replacement for EVAL_MODEL moves those, and the composite they feed, against
the current model, whose own second run gives the noise floor.

Every arm runs the real evaluate_fit() in compare_eval_model.py's read-only
sandbox, with fallbacks and NIM off. Decision 1 is called once per posting
and its answer is reused for every arm (it reads only the posting and the
profile), so the arms differ only in the narrative model. Posting ages are
treated as 0 days, so the old holdout postings are not all scored near zero. The report is checkpointed after every
evaluation; rerun the same command to resume. A model that reaches a
sustained quota failure is paused for the rest of the run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import Any

import compare_decision_eval as dec_eval
import compare_eval_model as bench
import decision_fit
import gemini_client
import location_enricher
import nim_fallback
import orchestrator
import profile_paths

DEFAULT_CANDIDATES = ("gemini:gemini-3.5-flash-lite", "gemini:gemma-4-31b-it")
NUMERIC = (
    "composite_score",
    "fit_score",
    "interview_odds_score",
    "practical_pursue_score",
)


def _disqualifying(evaluation: dict) -> list[str]:
    return sorted(
        str(b.get("category")) if isinstance(b, dict) else "other"
        for b in evaluation.get("hard_blockers") or []
    )


def extract(evaluation: dict) -> dict:
    """The parts of an evaluation a narrative model can move."""
    return {
        **{key: evaluation.get(key) for key in NUMERIC},
        "recommendation": evaluation.get("recommendation"),
        "skip": evaluation.get("recommendation") == "Skip",
        "disqualifying_blockers": _disqualifying(evaluation),
        "prestige_tier": evaluation.get("prestige_tier"),
        "posting_legitimacy": evaluation.get("posting_legitimacy"),
        "capability_gap_count": len(evaluation.get("capability_gaps") or []),
        "role_track": evaluation.get("role_track"),
        "role_track_confidence": evaluation.get("role_track_confidence"),
        "archetype": evaluation.get("archetype"),
        "eval_scorer": evaluation.get("_eval_scorer"),
    }


def _arms(config: dict) -> list[tuple[str, int]]:
    control = config["control_model"]
    arms = [(control, run) for run in range(1, config["control_runs"] + 1)]
    return arms + [(model, 1) for model in config["models"] if model != control]


def _arm_key(model: str, run: int) -> str:
    return f"{model}#{run}"


def compare_arm(rows: list[dict], reference: str, arm: str) -> dict:
    """One arm against the reference arm on the postings both scored."""
    pairs = [
        (row["arms"][reference]["result"], row["arms"][arm]["result"])
        for row in rows
        if row["arms"].get(reference, {}).get("status") == "ok"
        and row["arms"].get(arm, {}).get("status") == "ok"
    ]
    attempts = [row["arms"][arm] for row in rows if arm in row["arms"]]
    stats: dict[str, Any] = {
        "attempts": len(attempts),
        "ok": sum(a["status"] == "ok" for a in attempts),
        "paired": len(pairs),
        "median_seconds": (
            round(
                statistics.median(a["seconds"] for a in attempts if "seconds" in a), 1
            )
            if any("seconds" in a for a in attempts)
            else None
        ),
    }
    if not pairs:
        return stats
    for key in NUMERIC:
        deltas = [b[key] - a[key] for a, b in pairs]
        stats[key] = {
            "mean_abs_delta": round(statistics.fmean(abs(d) for d in deltas), 3),
            "mean_delta": round(statistics.fmean(deltas), 3),
            "changed_by_0.5_or_more": sum(abs(d) >= 0.5 for d in deltas),
        }
    counts = {"same_order": 0, "reversed": 0, "tied": 0}
    for (a1, b1), (a2, b2) in combinations(pairs, 2):
        ref = a1["composite_score"] - a2["composite_score"]
        new = b1["composite_score"] - b2["composite_score"]
        if not ref or not new:
            counts["tied"] += 1
        else:
            counts["same_order" if ref * new > 0 else "reversed"] += 1
    stats["composite_pairs"] = counts
    for key in (
        "recommendation",
        "skip",
        "prestige_tier",
        "posting_legitimacy",
        "role_track",
        "disqualifying_blockers",
    ):
        stats[f"{key}_agreement"] = round(
            sum(a[key] == b[key] for a, b in pairs) / len(pairs), 3
        )
    stats["skips"] = {
        "reference": sum(a["skip"] for a, _ in pairs),
        "arm": sum(b["skip"] for _, b in pairs),
        "arm_only": sum(b["skip"] and not a["skip"] for a, b in pairs),
        "reference_only": sum(a["skip"] and not b["skip"] for a, b in pairs),
    }
    stats["disqualifying_categories"] = dict(
        Counter(c for _, b in pairs for c in b["disqualifying_blockers"])
    )
    stats["mean_capability_gaps"] = {
        "reference": round(
            statistics.fmean(a["capability_gap_count"] for a, _ in pairs), 2
        ),
        "arm": round(statistics.fmean(b["capability_gap_count"] for _, b in pairs), 2),
    }
    stats["prestige_tiers"] = dict(Counter(b["prestige_tier"] for _, b in pairs))
    stats["posting_legitimacy"] = dict(
        Counter(b["posting_legitimacy"] for _, b in pairs)
    )
    return stats


def summarize(report: dict) -> dict:
    rows = list(report["results"].values())
    arms = [_arm_key(m, r) for m, r in _arms(report["config"])]
    reference = arms[0]
    return {
        "reference": reference,
        "arms": {arm: compare_arm(rows, reference, arm) for arm in arms[1:]},
    }


def _cached_decision_score(row: dict):
    """decision_fit.score, answered at most once per posting."""
    real = decision_fit.score

    def score(fit_context, questions, policy):
        key = hashlib.sha256(
            (fit_context + decision_fit.rubric_sha256(questions, policy)).encode()
        ).hexdigest()
        cached = row.get("decision")
        if cached is not None:
            if cached["key"] != key:
                raise RuntimeError(
                    "Decision 1 input differs between arms for one posting"
                )
            return cached["result"]
        result = real(fit_context, questions, policy)
        row["decision"] = {"key": key, "result": result}
        return result

    return score


def _evaluate(engine, path: str, model: str, row: dict) -> dict:
    with (
        bench._patch_attribute(decision_fit, "score", _cached_decision_score(row)),
        # The holdout postings are months old, and the age penalty pushes
        # nearly every composite to the floor, where no model difference can
        # show. Every posting is scored as new instead.
        bench._patch_attribute(
            bench.jd_manager, "compute_posting_age_days", lambda p: 0
        ),
        bench._patch_attribute(nim_fallback, "nim_available", lambda: False),
        bench._patch_attribute(
            location_enricher, "save_locations_cache", lambda *a, **k: None
        ),
        bench._patch_attribute(
            orchestrator, "compute_skill_coverage_matrix", lambda *a: []
        ),
    ):
        attempt = bench._run_once(
            engine, path, model, ["capability", "recruiter"], keep_decision_fit=True
        )
    outcome: dict[str, Any] = {
        "status": attempt["status"],
        "seconds": attempt["elapsed_seconds"],
    }
    if attempt["status"] == "ok":
        outcome["result"] = extract(attempt["evaluation"])
        if outcome["result"]["eval_scorer"] != decision_fit.MODEL:
            outcome["status"] = "no_decision"
    else:
        outcome["error"] = f"{attempt.get('error_type')}: {attempt.get('error')}"
    return outcome


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("paths", nargs="*", help="JD files, unless --holdout")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--holdout", action="store_true")
    parser.add_argument("--labels", type=Path)
    parser.add_argument("--models", nargs="+", default=list(DEFAULT_CANDIDATES))
    parser.add_argument("--control-model", default=f"gemini:{orchestrator.EVAL_MODEL}")
    parser.add_argument("--control-runs", type=int, default=2)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.holdout == bool(args.paths):
        parser.error("Choose --holdout or JD paths")
    if args.labels and not args.holdout:
        parser.error("--labels needs --holdout")
    for model in [args.control_model, *args.models]:
        bench._split_candidate(model)
    args.profile = args.profile or profile_paths.active_profile()
    profile_paths.set_active_profile(args.profile)

    postings = dec_eval._postings(args)
    if args.limit:
        postings = postings[: args.limit]
    config = {
        "profile": args.profile,
        "control_model": args.control_model,
        "control_runs": args.control_runs,
        "models": [m for m in args.models if m != args.control_model],
        "decision_model": decision_fit.MODEL,
        "rubric_sha256": decision_fit.MEASURED_RUBRIC_SHA256,
        "posting_age_days": 0,
        "holdout": args.holdout,
        **({"labels": args.labels.name} if args.labels else {}),
        "jobs": [
            {"id": meta["id"], "sha256": hashlib.sha256(raw).hexdigest()}
            for meta, raw in postings
        ],
    }
    report: dict[str, Any] = {
        "config": config,
        "as_of": datetime.now(timezone.utc).isoformat(),
        "results": {},
    }
    if args.output.is_file():
        previous = json.loads(args.output.read_text(encoding="utf-8"))
        if previous.get("config") != config:
            parser.error("Existing report was made with different options or postings")
        report = previous
    engine = orchestrator.ResumeEngine()
    paused: dict[str, str] = {}
    arms = _arms(config)
    for index, (meta, raw) in enumerate(postings, 1):
        row = report["results"].setdefault(
            meta["id"], {"name": meta["name"], "arms": {}}
        )
        todo = [
            (model, run)
            for model, run in arms
            if model not in paused
            and row["arms"].get(_arm_key(model, run), {}).get("status") != "ok"
        ]
        if not todo:
            continue
        print(f"[{index}/{len(postings)}] {meta['name']}", flush=True)
        with tempfile.TemporaryDirectory(prefix="narrative-eval-") as scratch:
            path = Path(scratch) / Path(meta["id"]).name
            path.write_bytes(raw)
            for model, run in todo:
                outcome = _evaluate(engine, str(path), model, row)
                row["arms"][_arm_key(model, run)] = outcome
                if outcome["status"] != "ok":
                    print(
                        f"  {model} run {run}: {outcome['status']} {outcome.get('error', '')}",
                        flush=True,
                    )
                if gemini_client.SustainedFailureError.__name__ in outcome.get(
                    "error", ""
                ):
                    paused[model] = outcome["error"]
                    print(f"  pausing {model} for this run", flush=True)
                report["summary"] = summarize(report)
                bench._atomic_json(str(args.output), report)

    report["summary"] = summarize(report)
    bench._atomic_json(str(args.output), report)
    print(json.dumps(report["summary"], indent=1))
    if paused:
        print(f"Paused: {', '.join(paused)}. Rerun later to finish.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
