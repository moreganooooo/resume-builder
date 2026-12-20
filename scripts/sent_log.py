"""Records how each sent resume was framed, and reports replies by framing.

Phase 0 of the Resume Pipeline Redesign Plan: tag each sent resume with its
kind of role and its angle (how Treering was framed), and log the minutes
spent reviewing it before sending. Inbox sync already moves each
application's status as replies arrive, so over time the report shows
which framings get responses, and the minutes show whether review time
drops as the pipeline is rebuilt.
"""

import json
import os
import statistics

import jd_manager

# Suggestions, not a closed list: a new kind of role brings a new angle.
ROLE_KINDS = ["marketing", "content", "enablement", "sales", "admin"]
ANGLES = ["campaign", "content", "enablement", "operations", "sales"]
# Any answer at all, a rejection included, counts as a reply.
REPLY_STATUSES = {"Responded", "Interview", "Offer", "Rejected"}
INTERVIEW_STATUSES = {"Interview", "Offer"}


def _jd_paths() -> list:
    """Every JD with a built resume: completed, plus archived and expired
    ones, since a sent application can end up in either."""
    return (
        jd_manager.get_completed_jds()
        + jd_manager.get_archived_jds()
        + jd_manager.get_expired_jds()
    )


def _row(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return {
        "path": path,
        "title": data.get("job_title", ""),
        "company": data.get("company_name", ""),
        "status": (data.get("_application") or {}).get("status"),
        "sent": data.get("_sent"),
    }


def _rows(paths: list | None = None) -> list:
    rows = (_row(p) for p in (paths if paths is not None else _jd_paths()))
    return [r for r in rows if r]


def find_jobs(query: str, paths: list | None = None) -> list:
    """Built resumes whose title, company or file name holds every word of
    query, case-insensitively."""
    words = query.lower().split()
    found = []
    for row in _rows(paths):
        haystack = f"{row['title']} {row['company']} {os.path.basename(row['path'])}"
        if all(word in haystack.lower() for word in words):
            found.append(row)
    return found


def recent_untagged(limit: int = 10, paths: list | None = None) -> list:
    """The most recently touched built resumes not yet logged as sent."""
    rows = [r for r in _rows(paths) if not r["sent"]]
    rows.sort(key=lambda r: os.path.getmtime(r["path"]), reverse=True)
    return rows[:limit]


def record_send(path: str, kind: str, angle: str, review_minutes: int) -> None:
    """Tags the JD as sent, and marks it Applied if it has no status yet so
    inbox sync and follow-ups have a date to work from. A status already
    past Applied (an interview recorded first) is left alone."""
    jd_manager.save_sent_record(
        path,
        {
            "kind": kind.strip().lower(),
            "angle": angle.strip().lower(),
            "review_minutes": review_minutes,
        },
    )
    if not (jd_manager.read_application_status(path) or {}).get("status"):
        jd_manager.save_application_status(path, "Applied")


def _summary(group: str, rows: list) -> dict:
    minutes = [
        r["sent"]["review_minutes"]
        for r in rows
        if isinstance(r["sent"].get("review_minutes"), (int, float))
    ]
    return {
        "group": group,
        "sent": len(rows),
        "replies": sum(r["status"] in REPLY_STATUSES for r in rows),
        "interviews": sum(r["status"] in INTERVIEW_STATUSES for r in rows),
        "median_minutes": statistics.median(minutes) if minutes else None,
    }


def report(paths: list | None = None) -> list:
    """One summary for all sent resumes, then one per angle and one per
    kind of role: sent, replies, interviews, median review minutes."""
    tagged = [r for r in _rows(paths) if r["sent"]]
    summaries = [_summary("all", tagged)]
    for field in ("angle", "kind"):
        groups: dict = {}
        for row in tagged:
            groups.setdefault(row["sent"].get(field) or "untagged", []).append(row)
        for value in sorted(groups):
            summaries.append(_summary(f"{field}: {value}", groups[value]))
    return summaries
