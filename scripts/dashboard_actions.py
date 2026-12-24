"""dashboard_actions.py -- CLI the Go dashboard shells out to mid-session
to trigger real work (Liveness Check, Tailor Resume, Update Status) on a
single JD, from inside the Jobs screen (dashboard/internal/ui/screens/
jobs.go). Each subcommand does its real work via the existing Python
functions, then refreshes the same --jobs-path file the dashboard is
reading from (via dashboard._export_jobs_to()) so the Go side can reload
fresh state after the subprocess returns.

See docs/superpowers/specs/2026-08-08-jobs-screen-actions-design.md.

Deliberately plain stderr, not cli_art/theme: jobs.go captures this
subprocess's stderr verbatim into its own error panel (see
runAction()/jobsActionCompleteMsg in dashboard/internal/ui/screens/jobs.go)
and styles it there -- Rich markup or ANSI codes emitted here would leak
into that Go-rendered panel as garbage rather than styled text.

THE USER_ERROR CONTRACT
-----------------------
Because that stderr goes through verbatim, a raw traceback or a terse
developer string used to land unfiltered in front of the least technical
part of the product. So on failure this module emits, as its VERY LAST
non-empty stderr line:

    USER_ERROR: <one plain-language sentence>

jobs.go's parseActionError() reads only the last non-empty line looking
for that prefix. When it finds one, the sentence becomes the error the
user sees and the full raw stderr moves behind the "d for details"
affordance -- nothing is lost, only deprioritized. When it finds none, it
falls back to showing raw stderr exactly as before.

Two rules follow from "last non-empty line", and breaking either silently
disables the contract:
  1. _user_error() must be the final thing written to stderr on any
     failing path.
  2. Nothing may print to stderr after it.

The plain sentence is produced by cli_art.describe_error(), the same
classifier the CLI's own friendly_error() uses, so a given failure reads
identically whether the user hit it from the terminal or the dashboard.
Importing cli_art here is safe despite the no-markup rule above:
describe_error() only returns strings, it never touches the Rich console.
"""

import argparse
import os
import sys
import traceback

import cli_art
import dedup_pending_roles
import jd_manager
import jd_source
import liveness
import orchestrator

import dashboard


def _user_error(message: str) -> None:
    """Emit the plain-language line jobs.go promotes into its error panel.

    Must be the last thing written to stderr on a failing path -- see the
    module docstring's contract."""
    print(f"USER_ERROR: {message}", file=sys.stderr)


def _user_error_from_exception(exc: BaseException, context: str) -> None:
    """Classify an unexpected exception into the same plain sentence the
    CLI would show for it, appending the suggested fix when there is one."""
    explanation, fix = cli_art.describe_error(exc, context)
    message = f"Couldn't finish {context}. {explanation}"
    if fix:
        message = f"{message} {fix}"
    _user_error(message)


def _liveness(jd_path: str, jobs_path: str) -> int:
    with jd_source.resolved_jd(jd_path) as (path, _is_db):
        return _liveness_at(path, jd_path, jobs_path)


def _liveness_at(path: str, jd_path: str, jobs_path: str) -> int:
    result = liveness.verify_jd_paths([path])
    if result.get("error"):
        # Raw detail first, plain sentence last -- see the contract above.
        print(
            f"liveness check failed for {jd_path}: {result['error']}", file=sys.stderr
        )
        _user_error(
            "Couldn't check whether this posting is still live. "
            "The job board may be unreachable right now -- try again in a moment."
        )
        return 1
    dashboard._export_jobs_to(jobs_path)
    return 0


