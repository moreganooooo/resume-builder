import json
import os
import sys
import time

import pandas as pd
from dotenv import load_dotenv

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, SCRIPT_DIR)
import profile_paths

load_dotenv(profile_paths.env_path())

import bullet_bank_state
import cli_art

# Import shared objects from orchestrator
import decision_scoring
import theme
from atomic_write import atomic_write
from orchestrator import ResumeEngine

SLEEP = (
    0
    if (
        os.environ.get("CI") == "true"
        or os.environ.get("RESUME_BUILDER_TESTING") == "1"
    )
    else 8
)  # seconds between calls — generous since this is a one-time offline task

# Column name candidates for the bullet text field (handles variations across files)
BULLET_COL_CANDIDATES = ["bullet", "achievement", "Bullet Point"]


def detect_bullet_col(columns):
    """Return the first matching bullet column name, or None if not found."""
    for c in BULLET_COL_CANDIDATES:
        if c in columns:
            return c
    return None


def _score_context() -> tuple[str, str]:
    """(scoring rules, persona) for Decision 1.

    The same rules and persona as the rewrite loop's score_bullet(), so a
    bank score and a rewrite score share one scale and one keep/rewrite
    cutoff (decision_scoring.py). The older critique_bullet.md prompt fed
    3.1 Flash-Lite, which no longer scores bullets.
    """
    import contextlib
    import io

    import rewrite_bullets

    with contextlib.redirect_stdout(io.StringIO()):
        _, _, score_system = rewrite_bullets.build_system_prompts(
            rewrite_bullets.RulesBundle(
                rewrite_bullets.RULES_DIR, rewrite_bullets.SCORING_DIR
            ),
            rewrite_bullets.KnowledgeBase(),
        )
    return score_system, rewrite_bullets.persona_context("")


def run_audit(csv_path=None, out_path=None, sleep_seconds=SLEEP):
    """Audits clean bullet bank CSV and writes audited results with manager_test scores."""
    engine = ResumeEngine()
    score_system, persona = _score_context()

    if csv_path is None:
        csv_path = os.path.join(engine.kb_dir, "bullet-bank-clean.csv")
    if out_path is None:
        out_path = os.path.join(engine.kb_dir, "bullet-bank-audited.csv")

    if not os.path.exists(csv_path):
        cli_art.cli_warning(f"Input file not found: {csv_path}")
        return []

    df = pd.read_csv(csv_path)

    # --- RESUME FROM CHECKPOINT ---
    # If a partial output file already exists, load already-scored bullets and
    # skip them so a restart picks up exactly where it left off.
    already_scored_bullets = set()
    results = []

    if os.path.exists(out_path):
        try:
            existing = pd.read_csv(out_path)
            bullet_col = detect_bullet_col(existing.columns)
            if bullet_col is None:
                raise ValueError(
                    f"No known bullet column found in checkpoint. Columns: {list(existing.columns)}"
                )
            already_scored_bullets = set(
                existing[bullet_col].dropna().astype(str).tolist()
            )
            results = existing.to_dict("records")
            cli_art.cli_info(
                f"Resuming from checkpoint: {len(results)} bullets already scored, skipping them."
            )
        except Exception as e:
            cli_art.friendly_warning(
                e,
                "reading the existing audit checkpoint",
                "starting this audit fresh instead",
            )

    # Bullets removed on purpose (removed-bullets.csv, next to the output)
    # are settled work, not a backlog -- scoring one would only feed it back
    # into clustering and rewriting.
    removed = bullet_bank_state.load_removed(
        bullet_bank_state.removed_path(os.path.dirname(os.path.abspath(out_path)))
    )

    total = len(df)
    skipped = 0

    for i, row in df.iterrows():
        bullet = str(
            row.get("Bullet Point")
            or row.get("bullet")
            or row.get("achievement")
            or row.to_dict()
        )
        role_company = str(row.get("Role / Company", ""))

        # Skip if already scored in a previous run
        if bullet in already_scored_bullets:
            skipped += 1
            continue
        if removed.settles(bullet):
            continue

        processed = len(results) - skipped + 1
        cli_art.cli_info(f"[{i+1}/{total}] {bullet[:60]}...")

        try:
            data = decision_scoring.score(bullet, role_company, persona, score_system)
            results.append(
                {
                    **row.to_dict(),
                    **{
                        key: data.get(key)
                        for key in (
                            "accuracy_score",
                            "believability_score",
                            "clarity_score",
                            "ats_value",
                            "manager_test",
                            "weaknesses",
                            "main_problem",
                            "score_model",
                        )
                    },
                }
            )
        except Exception as e:
            cli_art.friendly_warning(
                e,
                "scoring this bullet",
                "marking it ERROR so you can rerun the audit to retry it",
            )
            results.append(
                {
                    **row.to_dict(),
                    "manager_test": "ERROR",
                    "weaknesses": f"[AUDIT_ERROR] {e}",
                }
            )

        # --- CHECKPOINT SAVE after every bullet ---
        with atomic_write(out_path) as f:
            pd.DataFrame(results).to_csv(f, index=False)
        cli_art.detail(f"Checkpoint saved ({len(results)} bullets scored)")

        if i < total - 1 and sleep_seconds > 0:
            time.sleep(sleep_seconds)

    error_count = sum(1 for r in results if r.get("manager_test") == "ERROR")
    cli_art.cli_success(f"Done. Results saved to {out_path}")
    cli_art.cli_info(
        f"PASS:  {sum(1 for r in results if r.get('manager_test') == 'PASS')}"
    )
    cli_art.cli_info(
        f"FAIL:  {sum(1 for r in results if r.get('manager_test') == 'FAIL')}"
    )
    if error_count:
        cli_art.cli_warning(f"ERROR: {error_count}")
    else:
        cli_art.cli_info(f"ERROR: {error_count}")

    return results


def main():
    run_audit()


if __name__ == "__main__":
    main()
