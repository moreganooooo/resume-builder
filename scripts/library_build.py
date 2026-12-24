"""
library_build.py — Builds one resume from the approved story library.

A model ranks approved lines (story_picker.py) and writes the text around them:
tagline, Summary, Skills order and Why. Bullets, job titles and dates come from
files and are never written or edited here. The old path in orchestrator.py
stays the default until this one wins a blind test.

No model is needed to finish: what the models leave out is filled from approved
text (approved_frame.py), and the resume is marked basic and says why.

Reuses the engine's keyword, research, rendering and checking steps, so both
paths are held to the same rules.
"""

import datetime
import json
import os
import re
from typing import Any

import approved_frame
import cited_text
import cli_art
import company_facts
import jd_manager
import normalize_resume
import orchestrator as orc
import paste_writer
import profile_paths
import situational_roles
import skills_menu
import story_library
import story_picker
import theme
import validate_resume
import yaml
from gemini_client import (
    FULL_SIZE_MODELS,
    GeminiClient,
    SustainedFailureError,
    ask_by_hand,
    by_hand,
    generate_first_free,
    without_ai,
)
from render_html import render_html

BACKUP_WRITER = "gemini-3.5-flash-lite"  # when no full-size model is free
WRITE_TRIES = 5  # each after the first only redoes the sentences that failed
# The parts written sentence by sentence, each with the sources it rests on.
PARTS = ("SUMMARY", "WHY_FIRST", "WHY_SECOND")
PASTE_TRIES = 2  # by hand, each one is work for a person
MIN_SUMMARY = 3  # sentences; a shorter one is kept as a draft
EXAMPLES = 4
_UNVERIFIED_RE = re.compile(r"Hallucinated skill or tool detected: '([^']+)'")
_PDF_SCRIPT = os.path.join(orc.SCRIPT_DIR, "generate-pdf.mjs")


def build(
    engine,
    jd_path: str,
    output_filename: str | None = None,
    job_key=None,
    ai: bool = True,
    paste: bool = False,
) -> dict | None:
    """Returns the finished resume data, or {} when it was kept as a draft.
    ai=False builds from approved text alone and asks no model anything.
    paste=True has the person carry the writing to a chat app and back."""
    with without_ai(not ai), by_hand(paste_writer.ask if paste else None):
        return _build(engine, jd_path, output_filename, job_key, ai, paste)


