"""embed_verified_skills.py — One-time offline embedder for the Skills Gap
Matrix's calibration reference.

Run this script whenever verified_tools.json changes. It embeds every
verified tool/skill NAME (short phrases, e.g. "Salesforce CRM") using
gemini-embedding-2, taking every name already embedded from
embedding_cache.py so only new names reach the API, and saves:

  profiles/<profile>/knowledge_base/verified_skill_vectors_ge2_d768.npy
      Shape: (N, 768) float32 array, one row per unique tool/skill name.

  profiles/<profile>/knowledge_base/verified_skill_vectors_ge2_d768.meta
      JSON sidecar: model name, dimension, row count, name-list hash.

Why this exists: dashboard_actions._coverage_reference() ranks a JD skill's
best match against the bullet bank by percentile. Ranking a short skill
PHRASE ("Content Strategy") against a reference built from full BULLET
sentences systematically deflates real matches -- bullet-to-bullet
similarity runs high (same writing style/length), so a genuinely strong
0.71 cosine match for a skill phrase can rank at the very bottom of a
0.72-floor bullet-to-bullet distribution and read as 0% coverage. Ranking
against other short skill-phrase embeddings instead is an apples-to-apples
comparison. See dashboard_actions._coverage_reference()'s own docstring.

The .npy file is loaded at runtime by dashboard_actions._coverage_reference().
If it's missing, coverage falls back to the old bullet-to-bullet reference
rather than failing -- this script is an accuracy improvement, not a hard
dependency.

Usage:
    python scripts/embed_verified_skills.py

Dependencies:
    pip install requests numpy python-dotenv
"""

import hashlib
import json
import os
import sys

import numpy as np

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import cli_art  # noqa: E402
import embedding_cache  # noqa: E402
import profile_paths  # noqa: E402
import theme  # noqa: E402
from atomic_write import atomic_write  # noqa: E402
from embed_bullet_bank import (  # noqa: E402
    BATCH_SIZE,
    EMBED_DIM,
    EMBED_MODEL,
    EMBED_SLEEP,
    embed_batch,
    vector_cache,
)

KB_DIR = profile_paths.kb_dir()
TOOLS_JSON_PATH = os.path.join(KB_DIR, "verified_tools.json")
NPY_PATH = os.path.join(KB_DIR, f"verified_skill_vectors_ge2_d{EMBED_DIM}.npy")
META_PATH = os.path.join(KB_DIR, f"verified_skill_vectors_ge2_d{EMBED_DIM}.meta")
CHECKPOINT_PATH = os.path.join(
    KB_DIR, f"verified_skill_vectors_ge2_d{EMBED_DIM}.checkpoint.npz"
)


_SELF_PROFILE_EMPLOYER = "self / profile"


def _names_sha(names: list) -> str:
    return hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()


