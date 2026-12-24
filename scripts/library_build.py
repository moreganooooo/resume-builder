"""
library_build.py — Builds one resume from the approved story library.

A model ranks approved lines (story_picker.py) and writes the text around them:
tagline, Summary, Skills order and Why. Bullets, job titles and dates come from
files and are never written or edited here. The old path in orchestrator.py
stays the default until this one wins a blind test.

Reuses the engine's keyword, research, rendering and checking steps, so both
paths are held to the same rules.
"""

import datetime
import json
import os
import re

import cli_art
import jd_manager
import normalize_resume
import orchestrator as orc
import profile_paths
import situational_roles
import skills_menu
import story_library
import story_picker
import theme
import validate_resume
from gemini_client import GeminiClient
from render_html import render_html

WRITE_TRIES = 3
TEXT_FIELDS = ("TAGLINE", "SUMMARY_TEXT", "SKILLS", "WHY_TEXT")
_UNVERIFIED_RE = re.compile(r"Hallucinated skill or tool detected: '([^']+)'")
_NUMBER_WORDS = {
    w: n
    for n, w in enumerate(
        "one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split(),
        1,
    )
}
_YEARS_RE = re.compile(
    rf"\b(\d+|{'|'.join(_NUMBER_WORDS)}|several|many|decades?)(\+)?[ -]?"
    r"(?:plus )?(?:years?|of experience)\b",
    re.I,
)
_PDF_SCRIPT = os.path.join(orc.SCRIPT_DIR, "generate-pdf.mjs")


def build(
    engine, jd_path: str, output_filename: str | None = None, job_key=None
) -> dict | None:
    """Returns the finished resume data, or {} when it was kept as a draft."""
    job_key = job_key or jd_manager.compute_job_key(jd_path)
    jd_text = jd_manager.read_jd_text(jd_path)
    job = orc._parse_jd_data(jd_text) or {}
    job.setdefault("description", jd_text)
    engine._clerical_swap = situational_roles.detect_clerical_swap(
        str(job.get("job_title") or "")
    )

    _step("Reading the job")
    checkpoint: dict = {}
    keywords = engine._extract_jd_keywords_step(
        checkpoint=checkpoint,
        interactive=False,
        jd_text=jd_text,
        job_key=job_key,
        jd_path=jd_path,
    )
    if keywords is orc._ABORT_BUILD:
        return None
    research = _research(engine, jd_path, jd_text, job)

    _step("Choosing approved lines")
    stories = story_library.load()
    problems = story_library.problems(stories)
    if problems:
        raise story_library.LibraryError(
            f"{len(problems)} problem(s); run `resume library --check`: {problems[0]}"
        )
    inputs = engine._prepare_build_inputs()
    p_yaml, edu_props, edu_required = inputs[0], inputs[2], inputs[3]
    style_rules = inputs[8]
    roles = story_picker.roles_for(job, p_yaml)
    story_picker.choose(story_picker.rank(job, roles, stories), roles, stories)

    def check(data: dict) -> list[str]:
        return validate_resume.validate(
            data,
            style_rules,
            orc._required_role_roster(p_yaml),
            orc._required_role_bullet_minimums(p_yaml),
            role_bullet_maximums=orc._required_role_bullet_maximums(p_yaml),
        )

    _step("Writing the tagline, Summary, Skills and Why")
    titles, spans = story_library.load_titles(), _spans(roles)
    system, contents = _prompt(engine, job, keywords, research, roles, stories, titles)
    schema = _schema(edu_props, edu_required, titles, roles)
    data: dict = {}
    issues: list[str] = []  # what is still wrong with `data`, the best draft
    for attempt in range(WRITE_TRIES):
        ask = contents
        if data:
            draft = {k: data.get(k) for k in TEXT_FIELDS}
            ask += (
                f"\n\n=== YOUR LAST DRAFT ===\n{json.dumps(draft, ensure_ascii=False)}"
                "\n\n=== FIX THESE, KEEP THE REST ===\n- " + "\n- ".join(issues)
            )
        text, _usage = GeminiClient.generate(
            orc.BUILDER_MODEL,
            system,
            ask,
            response_schema=schema,
            temperature=0.3 * attempt,
        )
        written = GeminiClient.parse_json(text)
        if not written.get("SUMMARY_TEXT"):
            continue
        draft = _assemble(written, roles, titles, job, bool(research))
        draft = _drop_unverified(draft, check(draft))
        draft = _fill_skills(engine, draft, keywords, style_rules)
        found = year_problems(draft, spans) + _text_issues(check(draft), roles)
        # A blocking problem outweighs any number of small ones.
        if not data or _weight(found) < _weight(issues):
            data, issues = draft, found
        if not issues:
            break
        cli_art.print_literal(f"  Draft {attempt + 1}: {len(found)} thing(s) to fix.")
        for issue in found:
            cli_art.detail(f"    - {issue}")
    if not data:
        cli_art.print_literal("  The model returned no usable text.")
        return {}

    _step("Laying out the page")
    data["_build_meta"] = {
        "jd_path": jd_path,
        "job_key": job_key,
        "built_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "built_from": "library",
    }
    output_filename = (
        output_filename or f"{orc._build_output_stem(jd_path)}_Resume.json"
    )
    final = _paths(engine, output_filename)
    drafts = {kind: orc._draft_path(p) for kind, p in final.items()}
    for path in drafts.values():
        os.makedirs(os.path.dirname(path), exist_ok=True)
    pages = _fit(engine, data, roles, p_yaml, drafts)
    if pages is None:
        return {}

    if not engine._validate_rendered_outputs(
        docx_out=drafts["docx"],
        jd_keywords=keywords,
        max_trim_attempts=0,
        output_path=drafts["json"],
        page_count=pages,
        pdf_out=drafts["pdf"],
        resume_data=data,
    ):
        return {}
    blocking = (
        orc.blocking_violations(check(data))
        + strays(data, stories, titles)
        + year_problems(data, spans)
    )
    if blocking:
        engine._report_blocked_draft(blocking, checkpoint, job_key, drafts["pdf"])
        return {}
    engine._report_keyword_coverage(
        jd_keywords=keywords, jd_path=jd_path, resume_data=data
    )
    orc._promote_drafts(final)
    cli_art.console.print(
        f"  {theme.colorize_icon('success')} Pipeline complete! PDF → {final['pdf']}",
        soft_wrap=True,
    )
    jd_manager.delete_checkpoint(job_key)
    data["_output_paths"], data["_page_count"] = final, pages
    os.environ["RESUME_BUILDER_LAST_PDF"] = final["pdf"]
    return data