def _build(engine, jd_path, output_filename, job_key, ai, paste) -> dict | None:
    job_key = job_key or jd_manager.compute_job_key(jd_path)
    jd_text = jd_manager.read_jd_text(jd_path)
    job = orc._parse_jd_data(jd_text) or {}
    job.setdefault("description", jd_text)
    engine._clerical_swap = situational_roles.detect_clerical_swap(
        str(job.get("job_title") or "")
    )

    _step("Reading the job")
    checkpoint: dict = {}
    gaps: list[str] = []  # what no model did, in words for the candidate
    keywords = _keywords(engine, checkpoint, job, jd_text, job_key, jd_path, ai)
    if keywords is orc._ABORT_BUILD:
        return None
    facts = _company_facts(job, job["description"]) if ai else []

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
    try:
        ranked = story_picker.rank(job, roles, stories)
    except (story_picker.PickError, SustainedFailureError, ValueError):
        ranked = approved_frame.rank_lines(job, roles, stories)
        gaps.append("Your bullets were picked by matching words with the posting.")
    story_picker.choose(ranked, roles, stories)

    extra_skills = set(story_library.load_skills())

    def check(data: dict) -> list[str]:
        found = validate_resume.validate(
            data,
            style_rules,
            orc._required_role_roster(p_yaml),
            orc._required_role_bullet_minimums(p_yaml),
            role_bullet_maximums=orc._required_role_bullet_maximums(p_yaml),
        )
        return [
            v
            for v in found
            if not ((m := _UNVERIFIED_RE.search(v)) and m[1] in extra_skills)
        ]

    _step("Writing the tagline, Summary, Skills and Why")
    titles, spans = story_library.load_titles(), _spans(roles)
    sources, always = _sources(roles, stories, facts), _always(roles, job)
    system, contents = _prompt(engine, job, keywords, sources, roles, titles)
    schema = _schema(edu_props, edu_required, titles, roles)
    data: dict = {}
    issues: list[str] = []  # what is still wrong with `data`, the best draft
    failed: dict[str, str] = {}  # sentences already caught, so none slips by later
    kept: Slots = {part: {} for part in PARTS}  # sentences that need no more work
    bullets = story_picker.experience(roles)
    about = {a.id for a in story_library.load_about()}
    readers = cited_text.READERS
    ask = contents

    def dress(written: dict, kept: Slots) -> dict:
        flat = {
            part: [s for _, slot in sorted(kept[part].items()) for s in slot]
            for part in PARTS
        }
        draft = _assemble(written, flat, roles, titles, job)
        draft = _drop_unverified(_tidy_skills(draft), check(draft))
        draft = _fill_skills(engine, draft, keywords, style_rules)
        # The step above can add a posting's phrase that the rules forbid.
        return _drop_unverified(draft, check(draft))

    written: dict = {}
    for attempt in range(PASTE_TRIES if paste else WRITE_TRIES):
        options: dict[str, Any] = {
            "response_schema": schema,
            "temperature": 0.3 * attempt,
        }
        answer = _write(system, ask, options)
        if answer is None:
            break  # no writer is free, and each more try can take minutes
        if not answer.get("SUMMARY"):
            continue
        try:
            said, wrong, read_by = _fact_check(
                answer,
                sources,
                spans,
                always,
                failed,
                kept,
                str(job.get("job_title") or ""),
            )
        except (cited_text.JudgeError, SustainedFailureError):
            break  # unchecked sentences are never used
        written = answer
        readers = min(readers, read_by)
        kept = _merge(kept, said, wrong, bullets, about)
        # A sentence that failed is left out, so a draft is only ever short,
        # never false.
        draft = dress(written, kept)
        found = [
            f"{part}, sentence {slot + 1}: {problem}"
            for (part, slot), problems in wrong.items()
            if slot not in kept[part]
            for problem in problems
        ] + _text_issues(check(draft), roles)
        if not data or _weight(draft, found) < _weight(data, issues):
            data, issues = draft, found
        if not found:
            break
        cli_art.print_literal(f"  Draft {attempt + 1}: {len(found)} thing(s) to fix.")
        for issue in found:
            cli_art.detail(f"    - {issue}")
        ask = (
            f"{contents}\n\n=== YOUR LAST DRAFT ===\n"
            + json.dumps(_last_draft(written, kept), ensure_ascii=False)
            + "\n\nReturn every sentence marked finished word for word, in the "
            "same place, with the same sources. For each problem below, cut the "
            "words nothing backs, or name the id that does back them."
            "\n\n=== FIX THESE ===\n- " + "\n- ".join(found)
        )

    def blocks(draft: dict) -> list[str]:
        return orc.blocking_violations(check(draft)) + _too_short(draft["_said"])

    level, ready = "full", bool(data) and not blocks(data)
    if not ready or 0 not in kept["SUMMARY"]:
        for draft, lean, gap in _from_approved(
            job,
            bool(engine._clerical_swap),
            written,
            kept,
            sources,
            spans,
            bullets,
            style_rules.get("tagline", {}).get("max_chars", 56),
        ):
            if ready and lean == "basic":
                break  # what the writer finished is better than this
            filled = dress(*draft)
            if not blocks(filled):
                data, level = filled, lean
                gaps.append(gap)
                break
    if not data:
        cli_art.print_literal(
            "  No model answered, and your approved text couldn't fill the gap."
        )
        return {}
    if readers < cited_text.READERS:
        cli_art.print_literal(
            "  Only one of two fact checkers was free, so read the Summary and Why "
            "closely before sending."
        )

    _step("Laying out the page")
    data["_build_meta"] = {
        "jd_path": jd_path,
        "job_key": job_key,
        "built_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "built_from": "library",
        "level": level,
        "gaps": gaps,
        # Where each sentence came from, for whoever approves the resume.
        "said": data.pop("_said"),
        "fact_check_readers": readers,
        "company_facts": [{"quote": f.quote, "url": f.url} for f in facts],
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
        + _too_short(data["_build_meta"]["said"])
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
    if level == "basic":
        cli_art.console.print(
            f"  {theme.colorize_icon('warning')} This is a basic version: true and "
            "complete, but less tailored to this job.",
            soft_wrap=True,
        )
        cli_art.print_literal(
            "    For a job you really want, build it again when the free models "
            "have room. The new one replaces this one."
        )
    for gap in gaps:
        cli_art.print_literal(f"    {gap}")
    jd_manager.delete_checkpoint(job_key)
    data["_output_paths"], data["_page_count"] = final, pages
    os.environ["RESUME_BUILDER_LAST_PDF"] = final["pdf"]
    return data


def _keywords(engine, checkpoint, job, jd_text, job_key, jd_path, ai):
    """The posting's keywords, from a model or a saved answer; otherwise the
    verified skills it names. A file that names none isn't a job posting."""
    if ai or jd_manager.read_extracted_keywords(jd_path):
        try:
            found = engine._extract_jd_keywords_step(
                checkpoint=checkpoint,
                interactive=False,
                jd_text=jd_text,
                job_key=job_key,
                jd_path=jd_path,
            )
        except SustainedFailureError:
            found = orc._ABORT_BUILD
        if found is not orc._ABORT_BUILD:
            return found
    named = approved_frame.keywords(job, _verified())
    if not named["hard_skills"]:
        return orc._ABORT_BUILD
    cli_art.print_literal(
        f"  Using the {len(named['hard_skills'])} of your skills this posting names."
    )
    return named


def _write(system: str, ask: str, options: dict) -> dict | None:
    """One draft from the best writer that is free, {} when it can't be read,
    or None when no writer answered."""
    text = ask_by_hand(system, ask, options["response_schema"])
    text = text or generate_first_free(FULL_SIZE_MODELS, system, ask, **options)
    try:
        if not text:
            text, _usage = GeminiClient.generate(BACKUP_WRITER, system, ask, **options)
        return GeminiClient.parse_json(text) if text else None
    except SustainedFailureError:
        return None
    except ValueError:
        return {}


def _from_approved(job, office, written, kept, sources, spans, bullets, tagline_limit):
    """((writer's answer, sentences), level, what to tell the candidate) for
    drafts that lean more and more on approved text. "filled" is the writer's
    draft with approved sentences in its gaps; "basic" has no new writing."""
    frames = story_library.load_frames()
    if not frames:
        return
    frames = approved_frame.nearest(job, frames, office)
    title = approved_frame.own_title(job)

    def fits(why: list[cited_text.Sentence]):
        why_text = " ".join(s.text for s in why)

        def check(s: cited_text.Sentence) -> bool:
            return not (
                cited_text.code_problem(s, sources, spans)
                or _repeats("SUMMARY", s, bullets)
                or validate_resume._check_cross_section_redundancy(
                    {"SUMMARY_TEXT": s.text, "WHY_TEXT": why_text}
                )
            )

        return check

    if written:
        why = [s for part in PARTS[1:] for slot in kept[part].values() for s in slot]
        have = sum(map(len, kept["SUMMARY"].values()))
        summary = approved_frame.summary(
            kept["SUMMARY"], frames, MIN_SUMMARY, fits(why), title
        )
        if added := sum(map(len, summary.values())) - have:
            yield (written, {**kept, "SUMMARY": summary}), "filled", (
                f"Approved before, not new: {added} of the Summary's sentences."
            )
    summary = approved_frame.summary({}, frames, MIN_SUMMARY, fits([]), title)
    yield (
        approved_frame.written(job, frames[0], tagline_limit),
        {**{part: {} for part in PARTS}, "SUMMARY": summary},
    ), "basic", (
        "The tagline, Summary and Skills come from resumes you approved before, "
        "and there is no Why section."
    )


def frame_problems(stories: list[story_library.Story]) -> list[str]:
    """What should stop an approved Summary sentence from being used."""
    sources = {s.id: _story_text(s) for s in [*stories, *story_library.load_about()]}
    meta = profile_paths.fixed_content_module().COMPANY_META
    spans = {name: years_at(m.get("period", "")) for name, m in meta.items()}
    spans = {name: n for name, n in spans.items() if n}
    return approved_frame.problems(story_library.load_frames(), sources, spans)


def _step(title: str) -> None:
    cli_art.console.rule(title, style="dim", align="left")


def _company_facts(job, jd_text) -> list[company_facts.Fact]:
    company = str(job.get("company_name") or "").strip()
    if not company or orc._is_staffing_company(company):
        return []
    website = str(job.get("company_website") or "")
    return company_facts.gather(company, website, jd_text)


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


def _story_text(s: story_library.Story) -> str:
    where = f"[{s.employer}] " if s.employer else ""
    return f"{where}{s.facts}" + (f" LIMIT: {s.limits}" if s.limits else "")


def _sources(roles, stories, facts) -> dict[str, str]:
    """{id: text} for everything a sentence may rest on: stories from the jobs
    this resume lists, things true of the candidate, and the company's quotes."""
    names = {r.name for r in roles}
    out = {s.id: _story_text(s) for s in stories if s.employer in names}
    out |= {s.id: _story_text(s) for s in story_library.load_about()}
    out |= {
        f"web-{n}": f'The company says: "{f.quote}"' for n, f in enumerate(facts, 1)
    }
    return out


def _always(roles, job) -> str:
    """What the fact checker may take as read in every sentence."""
    meta = profile_paths.fixed_content_module().COMPANY_META
    spans = _spans(roles)
    rows = [f"- The new job is {job.get('job_title')} at {job.get('company_name')}"]
    for role in roles:
        years = f", {spans[role.name]} year(s)" if role.name in spans else ""
        rows.append(f"- Worked at {role.name} ({meta[role.name]['period']}{years})")
    return "\n".join(rows)


def _examples(engine, company: str, clerical: bool) -> str:
    """The candidate's own approved Summaries and Whys, for voice."""
    try:
        with open(
            os.path.join(engine.kb_dir, "frame_examples.yml"), encoding="utf-8"
        ) as f:
            rows = yaml.safe_load(f) or []
    except OSError:
        return ""
    # Never the same employer's: the writer would copy it instead of writing.
    rows = [r for r in rows if r["company"].lower() != company.lower()]
    rows.sort(key=lambda r: (r["kind"] == "office") != clerical)
    return "\n\n".join(
        f"TAGLINE: {r['tagline']}\nSUMMARY: {r['summary']}\nWHY: {r['why']}"
        for r in rows[:EXAMPLES]
    )


def _verified() -> list[str]:
    tools = (skills_menu._load_verified_tools() or {}).get("tools", [])
    names = [(t.get("name") or "").strip() for t in tools]
    return story_library.load_skills() + [n for n in names if n]


def _prompt(engine, job, keywords, sources, roles, titles) -> tuple[str, str]:
    verified = _verified()
    company = str(job.get("company_name") or "")
    ledger = orc.claims_ledger.load()
    system = "\n\n".join(
        part
        for part in (
            engine.load_prompt("library_frame.md"),
            orc.claims_ledger.prompt_block(ledger),
            f"=== EXAMPLES ===\n{_examples(engine, company, engine._clerical_swap)}",
            f"=== YEARS ===\n{_years(roles)}",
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
        f"=== JOB DESCRIPTION: {job.get('job_title')} at {company} ===\n"
        f"{job['description']}\n=== END JOB DESCRIPTION ==="
        + "\n\n=== JOB'S VERIFIED SKILLS ===\n"
        + "\n".join(orc.verified_jd_skills(keywords, verified))
        + f"\n\n=== JOB TITLE CHOICES ===\n{options or 'none'}"
        + f"\n\n=== FINISHED BULLETS ===\n{bullets}"
        + "\n\n=== SOURCES ===\n"
        + "\n".join(f"{i}: {text}" for i, text in sources.items())
    )
    return system, contents


def _schema(edu_props, edu_required, titles, roles) -> dict:
    text = {"type": "string"}
    sentences = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "sources": {"type": "array", "items": text},
                "text": text,
            },
            "required": ["sources", "text"],
        },
    }
    props: dict = {
        "TAGLINE": text,
        **{name: sentences for name in PARTS},
        "SKILLS": {"type": "array", "items": text},
        **edu_props,
    }
    choices = _title_fields(titles, roles)
    for field, (_employer, options) in choices.items():
        props[field] = {"type": "string", "enum": options}
    return {
        "type": "object",
        "properties": props,
        "required": ["TAGLINE", *PARTS, "SKILLS", *edu_required, *choices],
    }