def _tailor(jd_path: str, jobs_path: str) -> int:
    # Tailoring is the one action that materializes a real file. The
    # pipeline moves the JD into completed/ on success, which a temp file
    # cannot support -- and a job being tailored is one actually being
    # pursued, so it has earned the disk.
    if not os.path.exists(jd_path):
        try:
            jd_path = jd_source.materialize_permanently(jd_path)
        except LookupError as exc:
            print(f"tailor failed: {exc}", file=sys.stderr)
            _user_error("Couldn't find this job's details, so no resume was built.")
            return 1

    completed, _failed = orchestrator.run_pipeline(jd_path=jd_path)
    if completed == 0:
        print(f"tailoring failed for {jd_path}", file=sys.stderr)
        _user_error(
            "Couldn't build a tailored resume for this job. "
            "Run `resume doctor` to check your setup, then try again."
        )
        return 1
    dashboard._export_jobs_to(jobs_path)
    return 0


def _status(jd_path: str, new_status: str, jobs_path: str) -> int:
    if new_status not in jd_manager.APPLICATION_STATUSES:
        print(
            f"invalid status {new_status!r} -- must be one of {jd_manager.APPLICATION_STATUSES}",
            file=sys.stderr,
        )
        # This one is a programming error on the Go side, not something the
        # user did -- but it still reaches their screen, so it still gets a
        # sentence rather than a schema dump.
        _user_error(
            f'"{new_status}" isn\'t a status this app recognizes, so nothing was changed.'
        )
        return 1
    with jd_source.resolved_jd(jd_path) as (path, _is_db):
        jd_manager.save_application_status(path, new_status)
    dashboard._export_jobs_to(jobs_path)
    return 0


def _favorite(jd_path: str, jobs_path: str) -> int:
    """Toggles the shortlist mark on a role and reports the new state.

    Goes through jd_source.resolved_jd like _status does, so a
    database-only (hash-id) job is favoritable too: the mark is written to
    a temp JD and synced back into the row on exit, with no permanent file
    written. Shortlisting is a cheap, reversible act -- unlike tailoring,
    it has not "earned the disk".

    The printed line is what the dashboard's toast shows, so it names the
    resulting state rather than the action taken.
    """
    try:
        with jd_source.resolved_jd(jd_path) as (path, _is_db):
            now_favorited = jd_manager.toggle_favorite(path)
    except Exception as exc:
        print(f"favorite failed for {jd_path}: {exc}", file=sys.stderr)
        _user_error(
            "Couldn't update the shortlist for this role. "
            "Check that the posting still exists and try again."
        )
        return 1
    print("SHORTLISTED" if now_favorited else "UNSHORTLISTED")
    dashboard._export_jobs_to(jobs_path)
    return 0


def _archive_copies(archive_fn) -> None:
    """Archives the other pending copies of a just-archived posting (see
    dedup_pending_roles.archive_copies_of). Best-effort: the posting itself
    is already archived, so a failure here must not fail the action."""
    try:
        n = archive_fn()
        if n:
            print(
                f"Also archived {n} duplicate cop{'y' if n == 1 else 'ies'} of this posting."
            )
    except Exception as exc:
        print(f"note: could not archive duplicate copies: {exc}", file=sys.stderr)


def _archive(jd_path: str, jobs_path: str) -> int:
    try:
        if not os.path.exists(jd_path):
            # Database-only job: flip the status rather than moving a file.
            # Routing this through archive_jd would deposit a stray JD in
            # jds/archived/ -- the on-disk clutter jd_source exists to avoid.
            jd_source.set_status(jd_path, "archived")
            print(f"Archived job {jd_path} (database-only, no file moved)")
            _archive_copies(lambda: dedup_pending_roles.archive_copies_of_id(jd_path))
            dashboard._export_jobs_to(jobs_path)
            return 0

        archived_path = jd_manager.archive_jd(jd_path)
        print(f"Archived to: {archived_path}")
        _archive_copies(
            lambda: dedup_pending_roles.archive_copies_of_file(archived_path)
        )
    except Exception as exc:
        print(f"archive failed for {jd_path}: {exc}", file=sys.stderr)
        _user_error(
            "Couldn't archive this job posting. "
            "Check that the file still exists and try again."
        )
        return 1
    dashboard._export_jobs_to(jobs_path)
    return 0