def _step(title: str) -> None:
    cli_art.console.rule(title, style="dim", align="left")


def _research(engine, jd_path, jd_text, job) -> dict | None:
    if orc._is_staffing_company(str(job.get("company_name") or "")):
        return None
    research = jd_manager.read_research(jd_path)
    if not research:
        research = engine.research_company(job, jd_text)
        if research:
            jd_manager.save_research(jd_path, research)
    return research


def years_at(period: str) -> int:
    """Whole years covered by "08/2016 – 08/2024"; 0 when under a year or when
    the period isn't one start and one end."""
    months = [int(y) * 12 + int(m) for m, y in re.findall(r"(\d\d)/(\d{4})", period)]
    return (months[1] - months[0]) // 12 if len(months) == 2 else 0


def _spans(roles) -> dict[str, int]:
    meta = profile_paths.fixed_content_module().COMPANY_META
    spans = {r.name: years_at(meta.get(r.name, {}).get("period", "")) for r in roles}
    return {name: n for name, n in spans.items() if n}


def _years(roles) -> str:
    rows = [f"- {k}: {n} year{'s' * (n > 1)}" for k, n in _spans(roles).items()]
    return "\n".join(rows) or "- none"


def year_problems(data: dict, spans: dict[str, int]) -> list[str]:
    """Year counts that don't sit in a sentence naming the employer they belong
    to. "I spent 8 years on phones and filing" is false when the eight years
    were in sales, and no other check would notice."""
    found = []
    for field in ("TAGLINE", "SUMMARY_TEXT", "WHY_TEXT"):
        text = re.sub(r"<[^>]+>", " ", str(data.get(field) or ""))
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            for m in _YEARS_RE.finditer(sentence):
                said = m[1].lower()
                n = int(said) if said.isdigit() else _NUMBER_WORDS.get(said, 0)
                if m[2] or not any(
                    n == span and name.split()[0].lower() in sentence.lower()
                    for name, span in spans.items()
                ):
                    found.append(
                        f"{field}: '{m[0]}' must be true of an employer named in "
                        f"the same sentence, or go: {sentence.strip()!r}"
                    )
    return found