def _title_fields(titles, roles) -> dict[str, tuple[str, list[str]]]:
    """{schema field: (employer, options)} for the roles that have a choice."""
    return {
        f"TITLE_{n}": (r.name, titles[r.name])
        for n, r in enumerate(roles, 1)
        if len(titles.get(r.name) or []) > 1
    }


# {part: {place in the part: the sentences there}}. The writer is asked for one
# sentence a place, but sometimes puts two in it.
Slots = dict[str, dict[int, list[cited_text.Sentence]]]
Problems = dict[tuple[str, int], list[str]]


def _fact_check(
    written: dict,
    sources: dict,
    spans: dict,
    always: str,
    failed: dict[str, str],
    kept: Slots,
    title: str = "",
) -> tuple[Slots, Problems, int]:
    """(the sentences that hold up, what is wrong with the others, how many
    readers checked them). Adds what it catches to `failed`: a reader can pass
    today what it caught a minute ago. A sentence in `kept` isn't read again."""
    passed = {
        (s.text, tuple(s.sources))
        for part in kept.values()
        for slot in part.values()
        for s in slot
    }
    rows = [
        (part, slot, cited_text.Sentence(text, list(s["sources"])))
        for part in PARTS
        for slot, s in enumerate(written.get(part) or [])
        # The writer sometimes puts two sentences in one entry, and the checker
        # finds less wrong in a longer text.
        for text in cited_text.split(str(s.get("text") or ""))
    ]
    found = [
        failed.get(s.text) or cited_text.code_problem(s, sources, spans)
        for _, _, s in rows
    ]
    left = [
        i
        for i, problem in enumerate(found)
        if not problem and (rows[i][2].text, tuple(rows[i][2].sources)) not in passed
    ]
    verdicts: list[str] = []
    readers = cited_text.READERS
    if left:
        verdicts, readers = cited_text.read_twice(
            [rows[i][2] for i in left], sources, always, title
        )
    for i, verdict in zip(left, verdicts):
        if verdict:
            found[i] = f"isn't backed by its sources: {verdict}"
            failed[rows[i][2].text] = found[i]
    said: Slots = {part: {} for part in PARTS}
    wrong: Problems = {}
    for (part, slot, sentence), problem in zip(rows, found):
        if problem:
            wrong.setdefault((part, slot), []).append(f"{sentence.text!r} {problem}")
        else:
            said[part].setdefault(slot, []).append(sentence)
    return said, wrong, readers


