"""
claims_ledger.py — One list of topics and phrases this candidate must never
claim, shared by every step that writes or judges resume text: the builder
prompt, the static prefix the critique/apply/audit calls read, and
validate_resume's soft check. Lives in profile.yml's claims_ledger: section.

Exists because the ban list used to reach only the final regex rewrite
(auto_fix_banned_claims): the critique never saw it, so it recommended
"customer health scoring" for a lifecycle JD and protected the sentence
as a distinctive moment. A ban the model never reads can't be followed.
"""

import re

import profile_paths

_SECTIONS = (("SUMMARY_TEXT", "Summary"), ("WHY_TEXT", "Why"))


def load(profile_data: dict | None = None) -> dict:
    """Returns {"topics": [(name, regex, instead)], "phrases": [(text, regex)]}.
    Malformed entries are skipped, not fatal -- a typo in profile.yml must
    not stop a build."""
    if profile_data is None:
        try:
            profile_data = profile_paths.profile_yaml()
        except Exception:
            profile_data = {}
    raw = (profile_data or {}).get("claims_ledger") or {}
    topics, phrases = [], []
    for entry in raw.get("banned_topics") or []:
        try:
            topics.append(
                (
                    entry["name"],
                    re.compile(entry["pattern"], re.I),
                    entry.get("instead", ""),
                )
            )
        except (KeyError, TypeError, re.error):
            continue
    for entry in raw.get("banned_phrases") or []:
        try:
            phrases.append((entry["text"], re.compile(entry["pattern"], re.I)))
        except (KeyError, TypeError, re.error):
            continue
    notes = [str(n) for n in raw.get("notes") or [] if n]
    anchors = {k: str(v) for k, v in (raw.get("anchors") or {}).items() if v}
    return {"topics": topics, "phrases": phrases, "notes": notes, "anchors": anchors}


def prompt_block(ledger: dict) -> str:
    """The "never claim" block every prompt gets. Empty when no ledger."""
    if not ledger["topics"] and not ledger["phrases"]:
        return ""
    lines = [
        "=== CLAIMS LEDGER (never claim these, even when the JD asks for them) ===",
        "The candidate has no evidence for the topics below. Do not write them into "
        "any section, do not recommend adding them, and do not treat a sentence "
        "containing them as a strength. When the JD asks for one, use the honest "
        "substitute or leave the gap.",
    ]
    for name, _rx, instead in ledger["topics"]:
        lines.append(f"- {name}" + (f" -> instead: {instead}" if instead else ""))
    if ledger["phrases"]:
        lines.append(
            "Never use these phrases: "
            + ", ".join(f'"{t}"' for t, _ in ledger["phrases"])
        )
    lines.extend(ledger.get("notes") or [])
    return "\n".join(lines)


def find_in_text(text: str, ledger: dict) -> list[tuple[str, str]]:
    """(matched text, what to use instead) for every ledger hit in `text`."""
    hits = []
    for _name, rx, instead in ledger["topics"]:
        for m in rx.finditer(text or ""):
            hits.append((m.group(0), instead))
    for _text, rx in ledger["phrases"]:
        for m in rx.finditer(text or ""):
            hits.append((m.group(0), ""))
    return hits


def check_resume(resume_data: dict, ledger: dict | None = None) -> list[str]:
    """Soft violations ("Claims ledger: ...") for every hit in Summary, Why,
    EXPERIENCE bullets, and SKILLS -- each names the section, the exact
    text, and the substitute, so the retry loop knows what to change."""
    ledger = ledger if ledger is not None else load()
    if not ledger["topics"] and not ledger["phrases"]:
        return []
    places: list[tuple[str, str]] = [
        (label, resume_data.get(key) or "") for key, label in _SECTIONS
    ]
    for job in resume_data.get("EXPERIENCE") or []:
        for bullet in job.get("achievements") or []:
            places.append((f"{job.get('company', '?')} bullet", bullet))
    for item in _skills_items(resume_data.get("SKILLS")):
        places.append(("Skills", item))
    violations = []
    for label, text in places:
        for matched, instead in find_in_text(text, ledger):
            fix = (
                f" Use {instead} instead, or remove the clause."
                if instead
                else " Reword or remove it."
            )
            violations.append(
                f"Claims ledger: {label} claims {matched!r}, which the candidate has no "
                f"evidence for: {_snippet(text)!r}.{fix}"
            )
    return violations


