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


def run_one(label: str, entry: dict, n: int) -> dict:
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
        built = _engine_for(out_dir).build_tailored_resume(
            jd_path=jd_copy, master_resume={}, job_key=job_key, interactive=False
        )
        result["ok"] = bool(built)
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


def run(label: str, runs: int = 3, only: list[str] | None = None) -> None:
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
            res = run_one(label, entry, n)
            print(
                f"[bench] {entry['id']} run{n}: {'ok' if res['ok'] else 'FAILED'} "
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


def _render_metrics(resume_data: dict, pdf_path: str | None, jd_keywords) -> dict:
    """Page count and text-layer issues, measured on the rendered PDF."""
    import validate_pdf_text

    if not (pdf_path and os.path.exists(pdf_path)):
        return {"pages": "", "pdf_text_issues": ""}
    pdf_fatal, pdf_warn = validate_pdf_text.validate_pdf_text(
        pdf_path, resume_data, jd_keywords=jd_keywords
    )
    return {
        "pages": _pdf_pages(pdf_path),
        "pdf_text_issues": len(pdf_fatal) + len(pdf_warn),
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