def _facts(roles, stories) -> str:
    """What the text may draw on: every story from the listed roles, with its
    limits, so the Summary can use one the bullets don't."""
    names = {r.name for r in roles}
    rows = []
    for s in stories:
        if s.employer in names:
            row = f"- [{s.employer}] {s.facts}"
            rows.append(f"{row} NOTE: {s.limits}" if s.limits else row)
    return "\n".join(rows)


def _prompt(engine, job, keywords, research, roles, stories, titles) -> tuple[str, str]:
    verified = [
        name
        for t in (skills_menu._load_verified_tools() or {}).get("tools", [])
        if (name := (t.get("name") or "").strip())
    ]
    try:
        with open(
            os.path.join(engine.kb_dir, "voice-favorites.md"), encoding="utf-8"
        ) as f:
            voice = f.read()
    except OSError:
        voice = ""
    ledger = orc.claims_ledger.load()
    system = "\n\n".join(
        part
        for part in (
            engine.load_prompt("library_frame.md"),
            orc.claims_ledger.prompt_block(ledger),
            f"=== VOICE ===\n{voice}" if voice else "",
            f"=== YEARS ===\n{_years(roles)}",
            f"=== FACTS ===\n{_facts(roles, stories)}",
            f"=== VERIFIED SKILLS ===\n{', '.join(verified)}",
        )
        if part
    )
    bullets = "\n".join(f"- [{r.name}] {p.line.text}" for r in roles for p in r.picks)
    options = "\n".join(
        f"- {field} is the title for {employer}: {' / '.join(choices)}"
        for field, (employer, choices) in _title_fields(titles, roles).items()
    )
    contents = (
        f"=== JOB DESCRIPTION: {job.get('job_title')} at {job.get('company_name')} ===\n"
        f"{job['description']}\n=== END JOB DESCRIPTION ==="
        + (orc.format_company_research_block(research) if research else "")
        + "\n\n=== JOB'S VERIFIED SKILLS ===\n"
        + "\n".join(orc.verified_jd_skills(keywords, verified))
        + f"\n\n=== JOB TITLE CHOICES ===\n{options or 'none'}"
        + f"\n\n=== FINISHED BULLETS ===\n{bullets}"
    )
    return system, contents


def _schema(edu_props, edu_required, titles, roles) -> dict:
    text = {"type": "string"}
    props: dict = {
        "TAGLINE": text,
        "SUMMARY_TEXT": text,
        "SKILLS": {"type": "array", "items": text},
        "WHY_TEXT": text,
        **edu_props,
    }
    choices = _title_fields(titles, roles)
    for field, (_employer, options) in choices.items():
        props[field] = {"type": "string", "enum": options}
    required = ["TAGLINE", "SUMMARY_TEXT", "SKILLS", "WHY_TEXT"]
    return {
        "type": "object",
        "properties": props,
        "required": required + list(edu_required) + list(choices),
    }


def _title_fields(titles, roles) -> dict[str, tuple[str, list[str]]]:
    """{schema field: (employer, options)} for the roles that have a choice."""
    return {
        f"TITLE_{n}": (r.name, titles[r.name])
        for n, r in enumerate(roles, 1)
        if len(titles.get(r.name) or []) > 1
    }


def _assemble(written, roles, titles, job, with_why: bool) -> dict:
    chosen = {}
    for field, (employer, options) in _title_fields(titles, roles).items():
        chosen[employer] = (
            written.get(field) if written.get(field) in options else options[0]
        )
    data = {k: v for k, v in written.items() if not k.startswith("TITLE_")}
    jobs = []
    for entry in story_picker.experience(roles):
        name = entry["company"]
        if not titles.get(name):
            raise story_library.LibraryError(f"titles: nothing listed for {name}")
        jobs.append(
            {**entry, "title": chosen.get(name, titles[name][0]), "career_note": ""}
        )
    data["EXPERIENCE"] = jobs
    company = str(job.get("company_name") or "").strip()
    if with_why and company and data.get("WHY_TEXT"):
        data["SECTION_WHY"] = f"Why {company}?"
    else:
        data["SECTION_WHY"] = data["WHY_TEXT"] = ""
    return normalize_resume.normalize(data)


