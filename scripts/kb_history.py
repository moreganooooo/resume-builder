"""kb_history.py -- private, local version history for a profile's own data.

profiles/<name>/ and data/<name>/ are gitignored in the main repo on purpose
(they hold personal data), so a bad merge or a mistaken edit to the bank used
to be recoverable only from hand-made .bak copies. This keeps a git history of
both folders without putting anything inside them:

- The git directories live under ~/.resume-builder/history/, outside the
  repo and outside every Syncthing folder. Syncing a .git directory between
  machines corrupts it, so each machine keeps its own history.
- They have no remote. Nothing here ever leaves the machine.
- Only text files are tracked (TRACKED_SUFFIXES). That is an allowlist so
  .env, .linkedin_cookie, databases and vector caches stay out by default
  rather than by remembering to exclude them.

save() runs at the top of every real pipeline run, and `resume history`
saves, lists and restores by hand.
"""

import os
import subprocess
import sys

import profile_paths

# /usr/bin/git on a Mac is a launcher that spends ~0.3s finding this one on
# every call, and a single save makes about ten calls.
_APPLE_GIT = "/Library/Developer/CommandLineTools/usr/bin/git"

TRACKED_SUFFIXES = ("csv", "json", "md", "yml", "yaml", "py", "txt", "html")

_NEVER_TRACK = (
    ".env*",
    "*cookie*",
    "*token*",
    "*.bak*",
    "*.backup-*",
    "*.sync-conflict-*",
    "__pycache__/",
    ".st*",
    "kb_snapshots/",
    "knowledge_base/archive/",
    "knowledge_base/backups/",
    # Vector caches: large, and rebuilt from the text that is tracked.
    "embedding_cache_*",
    "doc_chunks_*",
)


class HistoryError(RuntimeError):
    """git is missing or refused; the message is safe to show as is."""


def _base_dir() -> str:
    return os.environ.get("RESUME_HISTORY_DIR") or os.path.expanduser(
        "~/.resume-builder/history"
    )


def roots(profile: str | None = None) -> dict[str, str]:
    """{label: folder} for the two folders that get a history."""
    name = profile or profile_paths.active_profile()
    return {
        "profile": profile_paths.profile_root(name),
        "data": profile_paths.data_dir(name),
    }


def git_dir(label: str, profile: str | None = None) -> str:
    name = profile or profile_paths.active_profile()
    return os.path.join(_base_dir(), name, f"{label}.git")