def _merge(
    kept: Slots, said: Slots, wrong: Problems, bullets: list, about: set[str]
) -> Slots:
    """The finished sentences so far. A new one takes its place unless it repeats
    a bullet, which goes in `wrong`; an older one fills a place the new draft
    got wrong, unless the new draft now tells that story elsewhere. A Why
    sentence that repeats the Summary goes in `wrong` too: a finished sentence
    is never rewritten, so two that clash would block every later draft."""
    out: Slots = {}
    for part in PARTS:
        new = {}
        for slot, sentences in said[part].items():
            if repeats := [r for s in sentences for r in _repeats(part, s, bullets)]:
                wrong.setdefault((part, slot), []).extend(repeats)
            else:
                new[slot] = sentences
        told = {i for slot in new.values() for i in _stories(slot, about)}
        old = {
            slot: sentences
            for slot, sentences in kept[part].items()
            if slot not in new and not told & _stories(sentences, about)
        }
        out[part] = {**old, **new}
    summary = " ".join(s.text for slot in out["SUMMARY"].values() for s in slot)
    for part in PARTS[1:]:
        for slot, sentences in list(out[part].items()):
            text = " ".join(s.text for s in sentences)
            if repeats := validate_resume._check_cross_section_redundancy(
                {"SUMMARY_TEXT": summary, "WHY_TEXT": text}
            ):
                problem = f"{text!r} repeats the Summary: {repeats[0]}"
                wrong.setdefault((part, slot), []).append(problem)
                del out[part][slot]
    return out