def _fill_skills(engine, data, keywords, style_rules) -> dict:
    """The deterministic Skills steps the old path uses. They only touch
    SKILLS, and strays() would catch it if one ever touched a bullet."""
    verified = [
        (t.get("name") or "").strip()
        for t in (skills_menu._load_verified_tools() or {}).get("tools", [])
    ]
    try:
        with open(os.path.join(engine.kb_dir, "cv.md"), encoding="utf-8") as f:
            cv = f.read()
    except OSError:
        cv = ""
    if cv and verified:
        data, _ = orc._top_up_verified_skills(data, keywords, style_rules, cv, verified)
    data, _ = orc._add_jd_phrase_aliases(data, keywords, style_rules)
    if cv:
        data, _ = orc._fill_thin_skill_categories(data, style_rules, cv, keywords)
    data, _ = orc.claims_ledger.drop_banned_skills(data)
    return dict(data)


def _weight(issues: list[str]) -> tuple[int, int]:
    return len(orc.blocking_violations(issues)), len(issues)


def _drop_unverified(data: dict, violations: list[str]) -> dict:
    """Takes out every skill the validator can't find in the verified list."""
    bad = {m[1] for v in violations if (m := _UNVERIFIED_RE.search(v))}
    if not bad:
        return data
    rows = []
    for row in data["SKILLS"]:
        label, _, items = row.partition(":** ")
        kept = [i for i in items.split(", ") if i not in bad]
        if kept:
            rows.append(f"{label}:** {', '.join(kept)}")
    return {**data, "SKILLS": rows}


def _text_issues(violations: list[str], roles) -> list[str]:
    """Problems the writer can fix. One about an approved line alone can't be:
    that line is final, and was measured in the real template. One that also
    names the Summary (a number used in both) is the Summary's to fix."""
    lines = [story_library.plain(p.line.text)[:40] for r in roles for p in r.picks]
    return [
        v
        for v in violations
        if "Summary" in v or not any(ln in story_library.plain(v) for ln in lines)
    ]


def _paths(engine, output_filename: str) -> dict[str, str]:
    stem = output_filename.removesuffix(".json").removesuffix("_Resume")
    return {
        "json": os.path.join(engine.output_json_dir, output_filename),
        "html": os.path.join(engine.output_html_dir, f"{stem}_Resume.html"),
        "pdf": os.path.join(engine.output_pdf_dir, f"{stem}_Resume.pdf"),
        "docx": os.path.join(engine.output_docx_dir, f"{stem}_Resume.docx"),
    }


def _fit(engine, data, roles, p_yaml, drafts) -> int | None:
    """Renders, and drops the least useful bullets until it is two pages with
    the must-fit roles on page 1. The Why goes only when no bullet is left to
    give. Changes `data` and `roles` in place; returns the page count."""
    trim_first = {str(p_yaml.get("page1_overflow_trim_role") or "")}
    while True:
        render_html(data, drafts["html"])
        rendered = engine._run_pdf_render(
            html_out=drafts["html"], pdf_out=drafts["pdf"], pdf_script=_PDF_SCRIPT
        )
        if rendered is None:
            return None
        pages = int(rendered[0])
        if pages > 2:
            dropped = story_picker.drop_one(roles)
        elif orc._page1_overflow_roles(drafts["pdf"], p_yaml):
            dropped = story_picker.drop_one(roles, among=trim_first)
            if not dropped:
                return pages
        else:
            return pages
        if dropped:
            cli_art.print_literal(f"  Dropped to fit: {dropped}")
            for entry, role in zip(data["EXPERIENCE"], roles):
                entry["achievements"] = [p.line.text for p in role.picks]
        elif data.get("WHY_TEXT"):
            cli_art.print_literal("  Dropped the Why section to fit two pages.")
            data["SECTION_WHY"] = data["WHY_TEXT"] = ""
        else:
            return pages


def strays(data: dict, stories, titles) -> list[str]:
    """Any bullet or job title that isn't word for word from the library."""
    approved = {ln.text for s in stories for ln in s.usable()}
    allowed = {t for options in titles.values() for t in options}
    found = []
    for job in data.get("EXPERIENCE") or []:
        for text in job.get("achievements") or []:
            if text not in approved:
                found.append(f"Bullet isn't in the library: {text!r}")
        title = str(job.get("title") or "")
        if title not in allowed and title.rpartition(" (")[0] not in allowed:
            found.append(f"Job title isn't in the library: {title!r}")
    return found