def _export(jobs_path: str) -> int:
    """Writes the JD evaluation export to jobs_path. Delegates to
    dashboard._export_jobs_to so there is exactly one implementation of
    "what the export contains" -- the Python menu's launch path and the
    dashboard's own startup fallback must not drift apart."""
    import dashboard

    dashboard._export_jobs_to(jobs_path)
    return 0


def _scan(jobs_path: str) -> int:
    try:
        import scan

        scan.run_scan()
        dashboard._export_jobs_to(jobs_path)
        return 0
    except Exception as exc:
        print(f"scan failed: {exc}", file=sys.stderr)
        _user_error_from_exception(exc, "scanning job postings")
        return 1


def _batch_evaluate(jobs_path: str) -> int:
    try:
        import batch_evaluate

        batch_evaluate.evaluate_all_pending()
        dashboard._export_jobs_to(jobs_path)
        return 0
    except Exception as exc:
        print(f"batch evaluate failed: {exc}", file=sys.stderr)
        _user_error_from_exception(exc, "batch evaluating job postings")
        return 1


def _sweep_stale(jobs_path: str) -> int:
    try:
        import liveness

        liveness.run_liveness_check()
        dashboard._export_jobs_to(jobs_path)
        return 0
    except Exception as exc:
        print(f"liveness sweep failed: {exc}", file=sys.stderr)
        _user_error_from_exception(exc, "sweeping stale postings")
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    liveness_parser = subparsers.add_parser("liveness")
    liveness_parser.add_argument("jd_path")
    liveness_parser.add_argument("--jobs-path", required=True)

    tailor_parser = subparsers.add_parser("tailor")
    tailor_parser.add_argument("jd_path")
    tailor_parser.add_argument("--jobs-path", required=True)

    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("jd_path")
    status_parser.add_argument("new_status")
    status_parser.add_argument("--jobs-path", required=True)

    archive_parser = subparsers.add_parser("archive")
    archive_parser.add_argument("jd_path")
    archive_parser.add_argument("--jobs-path", required=True)

    favorite_parser = subparsers.add_parser("favorite")
    favorite_parser.add_argument("jd_path")
    favorite_parser.add_argument("--jobs-path", required=True)

    matrix_parser = subparsers.add_parser("matrix")
    matrix_parser.add_argument("jd_path")
    matrix_parser.add_argument("--jobs-path", required=True)

    batch_matrix_parser = subparsers.add_parser("batch_matrix")
    batch_matrix_parser.add_argument("--jobs-path", required=True)

    scan_parser = subparsers.add_parser("scan")
    scan_parser.add_argument("--jobs-path", required=True)

    batch_eval_parser = subparsers.add_parser("batch_evaluate")
    batch_eval_parser.add_argument("--jobs-path", required=True)

    sweep_parser = subparsers.add_parser("sweep_stale")
    sweep_parser.add_argument("--jobs-path", required=True)

    # Unlike the actions above, "export" takes no jd_path: it writes the
    # whole evaluation export. The Go dashboard calls this at startup when
    # it was launched without --jobs-path (a bare `dashboard --profile X`
    # rather than via the Python menu), which used to leave Browse & Manage
    # Jobs silently empty -- LoadJobs was simply never called.
    export_parser = subparsers.add_parser("export")
    export_parser.add_argument("--jobs-path", required=True)

    args = parser.parse_args()

    if args.command == "liveness":
        return _liveness(args.jd_path, args.jobs_path)
    if args.command == "tailor":
        return _tailor(args.jd_path, args.jobs_path)
    if args.command == "status":
        return _status(args.jd_path, args.new_status, args.jobs_path)
    if args.command == "archive":
        return _archive(args.jd_path, args.jobs_path)
    if args.command == "favorite":
        return _favorite(args.jd_path, args.jobs_path)
    if args.command == "matrix":
        return _matrix(args.jd_path, args.jobs_path)
    if args.command == "batch_matrix":
        return _batch_matrix(args.jobs_path)
    if args.command == "scan":
        return _scan(args.jobs_path)
    if args.command == "batch_evaluate":
        return _batch_evaluate(args.jobs_path)
    if args.command == "sweep_stale":
        return _sweep_stale(args.jobs_path)
    if args.command == "export":
        return _export(args.jobs_path)
    return 1


