"""
benchmark.py — Phase 0's fixed benchmark: build every benchmark JD several
times and score the results the same way every time, so a change is judged
on all eight JDs instead of the one resume that exposed a bug.

Layout (profile_paths.benchmark_dir(), synced, outside git):

    manifest.yml          the benchmark JDs: id, kind, jd file, gold file
    jds/<id>.json         frozen JD copies -- never built in place
    gold/                 reviewed gold resumes
    runs/<label>/<id>/run<N>/
        jd.json           this run's own copy (builds write cache keys
                          back into the JD file, so runs never share one)
        *_Resume.{json,html,pdf,docx}
        console.txt       the run's on-screen transcript
        result.json       ok / seconds / error
    runs/<label>/scores.csv

Builds call ResumeEngine.build_tailored_resume() directly, like
build_sample.py: no move to completed/, no tracker row. Each run's copy gets
a unique source_job_id so its checkpoint can't collide with another run's
or with the real pending JD's.
"""

import csv
import datetime
import html
import json
import os
import re
import shutil
import statistics
import time
import traceback

import claims_ledger
import cli_art
import jd_manager
import profile_paths
import story_library
import yaml

_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_WORD_RE = re.compile(r"[a-z][a-z'-]+")
# Words too common to say anything about where a bullet came from.
_STOPWORDS = frozenset(
    "a an and as at by for from in into of on or the to with across over "
    "through via per each their its this that than".split()
)
BANK_MATCH_THRESHOLD = 0.6

SCORE_FIELDS = [
    "jd",
    "run",
    "ok",
    "seconds",
    "pages",
    "fatal_violations",
    "soft_violations",
    "never_claim_hits",
    "pdf_text_issues",
    "rendered_widows",
    "keyword_coverage",
    "lines_with_numbers",
    "numbers_traced_share",
    "bullets",
    "bank_matched_share",
    "treering_bullets",
]