def anchor_for(ledger: dict, clerical: bool) -> str:
    """The strong, verified fact this build's track may offer the Summary."""
    return str(ledger["anchors"].get("clerical" if clerical else "sales_marketing", ""))


def anchor_block(anchor: str) -> str:
    """Offers the fact; never requires it. It used to be mandatory, with code
    inserting it when the model left it out. That put "First outbound hire to
    generate $1M+" on copywriting resumes, and repeated a number already in a
    bullet: the cause of all 8 validator failures in the 2026-12-20 gate."""
    if not anchor:
        return ""
    return (
        "=== OPTIONAL SUMMARY FACT ===\n"
        "This verified fact is available for the Summary. Use it only if it is "
        "among the strongest proof for THIS job; when another fact suits the job "
        "better, leave it out. If you use it, keep its numbers intact and keep "
        "those numbers out of the bullets, since each figure may appear only "
        f"once: {anchor}"
    )


def drop_banned_skills(
    resume_data: dict, ledger: dict | None = None
) -> tuple[dict, list[str]]:
    """Removes each ledger hit from the SKILLS lines, returning (resume_data,
    removed items). A skill is a list entry, so unlike a sentence it can be
    taken out without a model call. Later steps top SKILLS up from the JD's
    own keywords, which is how "Upselling" shipped twice on 2026-12-20."""
    ledger = ledger if ledger is not None else load()
    skills = resume_data.get("SKILLS")
    if not isinstance(skills, list):
        return resume_data, []
    removed: list[str] = []
    kept_lines: list = []
    for line in skills:
        if not isinstance(line, str) or not find_in_text(line, ledger):
            kept_lines.append(line)
            continue
        header, items = _split_skills_line(line)
        kept: list[str] = []
        for item in items:
            (removed if find_in_text(item, ledger) else kept).append(item)
        if kept:
            kept_lines.append(header + ", ".join(kept))
    if not removed:
        return resume_data, []
    return {**resume_data, "SKILLS": kept_lines}, removed


def _split_skills_line(line: str) -> tuple[str, list[str]]:
    """("**Category:** ", [items]) for one SKILLS line."""
    m = re.match(r"^(\*\*.+?\*\*[:\-]?\s*)(.*)$", line)
    header, rest = m.groups() if m else ("", line)
    return header, [p.strip() for p in re.split(r"[,;|]", rest) if p.strip()]


def unsupported_asks(jd_text: str, ledger: dict) -> list[tuple[str, str]]:
    """(topic, substitute) for each ledger topic this JD asks for."""
    return [
        (name, instead)
        for name, rx, instead in ledger["topics"]
        if rx.search(jd_text or "")
    ]


def asks_block(asks: list[tuple[str, str]]) -> str:
    """Names this JD's specific gaps -- a model told "this JD wants renewals;
    say retention campaigns" follows it far more often than a general ban."""
    if not asks:
        return ""
    lines = ["=== THIS JD ASKS FOR THINGS THE CANDIDATE HAS NO EVIDENCE FOR ==="]
    for name, instead in asks:
        lines.append(
            f"- {name}"
            + (
                f": use {instead} instead, or leave the gap"
                if instead
                else ": leave the gap"
            )
        )
    return "\n".join(lines)


def filter_texts(
    texts: list[str], ledger: dict | None = None
) -> tuple[list[str], list[str]]:
    """Splits texts into (clean, dropped) -- used for critique
    recommendations and protected distinctive moments."""
    ledger = ledger if ledger is not None else load()
    clean: list[str] = []
    dropped: list[str] = []
    for t in texts or []:
        (dropped if find_in_text(str(t), ledger) else clean).append(t)
    return clean, dropped


def _skills_items(skills) -> list[str]:
    if isinstance(skills, str):
        return [skills]
    items: list[str] = []
    for entry in skills or []:
        if isinstance(entry, dict):
            items.extend(str(v) for v in entry.values())
        else:
            items.append(str(entry))
    return items


def _snippet(text: str, limit: int = 160) -> str:
    text = re.sub(r"<[^>]+>", "", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"