# What each subcommand was trying to do, phrased as the noun phrase
# describe_error()/friendly_error() expect after "Couldn't finish ...".
_ACTION_CONTEXTS = {
    "liveness": "checking whether this posting is still live",
    "tailor": "building a tailored resume for this job",
    "status": "updating this job's application status",
    "archive": "archiving this job posting",
    "matrix": "computing the skills gap matrix",
    "batch_matrix": "computing skills gap matrices in bulk",
    "scan": "scanning job postings",
    "batch_evaluate": "batch evaluating job postings",
    "sweep_stale": "sweeping stale postings",
    "export": "loading your evaluated jobs",
}

# What survived a cancel, for the actions where that is known. Same
# sentences as menu._CANCEL_RECOVERY: an overwhelmed user closes a run
# rather than debugging it, and "Cancelled." alone reads as "start over".
# Only actions whose work is saved incrementally are listed -- a claim
# that nothing was lost has to be true.
_CANCEL_RECOVERY = {
    "tailor": (
        "Nothing was lost -- an interrupted build resumes from its checkpoint, "
        "so re-running it picks up where this one stopped."
    ),
    "scan": (
        "Nothing was lost -- roles found before you stopped are already saved, "
        "and the next scan skips the ones it has."
    ),
    "batch_evaluate": "Nothing was lost -- scores are saved as each role finishes.",
}


def _cancelled_message(action: str) -> str:
    """The USER_ERROR line for a cancel, with its recovery sentence if any."""
    recovery = _CANCEL_RECOVERY.get(action)
    return f"Cancelled. {recovery}" if recovery else "Cancelled."


def _run() -> int:
    """main() with a catch-all so an unexpected exception still honors the
    USER_ERROR contract.

    Without this, any bug below this line printed a raw Python traceback,
    and jobs.go -- which forwards this subprocess's stderr verbatim by
    design -- rendered that traceback into the dashboard's error panel.
    A traceback is the single worst thing to show a job seeker, and it was
    the one failure mode the contract couldn't cover from the call sites
    alone, since it happens precisely where no call site is looking.

    The traceback is still written first, so `d for details` keeps the full
    diagnostic; only its position changes, from headline to detail."""
    try:
        return main()
    except SystemExit:
        # argparse's own --help/usage exits. Not a failure, and argparse
        # has already written its message -- appending a USER_ERROR line
        # would corrupt clean --help output.
        raise
    except KeyboardInterrupt:
        _user_error(_cancelled_message(sys.argv[1] if len(sys.argv) > 1 else ""))
        return 130
    except BaseException as exc:
        traceback.print_exc()
        context = _ACTION_CONTEXTS.get(
            sys.argv[1] if len(sys.argv) > 1 else "", "this action"
        )
        _user_error_from_exception(exc, context)
        return 1


class _SkillMatrixSkip(Exception):
    """Raised for expected "nothing to compute yet" cases (not a failure)."""