def _stories(sentences: list[cited_text.Sentence], about: set[str]) -> set[str]:
    """The stories told, leaving out what may come up twice: facts about the
    candidate or the company, and hopes."""
    ids = {i for s in sentences for i in s.sources}
    return {i for i in ids - about - {cited_text.HOPE} if not i.startswith("web-")}


def _repeats(part: str, s: cited_text.Sentence, bullets: list) -> list[str]:
    """Where this sentence repeats a finished bullet's number or wording."""
    field = "SUMMARY_TEXT" if part == "SUMMARY" else "WHY_TEXT"
    data = {field: s.text, "EXPERIENCE": bullets}
    return [
        f"{s.text!r} repeats a finished bullet: {v}"
        for v in validate_resume._check_metric_uniqueness(data)
        + validate_resume._check_cross_section_redundancy(data)
        if "Summary" in v or "Why" in v
    ][:1]


def _last_draft(written: dict, kept: Slots) -> dict:
    """What the writer sees of its last draft, with finished sentences marked."""
    out = {k: written.get(k) for k in ("TAGLINE", "SKILLS")}
    for part in PARTS:
        rows = dict(enumerate(written.get(part) or []))
        for slot, sentences in kept[part].items():
            rows[slot] = {
                "sources": sentences[0].sources,
                "text": " ".join(s.text for s in sentences),
                "finished": True,
            }
        out[part] = [row for _, row in sorted(rows.items())]
    return out


