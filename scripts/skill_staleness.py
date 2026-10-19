"""Whether a change to the skills list should mark a job's score stale.

Embedding upkeep, step 6 (Resume Pipeline Redesign Plan). A score records
the names_sha of the skills list it was computed against. Any change to
that list used to make every score stale, so adding one skill put the whole
job list up for re-scoring. Now a change counts against a job only when an
added or removed name matches one of the job's own skills (its
skill_matrix), exactly or by meaning at the 0.82 threshold
orchestrator.semantic_skill_matches uses.

What changed is read from embed_verified_skills' names history. A hash the
history never recorded (scores from before it existed) still counts as
stale, as before: there is no telling what changed.
"""

import functools

import numpy as np

import embed_verified_skills
import embedding_cache
import jd_manager
from embed_bullet_bank import vector_cache

# Same threshold as orchestrator.SEMANTIC_SKILL_MATCH_THRESHOLD.
MEANING_THRESHOLD = 0.82


@functools.lru_cache(maxsize=16)
def changed_names(saved_sha: str, current_sha: str) -> frozenset | None:
    """Cache keys of the names added or removed between two skills lists,
    or None when either list was never recorded."""
    old = embed_verified_skills.names_for_sha(saved_sha)
    new = embed_verified_skills.names_for_sha(current_sha)
    if old is None or new is None:
        return None
    before = {embedding_cache.cache_key(n) for n in old}
    after = {embedding_cache.cache_key(n) for n in new}
    return frozenset(before ^ after)


@functools.lru_cache(maxsize=1)
def _cache():
    return vector_cache(embed_verified_skills.KB_DIR)


def _close_in_meaning(job_skills: list, changed: frozenset) -> bool:
    """True when a job skill and a changed name are at least
    MEANING_THRESHOLD apart in cosine similarity. Only phrases already in
    the cache are compared: a staleness check never calls the API."""
    cache = _cache()
    job = [s for s in job_skills if s in cache]
    names = [n for n in changed if n in cache]
    if not job or not names:
        return False
    a = cache.matrix_for(job)
    b = cache.matrix_for(names)
    a = a / (np.linalg.norm(a, axis=1, keepdims=True) + 1e-9)
    b = b / (np.linalg.norm(b, axis=1, keepdims=True) + 1e-9)
    return bool((a @ b.T).max() >= MEANING_THRESHOLD)


def touches_job(evaluation: dict) -> bool:
    """Whether the skills list changed since this evaluation in a way that
    affects the job. False when nothing changed or no hash was recorded."""
    saved = evaluation.get("skills_ledger_hash")
    current = jd_manager._current_skills_hash()
    if not saved or not current or saved == current:
        return False
    changed = changed_names(saved, current)
    if changed is None:
        return True
    if not changed:
        return False
    job_skills = [
        str(row.get("skill"))
        for row in evaluation.get("skill_matrix") or []
        if isinstance(row, dict) and row.get("skill")
    ]
    if not job_skills:
        # No record of which skills the job names: can't rule it out.
        return True
    if any(embedding_cache.cache_key(s) in changed for s in job_skills):
        return True
    return _close_in_meaning(job_skills, changed)