def _compute_skill_matrix_for_jd(path: str) -> None:
    """Compute and persist evaluation["skill_matrix"] for the JD at `path`.

    Scores each JD skill against the candidate's own VERIFIED skills
    (verified_tools.json, embedded offline by embed_verified_skills.py) --
    not the bullet bank. Whether a bullet exists demonstrating a skill is
    a separate question this matrix does not answer; a skill counts here
    the moment it's added as a verified skill, same as the user sees it
    in the Skills Bank Builder.

    Raises `_SkillMatrixSkip(message)` for expected non-error skip cases
    (not evaluated / no skills extracted / verified skills not embedded
    yet) and lets any other exception (e.g. a Gemini API failure)
    propagate as-is so callers can distinguish "nothing to do" from
    "something broke".
    """
    import json

    import embedding_cache
    import jd_manager
    import numpy as np
    import profile_paths
    from embed_bullet_bank import BATCH_SIZE, embed_batch, vector_cache

    evaluation = jd_manager.read_evaluation(path)
    if not evaluation:
        raise _SkillMatrixSkip("JD must be evaluated first.")

    with open(path, "r", encoding="utf-8") as f:
        jd_data = json.load(f)

    # jd_data["skills"] is only ever populated by scan_linkedin.py and
    # scan_jobright.py at scan time -- every other provider (the bulk
    # of the corpus) never writes it, which used to make the matrix
    # unusable for most postings. Fall back to the same
    # extract_keywords.md extraction the tailoring pipeline's Step
    # 1.5 already runs, cached on the JD via _extracted_keywords so a
    # repeat "m" press doesn't pay for it twice.
    skills = jd_data.get("skills") or []
    skill_names = [s.get("skill", "") for s in skills if s.get("skill")]
    if not skill_names:
        import orchestrator

        jd_keywords = orchestrator.get_or_extract_jd_keywords(path)
        if jd_keywords:
            seen = set()
            for name in (
                list(jd_keywords.get("tools") or [])
                + list(jd_keywords.get("hard_skills") or [])
                + list(jd_keywords.get("core_functions") or [])
            ):
                name = (name or "").strip()
                if name and name.lower() not in seen:
                    seen.add(name.lower())
                    skill_names.append(name)

    if not skill_names:
        raise _SkillMatrixSkip("No named skills extracted for this JD.")

    verified_vecs = _load_verified_skill_reference_vectors()
    if verified_vecs is None:
        raise _SkillMatrixSkip(
            "No verified skills embedded yet. Run Settings & Upkeep -> "
            "Refresh Skill Embeddings first."
        )

    anchored_mask = _load_verified_skill_anchored_mask()

    # Through the shared text-keyed cache: a phrase like "Salesforce" is
    # embedded once for every posting that names it, and recomputing a
    # matrix whose phrases are all cached makes no API calls.
    cache = vector_cache(profile_paths.kb_dir())
    embedding_cache.embed_missing(cache, skill_names, embed_batch, BATCH_SIZE)
    skill_vecs = cache.matrix_for(skill_names)

    reference = _coverage_reference(verified_vecs, anchored_mask)
    jd_manager.save_skill_matrix(
        path,
        _score_skill_matrix(skill_names, skill_vecs, verified_vecs, reference),
        jd_manager._current_skills_hash(),
    )


def _score_skill_matrix(skill_names, skill_vecs, verified_vecs, reference) -> list:
    """Each JD skill's coverage: its best match among the verified skills,
    ranked against the reference distribution. Pure math, no API calls."""
    import numpy as np
    from vector_store import cosine_similarity_matrix

    skill_matrix = []
    for name, vec in zip(skill_names, skill_vecs):
        if len(vec):
            scores = cosine_similarity_matrix(
                np.array(vec, dtype=np.float32), verified_vecs
            )
            max_score = float(np.max(scores)) if len(scores) > 0 else 0.0
            skill_matrix.append(
                {"skill": name, "coverage": _coverage_percentile(max_score, reference)}
            )
    skill_matrix.sort(key=lambda x: x["coverage"])
    return skill_matrix


def _outdated_matrices(current_sha) -> list:
    """Pending evaluated jobs whose skill matrix is stamped with an older
    skills list, as (path, phrases). Matrices from before stamping carry no
    version and are left as they are: their phrases were never cached, so
    redoing them would cost an API call per job."""
    import picker

    out = []
    for jd in picker.list_all_evaluated_jds(statuses=["Pending"]):
        evaluation = jd.get("evaluation") or {}
        matrix = evaluation.get("skill_matrix")
        stamped = evaluation.get("skill_matrix_skills_sha")
        if matrix and stamped and stamped != current_sha:
            phrases = [row.get("skill") for row in matrix if isinstance(row, dict)]
            out.append((jd["path"], [p for p in phrases if p]))
    return out