def manifest(profile: str | None = None) -> list[dict]:
    path = os.path.join(profile_paths.benchmark_dir(profile), "manifest.yml")
    with open(path, "r", encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("jds") or []


def label_dir(label: str) -> str:
    return os.path.join(profile_paths.benchmark_dir(), "runs", label)


def _run_dir(label: str, jd_id: str, n: int) -> str:
    return os.path.join(label_dir(label), jd_id, f"run{n}")


def _engine_for(out_dir: str):
    """A ResumeEngine whose every output lands in out_dir."""
    import orchestrator

    engine = orchestrator.ResumeEngine()
    for attr in (
        "output_json_dir",
        "output_html_dir",
        "output_pdf_dir",
        "output_docx_dir",
        "output_cl_json_dir",
        "output_cl_html_dir",
        "output_cl_pdf_dir",
        "output_cl_docx_dir",
    ):
        setattr(engine, attr, out_dir)
    return engine


def run_one(
    label: str, entry: dict, n: int, library: bool = False, ai: bool = True
) -> dict:
    """Builds one JD once into its run folder. Never raises: a failed build
    is a benchmark result, not a crash."""
    out_dir = _run_dir(label, entry["id"], n)
    os.makedirs(out_dir, exist_ok=True)
    src = os.path.join(profile_paths.benchmark_dir(), entry["jd"])
    jd_copy = os.path.join(out_dir, "jd.json")
    with open(src, "r", encoding="utf-8") as f:
        jd = json.load(f)
    jd["source_job_id"] = f"bench-{label}-{entry['id']}-run{n}"
    with open(jd_copy, "w", encoding="utf-8") as f:
        json.dump(jd, f, indent=2, ensure_ascii=False)

    job_key = jd_manager.compute_job_key(jd_copy)
    jd_manager.delete_checkpoint(job_key)
    cli_art.console.export_text(clear=True)  # drop any earlier transcript
    started = time.monotonic()
    result: dict = {"ok": False, "error": ""}
    try:
        engine = _engine_for(out_dir)
        if library:
            import library_build

            built = library_build.build(engine, jd_copy, job_key=job_key, ai=ai)
        else:
            built = engine.build_tailored_resume(
                jd_path=jd_copy, master_resume={}, job_key=job_key, interactive=False
            )
        result["ok"] = bool(built)
        if built and library:
            result["level"] = built["_build_meta"]["level"]
    except Exception:  # pylint: disable=broad-except
        result["error"] = traceback.format_exc()
    result["seconds"] = round(time.monotonic() - started, 1)
    result["finished"] = datetime.datetime.now().isoformat(timespec="seconds")
    jd_manager.delete_checkpoint(job_key)
    with open(os.path.join(out_dir, "console.txt"), "w", encoding="utf-8") as f:
        f.write(cli_art.console.export_text(clear=True))
    with open(os.path.join(out_dir, "result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    return result


def run(
    label: str,
    runs: int = 3,
    only: list[str] | None = None,
    library: bool = False,
    ai: bool = True,
) -> None:
    """Builds every benchmark JD `runs` times. Re-running skips any run
    folder that already has a result.json, so an interrupted batch resumes."""
    for entry in manifest():
        if only and entry["id"] not in only:
            continue
        for n in range(1, runs + 1):
            if os.path.exists(
                os.path.join(_run_dir(label, entry["id"], n), "result.json")
            ):
                continue
            cli_art.console.rule(f"Benchmark {label}: {entry['id']} run {n}/{runs}")
            res = run_one(label, entry, n, library, ai)
            print(
                f"[bench] {entry['id']} run{n}: "
                f"{res.get('level') or 'ok' if res['ok'] else 'FAILED'} "
                f"in {res['seconds']}s",
                flush=True,
            )


# --- scoring -----------------------------------------------------------


def _norm_number(raw: str) -> str:
    return raw.replace(",", "").rstrip(".")


def _source_corpus() -> tuple[set[str], list[set[str]]]:
    """(every number in a verified source, content-word sets of every bank
    bullet). Sources: verified-claims.csv, cv.md, verified_metrics.json and
    the audited bank -- what a line's numbers should be traceable to."""
    kb = profile_paths.kb_dir()
    texts = []
    for name in ("verified-claims.csv", "cv.md", "verified_metrics.json"):
        path = os.path.join(kb, name)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                texts.append(f.read())
    bank_words: list[set[str]] = []
    bank = os.path.join(kb, "bullet-bank-keepers-audited.csv")
    if os.path.exists(bank):
        with open(bank, "r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                bullet = row.get("Bullet Point") or ""
                texts.append(bullet)
                bank_words.append(_content_words(bullet))
    numbers = {_norm_number(n) for t in texts for n in _NUMBER_RE.findall(t)}
    return numbers, bank_words


def _content_words(text: str) -> set[str]:
    text = re.sub(r"<[^>]+>", " ", text or "").lower()
    return {w for w in _WORD_RE.findall(text) if w not in _STOPWORDS}


def _bank_match(bullet: str, bank_words: list[set[str]]) -> float:
    """Best share of the bullet's content words found in one bank bullet."""
    words = _content_words(bullet)
    if not words:
        return 0.0
    return max((len(words & b) / len(words) for b in bank_words), default=0.0)


def _lines(resume_data: dict) -> list[str]:
    lines = [resume_data.get("SUMMARY_TEXT") or "", resume_data.get("WHY_TEXT") or ""]
    for job in resume_data.get("EXPERIENCE") or []:
        lines.extend(job.get("achievements") or [])
    return [re.sub(r"<[^>]+>", " ", line) for line in lines if line]


def _pdf_pages(pdf_path: str) -> int:
    from pdfminer.high_level import extract_pages

    return sum(1 for _ in extract_pages(pdf_path))


def _find(out_dir: str, suffix: str) -> str | None:
    for name in sorted(os.listdir(out_dir)):
        if name.endswith(suffix):
            return os.path.join(out_dir, name)
    return None


def _load_rules() -> tuple[dict, dict]:
    """(style_rules.yaml, ats_match.yaml), the files the build validates with."""
    import orchestrator

    engine_dir = os.path.join(orchestrator.PROJECT_ROOT, "resume-engine")
    loaded = []
    for sub, name in (("rules", "style_rules.yaml"), ("scoring", "ats_match.yaml")):
        with open(os.path.join(engine_dir, sub, name), encoding="utf-8") as f:
            loaded.append(yaml.safe_load(f))
    return loaded[0], loaded[1]


def _validation_metrics(resume_data: dict, jd: dict) -> dict:
    """Rule violations the way the build counts them, with the build's own
    per-profile voice settings and clerical roster swap."""
    import orchestrator
    import situational_roles
    import validate_resume

    style_rules, _ = _load_rules()
    # The same swap the build applied: a clerical posting drops the
    # marketing roles from the roster on purpose, so scoring against the
    # unswapped roster would flag every clerical resume for missing them.
    p_yaml = situational_roles.apply_clerical_swap(
        profile_paths.profile_yaml(),
        situational_roles.detect_clerical_swap(str(jd.get("job_title") or "")),
    )
    voice = (p_yaml or {}).get("voice_preferences", {})
    style_rules["summary_first_person"] = bool(voice.get("summary_first_person"))
    style_rules["prose_advisory_words"] = list(voice.get("prose_advisory_words") or [])
    violations = validate_resume.validate(
        resume_data,
        style_rules,
        orchestrator._required_role_roster(p_yaml),
        orchestrator._required_role_bullet_minimums(p_yaml),
        role_bullet_maximums=orchestrator._required_role_bullet_maximums(p_yaml),
    )
    fatal, soft = orchestrator.partition_violations(violations)
    return {
        "fatal_violations": len(fatal),
        "soft_violations": len(soft),
        "never_claim_hits": len(claims_ledger.check_resume(resume_data)),
        "_violations": violations,
    }


def _trace_metrics(resume_data: dict, jd: dict, corpus) -> dict:
    """How much of the resume traces back to a source: lines whose every
    number appears in a verified source or the JD, and bullets taken nearly
    word for word from the bank."""
    numbers, bank_words = corpus
    # The JD is a source too: a company fact quoted from it isn't an
    # invented number. Company research is not -- those facts are unsourced.
    numbers = numbers | {
        _norm_number(n) for n in _NUMBER_RE.findall(str(jd.get("description") or ""))
    }
    with_numbers = [ln for ln in _lines(resume_data) if _NUMBER_RE.search(ln)]
    untraced = [
        ln
        for ln in with_numbers
        if not all(_norm_number(n) in numbers for n in _NUMBER_RE.findall(ln))
    ]
    jobs = resume_data.get("EXPERIENCE") or []
    bullets = [b for job in jobs for b in job.get("achievements") or []]
    matched = [b for b in bullets if _bank_match(b, bank_words) >= BANK_MATCH_THRESHOLD]
    return {
        "lines_with_numbers": len(with_numbers),
        "numbers_traced_share": (
            round(1 - len(untraced) / len(with_numbers), 3) if with_numbers else ""
        ),
        "bullets": len(bullets),
        "bank_matched_share": round(len(matched) / len(bullets), 3) if bullets else "",
        "treering_bullets": sum(
            len(job.get("achievements") or [])
            for job in jobs
            if "treering" in (job.get("company") or "").lower()
        ),
        "_untraced_lines": untraced,
    }


_BULLET_GLYPH_RE = re.compile(r"^[•·▪●◦\-–]\s*")


def _pdf_lines(pdf_path: str) -> list[str]:
    """Every printed line of the PDF, in reading order, bullet glyphs off."""
    from pdfminer.high_level import extract_pages
    from pdfminer.layout import LTTextContainer, LTTextLine

    out = []
    for page in extract_pages(pdf_path):
        for element in page:
            if not isinstance(element, LTTextContainer):
                continue
            for line in element:
                if isinstance(line, LTTextLine):
                    text = " ".join(line.get_text().split())
                    out.append(_BULLET_GLYPH_RE.sub("", text))
    return out


def rendered_widows(
    pdf_path: str, resume_data: dict, min_words: int = 5
) -> list[tuple[str, str]]:
    """(bullet, its last printed line) for every bullet whose wrapped last
    line has fewer than min_words words, measured in the rendered PDF
    rather than estimated from a character count."""
    # Compared as plain text: the PDF has straight quotes and short dashes, so
    # a bullet with curly quotes used to match nothing and was never checked.
    printed = [story_library.plain(line) for line in _pdf_lines(pdf_path)]
    widows = []
    for job in resume_data.get("EXPERIENCE") or []:
        for bullet in job.get("achievements") or []:
            text = story_library.plain(html.unescape(re.sub(r"<[^>]+>", "", bullet)))
            for i, line in enumerate(printed):
                if len(line) < 20 or not text.startswith(line[:40]):
                    continue
                covered, j = line, i
                while len(covered) < len(text) and j + 1 < len(printed):
                    j += 1
                    covered += " " + printed[j]
                if j > i and len(printed[j].split()) < min_words:
                    widows.append((bullet, printed[j]))
                break
    return widows


def _render_metrics(resume_data: dict, pdf_path: str | None, jd_keywords) -> dict:
    """Page count, text-layer issues and widows, measured on the rendered PDF."""
    import validate_pdf_text

    if not (pdf_path and os.path.exists(pdf_path)):
        return {"pages": "", "pdf_text_issues": "", "rendered_widows": ""}
    pdf_fatal, pdf_warn = validate_pdf_text.validate_pdf_text(
        pdf_path, resume_data, jd_keywords=jd_keywords
    )
    return {
        "pages": _pdf_pages(pdf_path),
        "pdf_text_issues": len(pdf_fatal) + len(pdf_warn),
        "rendered_widows": len(rendered_widows(pdf_path, resume_data)),
    }


def score_resume(
    resume_data: dict, pdf_path: str | None, jd_path: str | None, corpus
) -> dict:
    """The deterministic metrics for one finished resume. Also used on gold
    resumes, so nothing here may depend on how the resume was built."""
    import validate_resume

    jd: dict = {}
    if jd_path and os.path.exists(jd_path):
        with open(jd_path, encoding="utf-8") as f:
            jd = json.load(f)
    jd_keywords = jd_manager.read_extracted_keywords(jd_path) if jd_path else None
    coverage = (
        validate_resume.check_keyword_coverage(
            resume_data, jd_keywords, _load_rules()[1]
        )
        if jd_keywords
        else {}
    )
    return {
        **_render_metrics(resume_data, pdf_path, jd_keywords),
        **_validation_metrics(resume_data, jd),
        "keyword_coverage": coverage.get("score", ""),
        **_trace_metrics(resume_data, jd, corpus),
    }


def score(label: str) -> list[dict]:
    """Scores every finished run under runs/<label>/ into scores.csv, plus
    details.json with the untraced lines and violation text per run."""
    root = label_dir(label)
    corpus = _source_corpus()
    rows, details = [], {}
    for jd_id in sorted(os.listdir(root)):
        jd_root = os.path.join(root, jd_id)
        if not os.path.isdir(jd_root):
            continue
        for run_name in sorted(os.listdir(jd_root)):
            out_dir = os.path.join(jd_root, run_name)
            result_path = os.path.join(out_dir, "result.json")
            if not os.path.exists(result_path):
                continue
            with open(result_path, encoding="utf-8") as f:
                result = json.load(f)
            row = {
                "jd": jd_id,
                "run": run_name,
                "ok": result.get("ok"),
                "seconds": result.get("seconds"),
            }
            json_path = _find(out_dir, "_Resume.json")
            if result.get("ok") and json_path:
                with open(json_path, encoding="utf-8") as f:
                    resume_data = json.load(f)
                metrics = score_resume(
                    resume_data,
                    _find(out_dir, "_Resume.pdf"),
                    os.path.join(out_dir, "jd.json"),
                    corpus,
                )
                details[f"{jd_id}/{run_name}"] = {
                    "untraced_lines": metrics.pop("_untraced_lines"),
                    "violations": metrics.pop("_violations"),
                }
                row.update(metrics)
            rows.append(row)
    with open(os.path.join(root, "scores.csv"), "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=SCORE_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with open(os.path.join(root, "details.json"), "w", encoding="utf-8") as f:
        json.dump(details, f, indent=2, ensure_ascii=False)
    return rows


def summarize(rows: list[dict]) -> list[dict]:
    """One row per JD: success count and the mean of each numeric metric
    over its successful runs, with the min-max range, since one run is
    noise."""
    out = []
    for jd_id in sorted({r["jd"] for r in rows}):
        runs = [r for r in rows if r["jd"] == jd_id]
        good = [r for r in runs if r.get("ok")]
        summary = {"jd": jd_id, "ok": f"{len(good)}/{len(runs)}"}
        for field in SCORE_FIELDS[4:]:
            vals = [r[field] for r in good if isinstance(r.get(field), (int, float))]
            if vals:
                mean = statistics.mean(vals)
                summary[field] = (
                    f"{mean:.2f} ({min(vals):g}-{max(vals):g})"
                    if len(vals) > 1
                    else f"{mean:g}"
                )
        out.append(summary)
    return out


# --- gold resumes ------------------------------------------------------

_SIZE_PAREN_RE = re.compile(r"\s*\(~?[^()]*\b(?:employees|revenue)\b[^()]*\)")


def _html_text(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", "", fragment or "")
    return " ".join(html.unescape(text).split())


def _div(page: str, cls: str) -> str:
    m = re.search(rf'class="{cls}"[^>]*>(.*?)</div>', page, re.S)
    return m.group(1) if m else ""


def gold_resume_data(page: str) -> dict:
    """The resume JSON a gold resume's HTML encodes -- the fields the checks
    read (tagline, Summary, Why, roles and bullets, Skills). Gold resumes
    were written by hand as HTML, so this is the only way the same checks
    can score them."""
    # The stylesheet's comments quote example markup (a skill-item "…").
    page = re.sub(r"<style.*?</style>|<!--.*?-->", "", page, flags=re.S)
    jobs = []
    for block in re.findall(r'<div class="job">(.*?)</ul>', page, re.S):
        meta = _html_text(_div(block, "job-meta")).split(" | ")
        jobs.append(
            {
                "title": _html_text(_div(block, "job-title")),
                "company": _SIZE_PAREN_RE.sub("", meta[0]).strip(),
                "period": meta[-1] if len(meta) > 1 else "",
                "achievements": [
                    _html_text(li) for li in re.findall(r"<li>(.*?)</li>", block, re.S)
                ],
            }
        )
    skills = [
        html.unescape(re.sub(r"</?strong>", "**", item))
        for item in re.findall(r'class="skill-item">(.*?)</span>', page, re.S)
    ]
    return {
        "TAGLINE": _html_text(_div(page, "header-tagline")),
        "SUMMARY_TEXT": html.unescape(_div(page, "summary-text").strip()),
        "WHY_TEXT": html.unescape(_div(page, "why-text").strip()),
        "EXPERIENCE": jobs,
        "SKILLS": [re.sub(r"<[^>]+>", "", s).strip() for s in skills],
    }


def import_gold(label: str = "gold") -> int:
    """Lays each manifest gold resume out as a finished run under
    runs/<label>/ so score() treats it exactly like a pipeline build.
    Returns how many were imported."""
    count = 0
    for entry in manifest():
        gold = entry.get("gold")
        gold_dir = os.path.join(profile_paths.benchmark_dir(), gold) if gold else ""
        page_path = _find(gold_dir, "_Resume.html") if os.path.isdir(gold_dir) else None
        if not page_path:
            continue
        out_dir = _run_dir(label, entry["id"], 1)
        os.makedirs(out_dir, exist_ok=True)
        with open(page_path, encoding="utf-8") as f:
            resume_data = gold_resume_data(f.read())
        stem = os.path.basename(page_path)[: -len(".html")]
        with open(os.path.join(out_dir, f"{stem}.json"), "w", encoding="utf-8") as f:
            json.dump(resume_data, f, indent=2, ensure_ascii=False)
        pdf = page_path[: -len(".html")] + ".pdf"
        if os.path.exists(pdf):
            shutil.copy2(pdf, out_dir)
        shutil.copy2(
            os.path.join(profile_paths.benchmark_dir(), entry["jd"]),
            os.path.join(out_dir, "jd.json"),
        )
        with open(os.path.join(out_dir, "result.json"), "w", encoding="utf-8") as f:
            json.dump({"ok": True, "seconds": None, "gold": gold}, f)
        count += 1
    return count


# --- labelled line set -------------------------------------------------

# Which check a violation came from, by its message's opening words.
_CHECK_NAMES = [
    (re.compile(r"^Bullet is \d+ chars"), "widow estimate (bullets)"),
    (re.compile(r"^Skills line is \d+ chars"), "widow estimate (skills)"),
    (re.compile(r"^Strict Semantic Guardrail"), "hallucinated-skill check"),
    (re.compile(r"^Claims ledger"), "never-claim list"),
    (re.compile(r"^Self-taught tool"), "self-taught tool check"),
    (re.compile(r"^Tagline exceeds"), "tagline length"),
    (re.compile(r"^Pronoun found"), "pronoun check"),
    (re.compile(r"^Skills line has word"), "skills title case"),
    (re.compile(r"^Date anchor"), "date anchor"),
    (re.compile(r"^Internal note leaked"), "internal-note check"),
]
# The sections a check reads. An item it quotes ("Multi-Line Phones",
# "WordPress") can also appear in a section it never looked at, so a flag
# is only pinned on lines in these sections.
_CHECK_SECTIONS = {
    "hallucinated-skill check": {"skills"},
    "widow estimate (skills)": {"skills"},
    "skills title case": {"skills"},
    "self-taught tool check": {"bullet"},
    "widow estimate (bullets)": {"bullet"},
    "tagline length": {"tagline"},
}
_QUOTED_RE = re.compile(r"'([^']{3,200})'|\"([^\"]{3,200})\"")


def _check_name(message: str) -> str:
    for pattern, name in _CHECK_NAMES:
        if pattern.search(message):
            return name
    head = re.split(r"[:(]", message, maxsplit=1)[0]
    return " ".join(head.split()[:4])


def _norm_text(text: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html.unescape(text or "")).split()).lower()


def _flags_line(message: str, line: str) -> bool:
    """True when a violation message points at this line: it quotes the
    line's opening, or quotes an item (a skill, a phrase) the line holds."""
    msg, text = _norm_text(message), _norm_text(line)
    if text[:50] in msg:
        return True
    for m in _QUOTED_RE.finditer(message):
        quoted = _norm_text(m.group(1) or m.group(2)).rstrip("…").strip()
        if len(quoted) >= 3 and quoted in text:
            return True
    return False


def _source_findings(sources: set[str]) -> dict[str, tuple[list[str], set[str]]]:
    """Per source resume ("label/jd"): every violation today's checks raise
    on it, and every number a line in it may trace to."""
    corpus = _source_corpus()
    findings = {}
    for source in sorted(sources):
        label, jd_id = source.split("/")
        out_dir = _run_dir(label, jd_id, 1)
        json_path = _find(out_dir, "_Resume.json")
        if not json_path:
            continue
        with open(json_path, encoding="utf-8") as f:
            resume_data = json.load(f)
        jd_path = os.path.join(out_dir, "jd.json")
        metrics = score_resume(
            resume_data, _find(out_dir, "_Resume.pdf"), jd_path, corpus
        )
        with open(jd_path, encoding="utf-8") as f:
            description = str(json.load(f).get("description") or "")
        known = corpus[0] | {_norm_number(n) for n in _NUMBER_RE.findall(description)}
        findings[source] = (metrics["_violations"], known)
    return findings


def _line_checks(line: dict, violations: list[str], known: set[str]) -> list[str]:
    """The checks that flag one labelled line."""
    flagged = set()
    for v in violations:
        name = _check_name(v)
        if line["section"] not in _CHECK_SECTIONS.get(name, {line["section"]}):
            continue
        if _flags_line(v, line["text"]):
            flagged.add(name)
    checks = sorted(flagged)
    if any(_norm_number(n) not in known for n in _NUMBER_RE.findall(line["text"])):
        checks.append("number trace")
    return checks


def _check_rows(line_rows: list[dict]) -> list[dict]:
    """Per check, false lines caught and true lines flagged, plus "any check"."""
    scored = [r for r in line_rows if r["label"] in ("true", "false")]
    totals = {
        lab: sum(1 for r in scored if r["label"] == lab) for lab in ("false", "true")
    }
    names = sorted({c for r in scored for c in r["flagged_by"].split("; ") if c})
    rows = []
    for name in names + ["any check"]:
        hit = [
            r
            for r in scored
            if (name == "any check" and r["flagged_by"])
            or name in r["flagged_by"].split("; ")
        ]
        rows.append(
            {
                "check": name,
                "false_caught": sum(1 for r in hit if r["label"] == "false"),
                "false_total": totals["false"],
                "true_flagged": sum(1 for r in hit if r["label"] == "true"),
                "true_total": totals["true"],
            }
        )
    return rows


def _write_csv(path: str, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def score_lines(lines_path: str | None = None) -> tuple[list[dict], list[dict]]:
    """Runs today's checks on each line's source resume and records which
    checks flag which labelled lines. Returns (per-line rows, per-check
    rows) and writes both next to lines.csv. Lines labelled "unsure" are
    reported but left out of the per-check counts."""
    lines_path = lines_path or os.path.join(profile_paths.benchmark_dir(), "lines.csv")
    with open(lines_path, encoding="utf-8", newline="") as f:
        lines = list(csv.DictReader(f))
    findings = _source_findings({ln["source"] for ln in lines})
    line_rows = []
    for ln in lines:
        violations, known = findings.get(ln["source"], ([], set()))
        line_rows.append(
            {**ln, "flagged_by": "; ".join(_line_checks(ln, violations, known))}
        )
    check_rows = _check_rows(line_rows)
    base = os.path.splitext(lines_path)[0]
    _write_csv(f"{base}_flags.csv", line_rows)
    _write_csv(f"{base}_checks.csv", check_rows)
    return line_rows, check_rows