def _git(label: str, profile: str | None, *args: str) -> str:
    """Runs git against one history. The -c flags cut out the user's own git
    config: a global ignore file, hooks or commit signing would each change
    what gets saved, or block it."""
    cmd = [
        _APPLE_GIT if os.path.exists(_APPLE_GIT) else "git",
        f"--git-dir={git_dir(label, profile)}",
        f"--work-tree={roots(profile)[label]}",
        "-c",
        f"core.excludesFile={os.devnull}",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.quotepath=false",
        "-c",
        "user.name=resume-builder",
        "-c",
        "user.email=resume-builder@localhost",
        *args,
    ]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        done = subprocess.run(
            cmd,
            cwd=roots(profile)[label],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HistoryError(f"could not run git: {e}") from e
    if done.returncode != 0:
        raise HistoryError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout


def _exclude_text() -> str:
    """Ignore everything, let directories and text files back in, then take
    the never-track names out again. Order matters: the last match wins."""
    lines = ["*", "!*/"]
    lines += [f"!*.{suffix}" for suffix in TRACKED_SUFFIXES]
    lines += list(_NEVER_TRACK)
    return "\n".join(lines) + "\n"


def _ensure(label: str, profile: str | None) -> None:
    path = git_dir(label, profile)
    if not os.path.isdir(path):
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        _git(label, profile, "init", "--quiet")
        os.chmod(path, 0o700)
    # Rewritten every time so a change to the rules reaches old histories.
    info = os.path.join(path, "info")
    os.makedirs(info, exist_ok=True)
    with open(os.path.join(info, "exclude"), "w", encoding="utf-8") as f:
        f.write(_exclude_text())


def save(message: str, profile: str | None = None) -> dict[str, int]:
    """Commits whatever changed. Returns {label: files changed}; folders that
    don't exist yet are skipped."""
    changed = {}
    for label, root in roots(profile).items():
        if not os.path.isdir(root):
            continue
        _ensure(label, profile)
        _git(label, profile, "add", "--all", ".")
        names = _git(label, profile, "diff", "--cached", "--name-only")
        count = len(names.splitlines())
        if count:
            _git(label, profile, "commit", "--quiet", "-m", message)
        changed[label] = count
    return changed


def save_quietly(message: str, profile: str | None = None) -> str:
    """save() for the pipeline: a history problem must never stop a build, so
    it comes back as a warning for the caller to print ("" when fine).

    Skipped under tests that haven't pointed RESUME_HISTORY_DIR somewhere
    else: the snapshot this replaced was run by the test suite against the
    real profile, and each run pushed out one of the five copies it kept."""
    if "unittest" in sys.modules and not os.environ.get("RESUME_HISTORY_DIR"):
        return ""
    try:
        save(message, profile)
    except (HistoryError, OSError) as e:
        return f"Could not save a version of your profile data: {e}"
    return ""


def _locate(path: str, profile: str | None) -> tuple[str, str]:
    """(label, path inside that folder) for a path the user typed: absolute,
    relative to where they are, relative to either folder, or just a name."""
    folders = roots(profile)
    for candidate in (os.path.abspath(os.path.expanduser(path)),):
        for label, root in folders.items():
            rel = os.path.relpath(os.path.realpath(candidate), os.path.realpath(root))
            if not rel.startswith(os.pardir):
                return label, rel
    found = []
    for label in folders:
        if not os.path.isdir(git_dir(label, profile)):
            continue
        # Every path ever saved, so a deleted file can still be found.
        names = set(
            _git(label, profile, "log", "--all", "--name-only", "--format=").split("\n")
        )
        found += [
            (label, n)
            for n in sorted(names)
            if n and (n == path or n.endswith("/" + path))
        ]
    if not found:
        raise HistoryError(f"no saved version of {path!r}")
    # A bare name means the live knowledge base file, not an archived copy.
    live = [f for f in found if f == ("profile", f"knowledge_base/{path}")]
    if live:
        return live[0]
    if len(found) > 1:
        options = ", ".join(n for _, n in found[:5])
        raise HistoryError(f"{path!r} matches more than one file: {options}")
    return found[0]


def versions(
    path: str | None = None, profile: str | None = None, limit: int = 20
) -> list[tuple[str, str, str, str]]:
    """Newest first: (version, date, what it was, folder label)."""
    if path:
        label, rel = _locate(path, profile)
        targets = [(label, ["--", rel])]
    else:
        targets = [(label, []) for label in roots(profile)]
    rows = []
    for label, tail in targets:
        if not os.path.isdir(git_dir(label, profile)):
            continue
        out = _git(
            label,
            profile,
            "log",
            f"-{limit}",
            "--date=format:%Y-%m-%d %H:%M:%S",
            "--format=%h%x09%ad%x09%s",
            *tail,
        )
        for line in out.splitlines():
            version, date, message = line.split("\t", 2)
            rows.append((version, date, message, label))
    return sorted(rows, key=lambda r: r[1], reverse=True)[:limit]


def restore(path: str, version: str, profile: str | None = None) -> str:
    """Puts one file back to a saved version and returns its full path. The
    current contents are saved first, so a restore can itself be undone."""
    label, rel = _locate(path, profile)
    if version.startswith("-"):
        raise HistoryError(f"{version!r} is not a version")
    _git(label, profile, "cat-file", "-e", f"{version}:{rel}")
    save(f"before restoring {rel}", profile)
    _git(label, profile, "checkout", version, "--", rel)
    save(f"restored {rel} from {version}", profile)
    return os.path.join(roots(profile)[label], rel)