def refresh_outdated_matrices() -> dict:
    """Recomputes every outdated skill matrix whose phrases are all in the
    vector cache, from cached vectors alone (no API calls), so the Jobs
    screen is current after a skills change. A matrix with an uncached
    phrase is counted in need_api and left as it is. Returns counts."""
    import jd_manager
    import jd_source
    import profile_paths
    from embed_bullet_bank import vector_cache

    current_sha = jd_manager._current_skills_hash()
    verified_vecs = _load_verified_skill_reference_vectors()
    if not current_sha or verified_vecs is None:
        return {"recomputed": 0, "need_api": 0}
    reference = _coverage_reference(verified_vecs, _load_verified_skill_anchored_mask())
    cache = vector_cache(profile_paths.kb_dir())
    recomputed = need_api = 0
    for jd_path, phrases in _outdated_matrices(current_sha):
        if not phrases or cache.missing(phrases):
            need_api += 1
            continue
        matrix = _score_skill_matrix(
            phrases, cache.matrix_for(phrases), verified_vecs, reference
        )
        with jd_source.resolved_jd(jd_path) as (path, _is_db):
            jd_manager.save_skill_matrix(path, matrix, current_sha)
        recomputed += 1
    return {"recomputed": recomputed, "need_api": need_api}


def _matrix(jd_path: str, jobs_path: str) -> int:
    import jd_source

    try:
        resolved_ctx = jd_source.resolved_jd(jd_path)
    except LookupError as exc:
        print(f"matrix lookup failed for {jd_path}: {exc}", file=sys.stderr)
        _user_error(
            "Couldn't find this job's details to compute the skills gap matrix."
        )
        return 1

    try:
        with resolved_ctx as (path, _is_db):
            _compute_skill_matrix_for_jd(path)
    except _SkillMatrixSkip as skip:
        _user_error(str(skip))
        return 1
    except Exception as e:
        _user_error_from_exception(e, "computing the skills gap matrix")
        return 1

    return _export(jobs_path)


def _batch_matrix(jobs_path: str, max_jobs: int = 30) -> int:
    """Compute the skills gap matrix for pending evaluated jobs missing one.

    Bounded by `max_jobs` per invocation, same reasoning as
    `refresh_verified_ledger.py --max-chunks`: each skill costs a real
    Gemini embedding call, so an unbounded sweep over the whole pending
    backlog is a real, uncontrolled spend.
    """
    import jd_source
    import picker

    try:
        candidates = [
            jd["path"]
            for jd in picker.list_all_evaluated_jds(statuses=["Pending"])
            if not (jd.get("evaluation") or {}).get("skill_matrix")
        ][:max_jobs]

        computed = 0
        skipped = 0
        failed = 0
        for jd_path in candidates:
            try:
                with jd_source.resolved_jd(jd_path) as (path, _is_db):
                    _compute_skill_matrix_for_jd(path)
                computed += 1
            except _SkillMatrixSkip as skip:
                print(f"skipped {jd_path}: {skip}", file=sys.stderr)
                skipped += 1
            except Exception as e:
                print(f"failed {jd_path}: {e}", file=sys.stderr)
                failed += 1

        print(
            f"Skills gap matrix: {computed} computed, {skipped} skipped, "
            f"{failed} failed (of {len(candidates)} candidates)."
        )
    except Exception as e:
        _user_error_from_exception(e, "computing skills gap matrices in bulk")
        return 1

    return _export(jobs_path)