def load_verified_skill_names() -> list:
    """Every unique verified tool/skill name, case-insensitively deduped
    and sorted for a stable, reproducible embedding order."""
    with open(TOOLS_JSON_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    tools = data.get("tools", []) if isinstance(data, dict) else data
    seen = set()
    names = []
    for t in tools or []:
        name = (t.get("name") or "").strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return sorted(names)


def load_anchored_flags(names: list) -> list[bool]:
    """Parallel bool list to `names`: True when at least one entry for that
    tool name has a real employer (i.e. employer is not blank and not the
    scanner-absorbed "Self / Profile" sentinel).  Used to build an
    employer-grounded calibration reference in the skills-gap matrix."""
    with open(TOOLS_JSON_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    tools = data.get("tools", []) if isinstance(data, dict) else data
    anchored: set[str] = set()
    for t in tools or []:
        name = (t.get("name") or "").strip()
        employer = (t.get("employer") or "").strip()
        if name and employer.lower() not in ("", _SELF_PROFILE_EMPLOYER):
            anchored.add(name.lower())
    return [n.lower() in anchored for n in names]


def save_checkpoint(next_index: int, names_sha_value: str):
    """Records progress (names with a vector so far); resuming itself comes
    from the cache."""
    np.savez(
        CHECKPOINT_PATH,
        next_index=np.array(next_index),
        names_sha=np.array(names_sha_value),
    )


def index_is_current(names: list) -> bool:
    """True when the saved matrix was built from exactly these names."""
    try:
        with open(META_PATH, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return False
    return meta.get("names_sha") == _names_sha(names) and os.path.exists(NPY_PATH)


# A save that adds more names than this (a first run, a big import) leaves
# the embedding to the menu's step instead of holding up the save.
SAVE_EMBED_LIMIT = 40
# Skills lists kept by names_sha, so a later check can tell which names
# changed since a job was scored (picker._evaluation_is_stale).
HISTORY_NAME = "verified_skill_names_history.json"
HISTORY_KEEP = 20


def _history_path() -> str:
    """Beside the skill vectors, wherever NPY_PATH points."""
    return os.path.join(os.path.dirname(NPY_PATH), HISTORY_NAME)


def record_names(names: list, sha: str | None = None) -> None:
    """Adds this skills list to the history under its names_sha (newest
    last, the oldest dropped past HISTORY_KEEP)."""
    sha = sha or _names_sha(names)
    try:
        with open(_history_path(), "r", encoding="utf-8") as f:
            history = json.load(f)
    except (OSError, ValueError):
        history = {}
    if sha in history:
        return
    history[sha] = names
    while len(history) > HISTORY_KEEP:
        history.pop(next(iter(history)))
    with atomic_write(_history_path()) as f:
        json.dump(history, f)


def names_for_sha(sha: str) -> list | None:
    """The skills list recorded under sha, or None if it was never seen."""
    try:
        with open(_history_path(), "r", encoding="utf-8") as f:
            names = json.load(f).get(sha)
    except (OSError, ValueError):
        return None
    return names if isinstance(names, list) else None


def main(quiet: bool = False):
    """Brings the skill vectors up to date, embedding only names the cache
    lacks. quiet=True prints nothing (a save or build runs it)."""

    def show(message: str) -> None:
        if not quiet:
            cli_art.console.print(message, soft_wrap=True)

    def info(message: str) -> None:
        if not quiet:
            cli_art.cli_info(message)

    if not os.path.exists(TOOLS_JSON_PATH):
        raise FileNotFoundError(f"Verified tools file not found: {TOOLS_JSON_PATH}")

    names = load_verified_skill_names()
    anchored = load_anchored_flags(names)
    total = len(names)
    show(
        f"{theme.colorize_icon('bullet_bank')} Loaded {total} unique verified skill/tool names"
    )
    current_sha = _names_sha(names)

    cache = vector_cache(os.path.dirname(NPY_PATH))
    if index_is_current(names):
        import embed_bullet_bank

        embed_bullet_bank.seed_cache_from_index(cache, names, NPY_PATH)
        record_names(names, current_sha)
        info("Skill vectors already match verified_tools.json -- skipping.")
        return

    todo = cache.missing(names)
    n_batches = (len(todo) + BATCH_SIZE - 1) // BATCH_SIZE
    est_secs = max(n_batches - 1, 0) * EMBED_SLEEP
    show(f"{theme.colorize_icon('build')} Embedding with {EMBED_MODEL} @ {EMBED_DIM}d")
    info(
        f"{len(todo)} of {total} names are new -> {n_batches} API call(s); "
        "the rest come from the cache"
    )
    info(f"Estimated time: ~{est_secs // 60}m {est_secs % 60}s")

    already = total - len(todo)

    def _progress(done: int, n: int) -> None:
        info(f"Embedded {done}/{n} new name(s)")
        save_checkpoint(already + done, current_sha)

    embedding_cache.embed_missing(
        cache, todo, embed_batch, BATCH_SIZE, EMBED_SLEEP, on_batch=_progress
    )

    matrix = cache.matrix_for(names)
    np.save(NPY_PATH, matrix)
    show(
        f"\n{theme.colorize_icon('success')} Saved {matrix.shape} vector matrix -> {NPY_PATH}"
    )

    meta = {
        "model": EMBED_MODEL,
        "dim": EMBED_DIM,
        "rows": total,
        "source": TOOLS_JSON_PATH,
        "names_sha": current_sha,
        "anchored": anchored,
    }
    with atomic_write(META_PATH) as f:
        json.dump(meta, f, indent=2)
    record_names(names, current_sha)
    show(f"{theme.colorize_icon('save')} Saved metadata sidecar -> {META_PATH}")

    if os.path.exists(CHECKPOINT_PATH):
        os.remove(CHECKPOINT_PATH)
        info("Checkpoint file removed.")

    show(
        f"\n{theme.colorize_icon('complete')} Done. Run this script again whenever "
        "verified_tools.json changes."
    )


def refresh(tools_path: str | None = None) -> str | None:
    """Brings the skill vectors up to date after verified_tools.json
    changes, usually with one API call. Returns None when they are current,
    else a warning to show. Never raises: a failed embed must not undo the
    save that called it, and the next save or build tries again. A tools
    file other than this profile's (a test's temp copy) is left alone."""
    if tools_path and os.path.abspath(tools_path) != os.path.abspath(TOOLS_JSON_PATH):
        return None
    try:
        names = load_verified_skill_names()
        if index_is_current(names):
            return None
        todo = vector_cache(os.path.dirname(NPY_PATH)).missing(names)
        if len(todo) > SAVE_EMBED_LIMIT:
            return (
                f"{len(todo)} skill names need embedding, more than a save should wait "
                "for. Run the Embed verified skills step; meaning-based skill matching "
                "is off until then."
            )
        main(quiet=True)
    except Exception as e:
        return (
            f"Skill vectors not updated ({e}). The save is kept and the next save or "
            "build tries again; meaning-based skill matching is off until then."
        )
    try:
        # Every Skills matrix computed against the old list, redone from
        # cached vectors (no API calls) so the Jobs screen stays current.
        import dashboard_actions

        dashboard_actions.refresh_outdated_matrices()
    except Exception as e:
        return f"Skills matrices not refreshed ({e}); Shift+M on the Jobs screen redoes them."
    return None


if __name__ == "__main__":
    main()