def _assemble(written, said, roles, titles, job) -> dict:
    chosen = {}
    for field, (employer, options) in _title_fields(titles, roles).items():
        chosen[employer] = (
            written.get(field) if written.get(field) in options else options[0]
        )
    data = {k: v for k, v in written.items() if k not in PARTS and k[:6] != "TITLE_"}
    jobs = []
    for entry in story_picker.experience(roles):
        name = entry["company"]
        if not titles.get(name):
            raise story_library.LibraryError(f"titles: nothing listed for {name}")
        jobs.append(
            {**entry, "title": chosen.get(name, titles[name][0]), "career_note": ""}
        )
    data["EXPERIENCE"] = jobs
    summary = [s.text for s in said["SUMMARY"]]
    data["SUMMARY_TEXT"] = " ".join(
        [f"<strong>{summary[0]}</strong>", *summary[1:]] if summary else []
    )
    company = str(job.get("company_name") or "").strip()
    data["SECTION_WHY"] = data["WHY_TEXT"] = ""
    # A Why with no fact about the company in it could be sent to anyone.
    if company and any(
        i.startswith("web-")
        for part in PARTS[1:]
        for s in said[part]
        for i in s.sources
    ):
        data["SECTION_WHY"] = f"Why {company}?"
        data["WHY_TEXT"] = _why_html([[s.text for s in said[p]] for p in PARTS[1:]])
    data = normalize_resume.normalize(data)
    data["_said"] = [
        {"part": part, "text": s.text, "sources": s.sources}
        for part in PARTS
        for s in said[part]
    ]
    return data


def _why_html(paragraphs: list[list[str]]) -> str:
    """The first and last sentences are set in italics, as in the gold resumes."""
    paragraphs = [list(p) for p in paragraphs if p]
    if not paragraphs or sum(map(len, paragraphs)) < 2:
        return ""
    paragraphs[0][0] = f"<em>{paragraphs[0][0]}</em>"
    paragraphs[-1][-1] = f"<em>{paragraphs[-1][-1]}</em>"
    return "".join(f"<p>{' '.join(p)}</p>" for p in paragraphs)


def _too_short(said: list[dict]) -> list[str]:
    n = sum(s["part"] == "SUMMARY" for s in said)
    if n >= MIN_SUMMARY:
        return []
    return [f"Only {n} Summary sentence(s) passed the fact check"]


def _weight(data: dict, issues: list[str]) -> tuple[int, int, int]:
    """Lower is better: nothing blocking, then enough sentences, then few issues."""
    blocking = len(
        orc.blocking_violations(
            [i for i in issues if i[:7] != "SUMMARY" and i[:4] != "WHY_"]
        )
    )
    kept = len(data["_said"])
    return blocking, -kept, len(issues)


_SMALL_WORDS = {"and", "or", "of", "to", "for", "in", "on", "the", "with", "a"}
MAX_SKILLS_ROW = 105  # characters; longer rows wrap to a nearly empty line


def _tidy_skills(data: dict) -> dict:
    """Capitals, repeats and row length: things not worth asking a model to fix."""

    def cased(name: str) -> str:
        words = name.split()
        return " ".join(
            w.lower() if i and w.lower() in _SMALL_WORDS else (w[:1].upper() + w[1:])
            for i, w in enumerate(words)
        )

    seen: set[str] = set()
    rows = []
    for row in data["SKILLS"]:
        label, _, items = row.partition(":** ")
        kept: list[str] = []
        for item in map(cased, filter(None, map(str.strip, items.split(",")))):
            line = f"{label.lstrip('*')}: {', '.join([*kept, item])}"
            if item.lower() not in seen and len(line) <= MAX_SKILLS_ROW:
                kept.append(item)
                seen.add(item.lower())
        if kept:
            rows.append(f"{label}:** {', '.join(kept)}")
    return {**data, "SKILLS": rows}


def _drop_unverified(data: dict, violations: list[str]) -> dict:
    """Takes out every skill the validator can't find in the verified list, or
    says isn't one to claim."""
    bad = {m[1] for v in violations if (m := _UNVERIFIED_RE.search(v))}
    for dropped in validate_resume.skills_items_to_drop(data["SKILLS"]):
        bad |= set(dropped)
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


def _fill_skills(engine, data, keywords, style_rules) -> dict:
    """The deterministic Skills steps the old path uses. They only touch
    SKILLS, and strays() would catch it if one ever touched a bullet."""
    verified = _verified()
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