# Coverage is a RANK, not a raw cosine, and that is deliberate.
#
# Gemini text embeddings occupy a narrow cone: measured over this profile's
# own 844-bullet corpus on 2026-08-24, the similarity between two RANDOMLY
# CHOSEN bullets had a median of 0.727, and 5% of unrelated pairs already
# exceeded 0.85. Because the matrix scores a skill by its MAX similarity
# over the whole reference set, an affine rescale of raw cosine is
# degenerate: the earlier (x - 0.50) / 0.35 mapping pinned 95% of queries
# at 100% and never returned less than 63.9%, so the bar could not express
# a gap -- the one thing a "Skills Gap Matrix" exists to show.
#
# Ranking against the reference set's own best-match distribution
# sidesteps the problem: it needs no hand-tuned constants, and it
# re-calibrates itself as verified skills are added/removed or the
# embedding model changes.
def _load_verified_skill_reference_vectors():
    """Cached embeddings of every verified tool/skill NAME (short phrases),
    built offline by embed_verified_skills.py. Returns None if the cache
    doesn't exist yet -- callers treat that as "nothing to compute
    against yet" and skip rather than fail.
    """
    import os

    import numpy as np
    import profile_paths

    path = os.path.join(profile_paths.kb_dir(), "verified_skill_vectors_ge2_d768.npy")
    if not os.path.exists(path):
        return None
    vecs = np.load(path)
    return vecs if len(vecs) > 0 else None


def _load_verified_skill_anchored_mask():
    """Bool array parallel to the verified-skill vector matrix: True for
    tools that have at least one real-employer entry (not "Self / Profile"
    and not blank).  Loaded from the meta sidecar written by
    embed_verified_skills.py.  Returns None when the sidecar is missing or
    predates the anchored field -- callers fall back to treating all tools
    as anchored.
    """
    import json
    import os

    import numpy as np
    import profile_paths

    meta_path = os.path.join(
        profile_paths.kb_dir(), "verified_skill_vectors_ge2_d768.meta"
    )
    if not os.path.exists(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        flags = meta.get("anchored")
        if not flags:
            return None
        return np.array(flags, dtype=bool)
    except Exception:
        return None


# Minimum number of employer-anchored tools required to use the anchored-only
# reference distribution.  Below this the profile is too thin to calibrate
# against and we fall back to the full set.
_MIN_ANCHORED_FOR_REFERENCE = 3


def _coverage_reference(verified_skill_vecs, anchored_mask=None):
    """Distribution of best-match similarity a SKILL PHRASE should be
    ranked against: each verified skill's own best match against every
    OTHER verified skill (diagonal masked so a skill never matches
    itself). This is deliberately skill-name-to-skill-name, the same
    shape of comparison a JD's extracted skill names get against those
    same verified names -- apples to apples, and it makes no reference to
    the bullet bank at all (a skill counting as "covered" here means the
    candidate has claimed it as a verified skill, not that a bullet
    happens to demonstrate it -- those are different questions).

    When anchored_mask is supplied, the reference distribution is built
    from employer-anchored tools only (tools with a real employer entry,
    not the "Self / Profile" sentinel the skill-gap scanner writes).  This
    prevents a dense cluster of 1,800+ scanner-absorbed JD phrases from
    raising the reference floor so high that cross-domain skills always
    score 0%.  JD skills are still compared against ALL vectors for the
    max_score lookup; only the calibration changes.
    """
    import numpy as np

    ref_vecs = verified_skill_vecs
    if (
        anchored_mask is not None
        and len(anchored_mask) == len(verified_skill_vecs)
        and anchored_mask.sum() >= _MIN_ANCHORED_FOR_REFERENCE
    ):
        ref_vecs = verified_skill_vecs[anchored_mask]

    sims = ref_vecs @ ref_vecs.T
    np.fill_diagonal(sims, -1.0)
    return np.sort(sims.max(axis=1))


def _coverage_percentile(max_score: float, reference) -> float:
    """Percent of the reference distribution that max_score meets or beats."""
    import numpy as np

    if reference is None or len(reference) == 0:
        return 0.0
    rank = int(np.searchsorted(reference, max_score, side="right"))
    return round(100.0 * rank / len(reference), 1)


if __name__ == "__main__":
    sys.exit(_run())
