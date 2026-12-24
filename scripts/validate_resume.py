"""
validate_resume.py — Deterministic checks for the parts of ResumeDesignSystem.md
that require generated text (Summary, Skills, Bullets, Why) rather than fixed
content. Pure function: takes a normalized resume_data dict and an already-
loaded style_rules dict, returns a list of violation strings. No filesystem
access, no LLM calls -- everything here is mechanically checkable.
"""

import re
from typing import Any

_METRIC_PATTERN = re.compile(r"\$?\d[\d,.]*[%MK]?\b", re.IGNORECASE)
_PRONOUN_PATTERN = re.compile(
    r"\b(i|me|my|we|our|she|her|hers|he|him|his)\b", re.IGNORECASE
)
# First-person only. The Summary is the one generated section where this
# candidate's own favorite resumes all speak as "I" (see the profile's
# voice-favorites.md) -- so the Summary is exempt from the first-person half
# of the pronoun ban while bullets/skills/education keep it. Third-person
# biography ("She leads...", "Alex is a...") stays a violation everywhere:
# a resume that talks about its subject in the third person reads as a
# ghostwritten bio, which the Summary rules never wanted either.
_FIRST_PERSON_PATTERN = re.compile(r"\b(i|me|my|we|our)\b", re.IGNORECASE)
_FIRST_WORD_PATTERN = re.compile(r"[^\w]*(\w+)")
_TITLE_CASE_MINOR_WORDS = {
    "a",
    "an",
    "and",
    "as",
    "at",
    "but",
    "by",
    "for",
    "in",
    "nor",
    "of",
    "on",
    "or",
    "so",
    "the",
    "to",
    "up",
    "vs",
    "via",
    "with",
}
# A number directly preceded by "<letter>-" or "<letter>–" (e.g. the "12"
# in "K-12" or "K–12") is part of a compound label, not a metric.
_COMPOUND_LABEL_PREFIX = re.compile(r"[A-Za-z][-–—]$")
# A number glued directly to a preceding letter ("S3", "EC2", "IPv4", "Q3")
# is part of an identifier, not a measurement -- the same class as the
# hyphenated compound labels above, minus the hyphen. _METRIC_PATTERN starts
# matching at the digit, so it read the "3" out of "S3" as a metric: a real
# 2026-09-16 build failed after all four retry attempts on "Metric '3' should
# appear only once" between a Summary figure and an AWS bullet whose only "3"
# was the service name. No repair could ever have succeeded, since that digit
# is structural. A genuine metric is never letter-adjacent ("$3M", "15%",
# "3x" all start clean), so this excludes identifiers without dropping
# measurements.
_IDENTIFIER_DIGIT_PREFIX = re.compile(r"[A-Za-z]$")
# The unit symbols that can trail a number. These have to be consumed
# before looking for the context word, and folded into the signature:
# _METRIC_PATTERN ends in `[%MK]?\b`, and since "%" is not a word char
# there is no boundary between it and the following space, so the optional
# group backtracks to empty and "%"/"+" are never part of the match. That
# left every percentage and every "N+" with an EMPTY context word, so
# "100% on-time", "100+ campaigns" and "100+ assets" all collapsed to the
# same signature and cross-reported as duplicates -- defeating the whole
# point of the context word below. ("M"/"K" are word chars and so were
# always captured fine.)
_ONE_ON_ONE = re.compile(r"\b1:1(?:s\b|\b)")  # a kind of meeting, not a figure
_METRIC_UNIT_SUFFIX = re.compile(r"^[%+]+")
# The word (if any) immediately adjacent to a number, e.g. "member" in
# "12-member" or "Performer" in "Top 10 Performer" -- used so two bullets
# that happen to share a bare number in unrelated contexts ("K-12" aside,
# also plain coincidences like a "10-person team" vs "Top 10 Performer")
# aren't treated as the same metric repeated.
_METRIC_CONTEXT_WORD = re.compile(r"^[%+]*[-–—]?\s?(\w+)")
# tailor_resume.md wraps the Summary's first sentence (identity + years of
# experience) in <strong> tags -- used to isolate "the remaining sentences"
# so the specificity check below doesn't credit the years-of-experience
# figure itself as the proof point it's checking for.
_STRONG_TAG_PATTERN = re.compile(r"<strong>.*?</strong>", re.IGNORECASE | re.DOTALL)


def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "")


def _all_bullets(resume_data: dict) -> list[str]:
    bullets = []
    for job in resume_data.get("EXPERIENCE", []):
        bullets.extend(job.get("achievements", []))
    for entry in resume_data.get("EDUCATION", []):
        bullets.extend(entry.get("bullets", []))
    return bullets


_TRAILING_PUNCTUATION_RE = re.compile(r"[.;:!?]\s*$")

# Bare generic nouns that read as truncated filler when they appear ALONE as
# a skills item ("Content Operations, Assets" -- a real 2026-09-17 build).
# The hallucinated-tool check passes them whenever the verified ledger
# contains any compound name bearing the word ("derivative content assets"),
# so only a whole-item exact match here, never a substring.
# Also the abstract nouns left behind when the builder splits "Data Management,
# Data Integrity, Data Quality" under a "Data ..." label and drops the shared
# word ("Data Entry, Management, Integrity, Quality" -- a real 2026-10-05
# RemoteHunter build), and bare "Administration" (Testeract, same day).
_SKILLS_FRAGMENT_WORDS = frozenset(
    {
        "assets",
        "tools",
        "skills",
        "other",
        "misc",
        "software",
        "platforms",
        "etc",
        "management",
        "integrity",
        "quality",
        "administration",
        "operations",
        "compliance",
        "maintenance",
        "handling",
        "preparation",
        "voice",
        "workflow",
    }
)
_SKILLS_LINE_RE = re.compile(r"^\*\*(?P<label>.+?):\*\*\s*(?P<items>.*)$")


_ADMIN_TITLE_RE = re.compile(r"\badmin(?:istrator|istration|istered)?\b", re.IGNORECASE)


def _employer_vouched_admin_terms() -> set[str]:
    """Lowercased ledger names with an admin word that a REAL employer vouches
    for ("Outreach.io Admin"). Auto-added "Self / Profile" entries never count:
    they are where "CRM Admin" / "Salesforce Administration" came from."""
    import json
    import os

    import profile_paths

    path = os.path.join(profile_paths.kb_dir(), "verified_tools.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            tools = json.load(f).get("tools", [])
    except Exception:
        return set()
    return {
        t["name"].lower()
        for t in tools
        if _ADMIN_TITLE_RE.search(t.get("name", ""))
        and t.get("employer") not in (None, "", "Self / Profile")
    }


def _normalize_skill_item(item: str) -> str:
    """Duplicate key: "Microsoft Office Suite" and "Microsoft Office" match."""
    return re.sub(r"\s+suite$", "", item.strip().lower())


# Bare words left over when the builder splits compound phrases ("Lead
# Research, Lead Routing, Workflow Automation, Data Hygiene" -> "Research,
# Routing, Automation, Hygiene", Testeract 2026-10-05). Any ONE of these can
# be a legitimate standalone skill, so they only drop when two or more
# turn up on the same line -- the split signature.
_SPLIT_COMPOUND_WORDS = frozenset(
    {"research", "routing", "automation", "hygiene", "scoring", "enrichment"}
)


def skills_items_to_drop(lines: list[str]) -> list[list[str]]:
    """Per skills line, the items that should not ship: bare abstract nouns
    (orphans of "Data Management/Integrity/Quality"), repeats of an item
    already shown earlier in the section, and admin-title items no real
    employer vouches for. Skill NAMES are never judged here -- how lenient
    the ledger match is stays the hallucination check's call."""
    vouched = None
    seen: set[str] = set()
    result = []
    for line in lines:
        match = _SKILLS_LINE_RE.match(line.strip())
        drops = []
        if match:
            items = [
                i.strip() for i in re.split(r"[,;|]", match.group("items")) if i.strip()
            ]
            split_words = sum(i.lower() in _SPLIT_COMPOUND_WORDS for i in items) >= 2
            for item in items:
                key = _normalize_skill_item(item)
                if (
                    item.lower() in _SKILLS_FRAGMENT_WORDS
                    or (split_words and item.lower() in _SPLIT_COMPOUND_WORDS)
                    or key in seen
                ):
                    drops.append(item)
                    continue
                if _ADMIN_TITLE_RE.search(item):
                    vouched = (
                        _employer_vouched_admin_terms() if vouched is None else vouched
                    )
                    if item.lower() not in vouched:
                        drops.append(item)
                        continue
                seen.add(key)
        result.append(drops)
    return result


def skills_fragment_items(line: str) -> list[str]:
    """Returns the droppable items in one skills line ([] if none). Shared by
    the validator check and the surgical repair so the two can never disagree
    about what a fragment is. Duplicates are judged within the line only; the
    section-wide view is `skills_items_to_drop`."""
    return skills_items_to_drop([line])[0]


def _check_skills_item_fragments(resume_data: dict) -> list[str]:
    lines = resume_data.get("SKILLS", [])
    violations = []
    for line, fragments in zip(lines, skills_items_to_drop(lines)):
        if fragments:
            violations.append(
                f"Skills line contains fragment item(s) {', '.join(fragments)!r} that "
                f"are not real skills, repeat an earlier item, or claim an admin "
                f"role -- remove them: {line!r}"
            )
    return violations


def _check_bullet_trailing_punctuation(resume_data: dict) -> list[str]:
    """Bullets never end with trailing punctuation (ai_risk.yaml's
    ends_with_period flag; tailor_resume.md's Bullet Rules). The Step 3
    critique enforces this on bank bullets, but a 2026-09-17 sample build
    shipped a builder-produced bullet ending in a period -- nothing on the
    builder path re-checked the rule the critique applies. Deterministic
    and trivially fixable, so repair_violations_surgically strips it
    directly (zero tokens) before the LLM loop ever sees it."""
    violations = []
    for entry in resume_data.get("EXPERIENCE", []):
        for b in entry.get("achievements", []):
            if _TRAILING_PUNCTUATION_RE.search(b.strip()):
                violations.append(
                    f"Bullet ends with trailing punctuation: {b!r} -- strip it."
                )
    for entry in resume_data.get("EDUCATION", []):
        for b in entry.get("bullets", []):
            if _TRAILING_PUNCTUATION_RE.search(b.strip()):
                violations.append(
                    f"Bullet ends with trailing punctuation: {b!r} -- strip it."
                )
    return violations


def check_summary_specificity(resume_data: dict) -> list[str]:
    """
    tailor_resume.md requires the Summary's sentences after the opening
    years-of-experience line to include "at least one concrete, checkable
    specific -- a real metric, a named tool/platform, or a named scope."
    Nothing enforced that: a real shipped resume had zero metrics in
    sentences 2-5, four consecutive sentences of the shape "[Verb]s
    [abstract noun phrase] to [abstract outcome]" (B29, phase-9-backlog.md).

    Only the metric half of the rule is mechanically checkable here --
    detecting a "named tool/platform" would need a verified-tools list,
    which this module deliberately doesn't load (see module docstring:
    pure function, no filesystem access).

    Deliberately NOT part of validate()'s blocking checks, and not gated
    on -- same reasoning as check_keyword_coverage() below. A first attempt
    at making this blocking caused a real `resume sample` build to fail
    outright: the retry loop's fix_contents only ever contains resume_data
    + the already-selected bullets (no fresh KB material, by cost-saving
    design -- see orchestrator.py), and those bullets' metrics are already
    claimed by metrics_rules' "appears at most ONCE across the entire CV"
    rule, so the model oscillated between "no metric" and "duplicate
    metric" for all 4 attempts with no way out. Reported for a human to
    see (or for `resume polish`), not auto-corrected.

    Only fires when a remainder actually exists: a bare one-sentence
    Summary is a different, narrower problem (no "narrative bridge / exit
    story" at all) than the one this rule targets -- a *populated*
    remainder that never earns its place with a real proof point, which is
    what the real shipped resume that prompted this check actually had.
    """
    raw = resume_data.get("SUMMARY_TEXT", "") or ""
    if not raw:
        return []
    remainder = _strip_html(_STRONG_TAG_PATTERN.sub("", raw, count=1))
    if remainder.strip() and not _METRIC_PATTERN.search(remainder):
        return [
            "Summary has no concrete metric beyond the opening years-of-experience figure -- "
            f"consider adding a real proof point (metric, named tool/platform, or named scope) "
            f"to the remaining sentences: {_strip_html(raw)!r}"
        ]
    return []


def _check_forbidden_phrases(resume_data: dict, style_rules: dict) -> list[str]:
    """
    Word-boundary matching, not plain substring: a bare-substring check made
    "leverage" flag "leveraged"/"leveraging" too, even though those inflected
    forms are handled separately (and more leniently) by style_rules.yaml's
    own vague_verbs guidance. The list already lists inflected forms it
    actually wants caught as their own explicit entries (synergized, synergy,
    synergies), so exact-word matching is the intended behavior, not a
    loosening of it.

    prose_advisory_words (a per-profile opt-in, see profile.yml's
    voice_preferences) downgrades SINGLE words from that list to soft
    advisories in the Summary and Why section only -- the candidate's own
    favorite summaries use "passionate"/"dynamic"/"driven" as grounded
    adjectives ("I'm passionate about using thoughtful, data-informed
    communication..."), and a hard ban there erased a register the
    candidate demonstrably writes in. Bullets, Skills, and Education keep
    the hard ban under BOTH settings, and multi-word phrases
    ("results-driven professional") are never downgraded anywhere.
    """
    violations = []
    phrases = [p.lower() for p in style_rules.get("forbidden_phrases", [])]
    advisory_words = (
        {w.lower() for w in style_rules.get("prose_advisory_words", [])}
        if style_rules.get("prose_advisory_words")
        else set()
    )
    haystacks = (
        [("Summary", _strip_html(resume_data.get("SUMMARY_TEXT", "")))]
        + [(f"Skills line {i}", s) for i, s in enumerate(resume_data.get("SKILLS", []))]
        + [("Why section", _strip_html(resume_data.get("WHY_TEXT", "")))]
        + [("Bullet", b) for b in _all_bullets(resume_data)]
    )
    for label, text in haystacks:
        lowered = text.lower()
        for phrase in phrases:
            if re.search(rf"\b{re.escape(phrase)}\b", lowered):
                if (
                    label in ("Summary", "Why section")
                    and " " not in phrase
                    and phrase in advisory_words
                ):
                    violations.append(
                        f"Advisory word '{phrase}' in {label}: allowed for this profile's "
                        f"register, but keep it grounded -- if a concrete detail could say "
                        f"the same thing, prefer the detail: {text!r}"
                    )
                else:
                    violations.append(f"Forbidden phrase '{phrase}' found in: {text!r}")
    return violations


def _check_forbidden_openers(resume_data: dict, style_rules: dict) -> list[str]:
    violations = []
    openers = [o.lower() for o in style_rules.get("forbidden_openers", [])]
    for bullet in _all_bullets(resume_data):
        lowered = bullet.lower()
        for opener in openers:
            if lowered.startswith(opener):
                violations.append(
                    f"Bullet uses forbidden opener '{opener}': {bullet!r}"
                )
    return violations


def get_all_metrics(resume_data: dict) -> list[str]:
    """
    Every numeric metric currently used across the CV (Summary + all
    bullets), in document order. Exposed for retry-prompt construction:
    same whack-a-mole risk get_opening_verbs() below already solves for
    opening verbs -- a fix for one duplicate-metric pair, or filler content
    added to lengthen a bullet for an unrelated widow fix, can introduce a
    number that collides with some other, unflagged bullet, since
    uniqueness is a whole-CV constraint, not a pairwise one.
    """
    summary = _strip_html(resume_data.get("SUMMARY_TEXT", ""))
    metrics = [number for number, _sig in _extract_metric_signatures(summary)]
    for bullet in _all_bullets(resume_data):
        metrics.extend(number for number, _sig in _extract_metric_signatures(bullet))
    return metrics


def get_opening_verbs(resume_data: dict) -> list[str]:
    """
    Every bullet's opening verb (lowercased, numeral-led bullets excluded),
    in bullet order. Exposed for retry-prompt construction: a fix asked to
    resolve one duplicate-verb pair, without seeing every verb already in
    use elsewhere in the CV, can pick a replacement that collides with some
    other, unflagged bullet -- whack-a-mole across retry attempts.
    """
    verbs = []
    for bullet in _all_bullets(resume_data):
        match = _FIRST_WORD_PATTERN.match(bullet)
        if not match:
            continue
        first_word = match.group(1).lower()
        if first_word[0].isdigit():
            continue
        verbs.append(first_word)
    return verbs


def opening_verb(bullet: str) -> str | None:
    """The word the whole-CV uniqueness rule keys on, or None if this
    bullet doesn't have one (numbers don't count as verbs)."""
    match = _FIRST_WORD_PATTERN.match(bullet)
    if not match:
        return None
    first_word = match.group(1).lower()
    if first_word[0].isdigit():
        return None
    return first_word


def uniqueness_keys(bullet: str) -> tuple[set[str], str | None]:
    """One bullet's whole-CV uniqueness fingerprint: (metric signatures,
    opening verb).

    Exposed for orchestrator.mine_bullet_bank(), which uses it to avoid
    *selecting* a colliding set in the first place. Deliberately the same
    function the checks below report on -- a second, separately-derived
    notion of "collision" would drift from this one and the miner would
    quietly stop preventing the violations this module raises.
    """
    return {sig for _n, sig in _extract_metric_signatures(bullet)}, opening_verb(bullet)


# A 30-bullet clerical CV drawn from a ~37-row bank can't open every bullet
# with a different verb without forcing swaps like "Governed strict
# confidentiality" -- so a verb may repeat across roles, just never inside
# one role and never more than this many times CV-wide.
MAX_OPENING_VERB_USES = 2


def max_opening_verb_uses(style_rules: dict | None) -> int:
    return int((style_rules or {}).get("max_opening_verb_uses", MAX_OPENING_VERB_USES))


def _check_unique_opening_verbs(
    resume_data: dict, style_rules: dict | None = None
) -> list[str]:
    violations = []
    limit = max_opening_verb_uses(style_rules)
    seen: dict[str, list[str]] = {}
    for job in resume_data.get("EXPERIENCE", []):
        in_role: dict[str, str] = {}
        for bullet in job.get("achievements", []):
            first_word = opening_verb(bullet)
            if first_word is None:
                continue
            if first_word in in_role:
                violations.append(
                    f"Opening verb '{first_word}' is not unique within "
                    f"{job.get('company', 'one role')!r} (used in both "
                    f"{in_role[first_word]!r} and {bullet!r})"
                )
            elif len(seen.get(first_word, [])) >= limit:
                violations.append(
                    f"Opening verb '{first_word}' is not unique across the CV "
                    f"(used more than {limit} times, including "
                    f"{seen[first_word][0]!r} and {bullet!r})"
                )
            in_role.setdefault(first_word, bullet)
            seen.setdefault(first_word, []).append(bullet)
    for entry in resume_data.get("EDUCATION", []):
        for bullet in entry.get("bullets", []):
            first_word = opening_verb(bullet)
            if first_word is not None:
                seen.setdefault(first_word, []).append(bullet)
    return violations


def _check_tagline_length(resume_data: dict, style_rules: dict) -> list[str]:
    """
    tailor_resume.md used to say "target 70-80 characters" for the tagline
    fitting one printed line at 14pt -- but a real 65-char tagline
    ("CAMPAIGN CRM STRATEGIST | CAMPAIGN STRATEGY & LIFECYCLE MARKETING")
    wrapped to 2 lines anyway. Empirically measured (Playwright, actual
    DM Sans 14pt rendering at the real 7.5in content width): realistic
    uppercase taglines run ~0.117-0.119in/char, so even 65 chars can exceed
    the available width. This uses a conservative 60-char cap with margin
    for that per-character variance -- 56 as of the 2026-08-06 tagline
    font bump (14pt -> 15pt); see style_rules.yaml's tagline.max_chars.
    """
    max_chars = style_rules.get("tagline", {}).get("max_chars", 56)
    tagline = resume_data.get("TAGLINE", "")
    if len(tagline) > max_chars:
        return [
            f"Tagline exceeds {max_chars}-char max ({len(tagline)} chars) and will wrap to a 2nd line: {tagline!r}"
        ]
    return []


def _check_bullet_lengths(resume_data: dict, style_rules: dict) -> list[str]:
    violations = []
    limits = style_rules.get("bullet_structure", {})
    two_liner_max = limits.get("two_liner_max_chars", 220)
    for bullet in _all_bullets(resume_data):
        if len(bullet) > two_liner_max:
            violations.append(
                f"Bullet exceeds {two_liner_max}-char two-liner max ({len(bullet)} chars): {bullet!r}"
            )
    return violations


def bullets_with_short_widow(
    bullets: list[str], style_rules: dict
) -> list[tuple[str, int]]:
    """Returns (bullet, widow_word_count) for every bullet that clears
    one_liner_max_chars but not two_liner_max_chars, and whose implied 2nd
    line -- the text past one_liner_max_chars -- has fewer than
    widow_min_words words (style_rules.yaml's bullet_structure).

    Same char-count-as-proxy-for-wrap-point approach as
    _check_skills_line_lengths: no live render is available at validation
    time, so the text past one_liner_max_chars stands in for "what spills
    to line 2." Shared by _check_bullet_widows() below (feeds the
    pre-render fix loop, independent of final page count) and
    orchestrator.py's _short_widow_bullets() (feeds the page-overflow trim
    step) so the two never drift onto different thresholds.
    """
    limits = style_rules.get("bullet_structure", {})
    one_liner_max = limits.get("one_liner_max_chars", 108)
    two_liner_max = limits.get("two_liner_max_chars", 220)
    widow_min_words = limits.get("widow_min_words", 5)

    results = []
    for bullet in bullets:
        length = len(bullet)
        if length <= one_liner_max or length > two_liner_max:
            continue
        remainder = bullet[one_liner_max:].strip()
        word_count = len(remainder.split())
        if word_count < widow_min_words:
            results.append((bullet, word_count))
    return results


def _check_bullet_widows(resume_data: dict, style_rules: dict) -> list[str]:
    """
    style_rules.yaml's bullet_structure has declared a widow_rule ("Never
    wrap to a second line with fewer than 5 words") and widow_min_words: 5
    since it was written, but nothing ever checked it -- _check_bullet_lengths
    above only catches a bullet that blows through the 220-char two-liner
    ceiling entirely, never one that just clears the 120-char one-liner
    ceiling and strands a 2-3 word scrap on its own second line. That short
    second line is exactly the shape of a live complaint: several bullets
    render with an odd, stub-like final line -- on a resume that already
    fits in 2 pages, so orchestrator.py's page-overflow trim step (which
    already knew how to fix this) never even ran.

    EXPERIENCE achievements only, deliberately not _all_bullets() (which
    also pulls in EDUCATION): Education bullets are fixed Python content
    from fixed_content.py, assembled directly with no LLM in the loop, so
    a widow violation there has no fix the retry loop could ever apply --
    it would just burn all 4 attempts and fail the build. Matches
    orchestrator.py's _short_widow_bullets(), which is EXPERIENCE-only for
    the same reason.
    """
    limits = style_rules.get("bullet_structure", {})
    one_liner_max = limits.get("one_liner_max_chars", 108)
    widow_min_words = limits.get("widow_min_words", 5)
    bullets = [
        bullet
        for job in resume_data.get("EXPERIENCE", [])
        for bullet in job.get("achievements", [])
    ]
    return [
        f"Bullet is {len(bullet)} chars and wraps to a 2nd line at the {one_liner_max}-char "
        f"mark but leaves only a {word_count}-word widow there (fewer than the required "
        f"{widow_min_words}) -- either trim it to {one_liner_max} chars or fewer to fit one "
        f"line, or lengthen it past {one_liner_max} chars so the 2nd line carries at least "
        f"{widow_min_words} words: {bullet!r}"
        for bullet, word_count in bullets_with_short_widow(bullets, style_rules)
    ]


def _check_skills_line_lengths(resume_data: dict, style_rules: dict) -> list[str]:
    """
    Wrapping a skills line onto a 2nd line is normal, unremarkable text
    wrapping -- not a defect on its own. Only flag it when the overflow
    would leave a short "widow" (a sliver of content stranded on its own
    line) or when it's long enough to spill onto a 3rd line.
    """
    violations = []
    skills_section = style_rules.get("skills_section", {})
    max_chars = skills_section.get("line_max_chars", 110)
    widow_min_chars = skills_section.get("widow_min_chars", 25)
    for line in resume_data.get("SKILLS", []):
        plain = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
        length = len(plain)
        if length <= max_chars:
            continue
        remainder = length - max_chars
        if remainder < widow_min_chars:
            # Spell out BOTH edges of the legal zone and name the dead band.
            # Stating only the max_chars limit (as this message used to) is
            # unactionable: it reads as "get shorter", but every length from
            # max_chars+1 to max_chars+widow_min_chars-1 is illegal, so a model
            # nudging the line down a few chars at a time never escapes and
            # burns every validator retry. Real 2026-08-12 build failure.
            wrap_min = max_chars + widow_min_chars
            violations.append(
                f"Skills line is {length} chars, which lands in the {max_chars + 1}-{wrap_min - 1} "
                f"dead band -- it wraps to a 2nd line but leaves only a {remainder}-char widow there "
                f"(fewer than the {widow_min_chars} required). NO length in {max_chars + 1}-{wrap_min - 1} "
                f"is valid, so shortening it slightly will fail again. Go to one of the two legal "
                f"targets: cut it to {max_chars} chars or fewer to fit on one line, or add skills to "
                f"reach {wrap_min}-{2 * max_chars} chars so the 2nd line carries real content: {line!r}"
            )
        elif length > 2 * max_chars:
            violations.append(
                f"Skills line is long enough to wrap to a 3rd line ({length} chars, more than "
                f"double the {max_chars}-char limit) -- remove a skill or two: {line!r}"
            )
    return violations


MIN_SKILLS_PER_CATEGORY = 2


def _check_thin_skill_categories(resume_data: dict) -> list[str]:
    """A category with a single item reads as a stub, not a category.

    Soft by design (orchestrator.partition_violations): the page is thin,
    not wrong, and orchestrator._fill_thin_skill_categories repairs it
    deterministically from cv.md after the fix loop has had its try. A
    lonely row must never be able to fail a build the way a fabricated
    skill does."""
    violations = []
    for line in resume_data.get("SKILLS", []):
        match = re.match(r"^\s*\*\*(?P<label>[^*]+?):\*\*\s*(?P<items>.*)$", line or "")
        if not match:
            continue
        items = [i.strip() for i in match.group("items").split(",") if i.strip()]
        if 0 < len(items) < MIN_SKILLS_PER_CATEGORY:
            violations.append(
                f"Skills category {match.group('label').strip()!r} lists only "
                f"{len(items)} item -- every category needs at least "
                f"{MIN_SKILLS_PER_CATEGORY}. Add another skill the candidate is "
                f"already credited with under this category, or fold this item "
                f"into a neighbouring category and drop the label: {line!r}"
            )
    return violations


def _title_case_violations_in_phrase(phrase: str) -> list[str]:
    """
    Flags words (or hyphenated/slash-separated sub-parts) with title-case
    violations: non-initial minor words that are capitalized ("And" -> "and"),
    non-minor words that aren't capitalized, and slash-separated parts where
    the second word isn't capitalized ("Software/service" -> "Software/Service").
    """
    violations = []
    words = phrase.strip().split()
    for word_index, word in enumerate(words):
        if word == "&":
            continue
        for part in re.split(r"[-/]", word):
            core = part.strip("(),.")
            if not core or not core[0].isalpha():
                continue
            # Minor words only apply to standalone words; a part of "A/B" or
            # "Sign-In" is a compound segment and stays capitalized.
            is_minor = core.lower() in _TITLE_CASE_MINOR_WORDS and part == word
            if word_index > 0 and is_minor:
                if core[0].isupper():
                    violations.append(word)
                    break
                continue
            if not core[0].isupper():
                violations.append(word)
                break
    return violations


def _check_skills_title_case(resume_data: dict) -> list[str]:
    violations = []
    for line in resume_data.get("SKILLS", []):
        match = re.match(r"^\*\*(.+?):\*\*\s*(.*)$", line)
        if not match:
            continue
        label, items_text = match.groups()
        bad_words = _title_case_violations_in_phrase(label)
        bad_words.extend(_title_case_violations_in_phrase(items_text))
        if bad_words:
            violations.append(
                f"Skills line has word(s) not in Title Case ({', '.join(bad_words)}): {line!r}"
            )
    return violations


def _check_pronouns_outside_why(
    resume_data: dict, summary_first_person: bool = False
) -> list[str]:
    """
    Deliberately does not check EXPERIENCE[i]["career_note"]: that field is
    hand-authored fixed content (fixed_content.CAREER_NOTE), unconditionally
    reapplied by normalize_resume.normalize() on every pass including inside
    the fix-retry loop, so a pronoun violation there could never be resolved
    by the LLM and would hard-fail the pipeline every run. tailor_resume.md's
    "Career Note" section documents it as a second, deliberate exception to
    the no-pronouns rule, alongside Why.

    summary_first_person opts the ACTIVE profile into allowing first-person
    pronouns (I, my, me) in SUMMARY_TEXT. It is set per profile -- see
    profile.yml's voice_preferences.summary_first_person -- because it is a
    fact about one candidate's real register (their own favorite summaries
    all speak as "I", see voice-favorites.md), NOT a universal style rule;
    the shared default stays pronoun-free. Third-person pronouns ("She
    leads...") are flagged in the Summary under BOTH settings: a Summary
    must never talk about the candidate as "she"/"he", named or not.
    """
    violations = []
    summary_text = _strip_html(resume_data.get("SUMMARY_TEXT", ""))
    # Summary exception: when the profile opts in, first-person pronouns in
    # the Summary pass; anything left after removing them ("she", "her",
    # "his") is still a violation. A first-person-only summary leaves no
    # residual.
    summary_residual = _FIRST_PERSON_PATTERN.sub("", summary_text)
    checked_fields = {}
    if _PRONOUN_PATTERN.search(summary_residual) or (
        not summary_first_person and _PRONOUN_PATTERN.search(summary_text)
    ):
        checked_fields["SUMMARY_TEXT"] = summary_text
    checked_fields.update(
        {f"SKILLS[{i}]": s for i, s in enumerate(resume_data.get("SKILLS", []))}
    )
    checked_fields.update(
        {f"BULLET[{i}]": b for i, b in enumerate(_all_bullets(resume_data))}
    )
    for field_name, text in checked_fields.items():
        if _PRONOUN_PATTERN.search(text):
            violations.append(
                f"Pronoun found outside the Why section, in {field_name}: {text!r}"
            )
    return violations


# Wording from knowledge-base notes (verification tags, career commentary)
# that a model copied onto the page in Oct 12 builds ("strongest validation
# signals in the career arc of the author"). kb_sanitize strips these from
# the prompt; this catches any that still get through.
_INTERNAL_NOTE_PATTERNS = [
    re.compile(r"\bvalidation signals?\b", re.IGNORECASE),
    re.compile(r"\bcareer arc\b", re.IGNORECASE),
    re.compile(r"\(verified\b", re.IGNORECASE),
    re.compile(r"\bPREFERRED\b"),
    re.compile(r"\bDF-\d{3,4}\b"),
    re.compile(r"\bappropriate qualifier\b", re.IGNORECASE),
    re.compile(r"\bnear-canonical\b", re.IGNORECASE),
    re.compile(r"\bof the author\b", re.IGNORECASE),
]


def _check_internal_notes(resume_data: dict) -> list[str]:
    """Flags knowledge-base note wording that leaked into resume text."""
    fields = {
        "TAGLINE": resume_data.get("TAGLINE", ""),
        "SUMMARY_TEXT": _strip_html(resume_data.get("SUMMARY_TEXT", "")),
        "WHY_TEXT": _strip_html(resume_data.get("WHY_TEXT", "")),
    }
    fields.update(
        {f"SKILLS[{i}]": s for i, s in enumerate(resume_data.get("SKILLS", []))}
    )
    fields.update({f"BULLET[{i}]": b for i, b in enumerate(_all_bullets(resume_data))})
    violations = []
    for field_name, text in fields.items():
        for pattern in _INTERNAL_NOTE_PATTERNS:
            m = pattern.search(str(text or ""))
            if m:
                violations.append(
                    f"Internal note leaked into {field_name}: {m.group(0)!r} in {text!r} "
                    "-- that is commentary from the knowledge base, not a resume fact; remove it."
                )
                break
    return violations


def _extract_metric_signatures(text: str) -> list[tuple[str, str]]:
    """
    Returns (display_number, signature) pairs, one per genuine metric
    occurrence. The signature combines the number with its immediately
    adjacent context word (if any), so "12-member" and a bare "12" followed
    by unrelated text aren't treated as the same metric repeated -- only
    the raw digits, with no way to tell whether two mentions describe the
    same fact or two different ones, was flagging things like "K-12" (a
    market segment) against an unrelated "12-member team" as a duplicate.
    Numbers embedded in compound labels like "K-12"/"K–12" are excluded
    entirely -- they aren't metrics at all.
    """
    results = []
    text = _ONE_ON_ONE.sub("one-on-one", text)
    for match in _METRIC_PATTERN.finditer(text):
        start = match.start()
        if _COMPOUND_LABEL_PREFIX.search(text[max(0, start - 2) : start]):
            continue
        # Only when the match itself begins with the digit -- a match that
        # starts at "$" ("US$3M") has a letter before the "$" and would be
        # wrongly dropped by a blanket check.
        if match.group(0)[:1].isdigit() and _IDENTIFIER_DIGIT_PREFIX.search(
            text[max(0, start - 1) : start]
        ):
            continue
        tail = text[match.end() : match.end() + 20]
        suffix_match = _METRIC_UNIT_SUFFIX.match(tail)
        suffix = suffix_match.group(0) if suffix_match else ""
        # Suffix is part of the display number too, so a retry prompt's
        # metric inventory distinguishes "100+" from "100%" instead of
        # listing two identical-looking "100"s.
        number = match.group(0) + suffix
        context_match = _METRIC_CONTEXT_WORD.match(tail)
        context = context_match.group(1).lower() if context_match else ""
        results.append((number, _metric_signature(number, context)))
    return results


def _metric_signature(number: str, context: str) -> str:
    """
    The key two metric mentions must share to count as the same figure.

    The context word (see _METRIC_CONTEXT_WORD) stops a bare "12" in two
    unrelated places from reading as a repeat. But for a big, specific
    figure it causes the opposite error: "$20M, 2,932-account portfolio"
    and "$20M+ portfolio" take different context words and stop colliding,
    though a reader plainly sees the same $20M twice. A figure that is
    distinctive on its own -- currency, a magnitude suffix, or 4+ digits --
    therefore keys on the number alone. Small bare integers keep the
    context word, because 3/10/12 genuinely do coincide across unrelated
    facts.
    """
    # "+" is an approximation marker, not part of the figure: "$20M" and
    # "$20M+" are one fact stated twice.
    core = number.lower().rstrip("+")
    digits = re.sub(r"\D", "", core)
    # A 4-digit year clears the digit-count bar but is a date, not a
    # metric -- two bullets naming the same year aren't citing one figure.
    is_year = len(digits) == 4 and 1900 <= int(digits) <= 2099
    distinctive = not is_year and (
        core.startswith("$")
        or core.endswith(("m", "k", "%"))
        or len(digits) >= 4
        or "." in core
    )
    # "$20M" and "20M" are the same figure written two ways.
    core = core.replace("$", "").replace(",", "")
    return core if distinctive else f"{core}|{context}"


def _check_metric_uniqueness(resume_data: dict) -> list[str]:
    violations = []
    summary = _strip_html(resume_data.get("SUMMARY_TEXT", ""))
    bullets = _all_bullets(resume_data)
    summary_signatures = {sig for _, sig in _extract_metric_signatures(summary)}
    seen_in_bullets: dict = {}
    for bullet in bullets:
        # Per-bullet, so a single bullet citing the same figure twice for a
        # legitimate reason ("22% reply rates ... exceeding the 22% industry
        # average") isn't reported against ITSELF -- that produced an
        # "in both X and X" message showing the model one identical string
        # twice, which it cannot act on.
        seen_in_this_bullet = set()
        for number, signature in _extract_metric_signatures(bullet):
            if signature in seen_in_this_bullet:
                continue
            seen_in_this_bullet.add(signature)
            if signature in summary_signatures:
                violations.append(
                    f"Metric '{number}' should appear only once across the resume, but appears in both the Summary and a bullet: {bullet!r}"
                )
            elif signature in seen_in_bullets:
                violations.append(
                    f"Metric '{number}' appears more than once, in both "
                    f"{seen_in_bullets[signature]!r} and {bullet!r}"
                )
            else:
                seen_in_bullets[signature] = bullet
    return violations


def _normalize_metric_for_provenance(number: str) -> str:
    """Comma/whitespace-insensitive form used only for the provenance
    substring check below -- '1,000+' in the bank must still match '1000+'
    if formatting ever drifts, without weakening the uniqueness check above."""
    # "+" is an approximation marker, not part of the figure -- the same
    # rule _metric_signature() applies: "$20M+" restates the bank's "$20M".
    return number.replace(",", "").replace(" ", "").lower().rstrip("+")


def _check_metric_provenance(
    resume_data: dict, bullet_tuples: list[tuple[str, str, str]] | None
) -> list[str]:
    """Every metric-bearing number in an EXPERIENCE bullet must trace back to
    that SAME company's own bullet-bank source text. tailor_resume.md's
    Bullet Rules already say bullets are selected from the pre-audited bank,
    not rewritten -- so a metric absent from that company's real bullets was
    either invented outright or borrowed from an unrelated bullet during
    generation. Observed live 2026-09-04: a Callahan Creek bullet describing
    a self-directed personal JSON project acquired an unrelated "100+
    assets" figure that only ever appeared in a Treering Yearbooks bullet.
    No bullet_tuples means the caller is validating a partial document
    (e.g. polish.py) that never had bank context -- skip rather than flag."""
    if not bullet_tuples:
        return []
    violations = []
    company_metrics: dict[str, set[str]] = {}
    for bullet, company, _tags in bullet_tuples:
        seen = company_metrics.setdefault(_normalize_company(company), set())
        for number, _sig in _extract_metric_signatures(bullet):
            seen.add(_normalize_metric_for_provenance(number))
    for entry in resume_data.get("EXPERIENCE", []):
        company = entry.get("company", "")
        # Same loose matching as _check_role_roster(): the resume carries the
        # KB's spelling ("Element 8 + Strategy, LLC") while the bank carries
        # its own ("Element 8 / Strategy LLC"). An exact lookup found no
        # allowed metrics at all and flagged every real figure as fabricated.
        key = _normalize_company(company)
        allowed = set(company_metrics.get(key, set()))
        if key:
            for bank_key, metrics in company_metrics.items():
                if bank_key and (key in bank_key or bank_key in key):
                    allowed |= metrics
        for achievement in entry.get("achievements", []):
            for number, _sig in _extract_metric_signatures(achievement):
                if _normalize_metric_for_provenance(number) not in allowed:
                    violations.append(
                        f"Metric '{number}' in a {company} bullet does not appear in "
                        f"{company}'s own bullet-bank source -- likely fabricated or "
                        f"borrowed from a different company's bullet: {achievement!r}"
                    )
    return violations


_FOREIGN_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers_in(text: str) -> set[str]:
    """Multi-digit numbers in text, commas stripped. Mirrors
    rewrite_bullets._numbers_in (inlined to avoid import dependency)."""
    out = set()
    for raw in _FOREIGN_NUMBER_RE.findall(str(text or "")):
        n = raw.replace(",", "").rstrip(".")
        if n.endswith(".0"):
            n = n[:-2]
        if len(n.replace(".", "")) >= 2:
            out.add(n)
    return out


def _check_foreign_numbers(
    resume_data: dict, bullet_tuples: list[tuple[str, str, str]] | None
) -> list[str]:
    """Broader complement to _check_metric_provenance: catches multi-digit
    numbers in EXPERIENCE and EDUCATION bullets that don't appear anywhere in
    that company's own bullet-bank source text. Uses the same simple
    number extraction as rewrite_bullets.foreign_numbers() -- wider net than
    _extract_metric_signatures, which excludes compound labels and identifier
    prefixes. Only checks EXPERIENCE bullets (education bullets come from
    fixed_content / profile.yml, not the bullet bank)."""
    if not bullet_tuples:
        return []
    violations = []
    company_numbers: dict[str, set[str]] = {}
    for bullet, company, _tags in bullet_tuples:
        key = _normalize_company(company)
        nums = company_numbers.setdefault(key, set())
        nums |= _numbers_in(bullet)
    for entry in resume_data.get("EXPERIENCE", []):
        company = entry.get("company", "")
        key = _normalize_company(company)
        allowed = set(company_numbers.get(key, set()))
        if key:
            for bank_key, nums in company_numbers.items():
                if bank_key and (key in bank_key or bank_key in key):
                    allowed |= nums
        for bullet_text in entry.get("achievements", []):
            for num in _numbers_in(bullet_text) - allowed:
                violations.append(
                    f"Foreign number '{num}' in a {company} bullet has no "
                    f"source in {company}'s bullet bank: {bullet_text!r}"
                )
    return violations


_TREERING_ONLY_COMPANY_RE = re.compile(
    r"treering|inside sales|alleyoop|\bist\b", re.IGNORECASE
)
# Tools and artifacts Morgan only ever used at Treering / IST (confirmed
# 2026-10-04). The numeric guards can't see these: a Treering-style
# "14-category QA checklist ... sequence library" bullet filed under
# Element 8 vouched for its own "14", and the Mercor "HubSpot and Salesforce
# execution criteria" bullet had no numbers at all. HubSpot was never used in
# any role (self-taught certification only), so it is flagged everywhere here.
_TREERING_ONLY_TERM_RE = re.compile(
    r"\b(?:outreach(?:\.io)?|salesloft|salesforce|hubspot|content committee)\b",
    re.IGNORECASE,
)


def _is_career_break(company: str) -> bool:
    low = company.lower()
    return "career break" in low or "professional development" in low


_MERCOR_COMPANY_RE = re.compile(r"mercor", re.IGNORECASE)
# Mercor was an Aug 2025 AI-training contract; none of this vocabulary
# describes any other role. A Mercor fact in a Treering bullet (RemoteHunter,
# 2026-10-05) is the mirror of the Treering-only guard below.
_MERCOR_ONLY_TERM_RE = re.compile(
    r"system prompts?|training datasets?|annotat\w+|ai[- ]generated|"
    r"\bllms?\b|model outputs?|ai training|rlhf|subject matter experts?",
    re.IGNORECASE,
)


def _check_mercor_only_terms(resume_data: dict) -> list[str]:
    """Flags EXPERIENCE bullets outside Mercor that claim Mercor-only
    AI-training work."""
    violations = []
    for entry in resume_data.get("EXPERIENCE", []):
        company = entry.get("company", "")
        if _MERCOR_COMPANY_RE.search(company) or _is_career_break(company):
            continue
        for bullet in entry.get("achievements", []):
            match = _MERCOR_ONLY_TERM_RE.search(bullet)
            if match:
                violations.append(
                    f"'{match.group(0)}' in {company} bullet is Mercor-only "
                    f"AI-training work, not {company}'s: {bullet!r}"
                )
    return violations


def _check_treering_only_terms(resume_data: dict) -> list[str]:
    """Flags EXPERIENCE bullets outside Treering/IST that claim Treering-only
    tools or governance bodies (Outreach, SalesLoft, Salesforce, HubSpot,
    Content Committee)."""
    violations = []
    for entry in resume_data.get("EXPERIENCE", []):
        company = entry.get("company", "")
        if _TREERING_ONLY_COMPANY_RE.search(company) or _is_career_break(company):
            continue
        for bullet in entry.get("achievements", []):
            match = _TREERING_ONLY_TERM_RE.search(bullet)
            if match:
                violations.append(
                    f"'{match.group(0)}' in {company} bullet was only used at "
                    f"Treering/IST: {bullet!r}"
                )
    return violations


_SELF_TAUGHT_EMPLOYER = "self / profile"
# Named products only: internal capital or a domain suffix (HubSpot, Make.com).
# Plain acronyms and generic skill phrases in the ledger are not tool claims.
_NAMED_TOOL_RE = re.compile(r"^[A-Z][a-z0-9]*[A-Z]\w*$|^[A-Za-z0-9]+\.[a-z]{2,}$")
# Channels and generic words, not software a bullet claims to have operated.
_NOT_A_TOOL_CLAIM = {"linkedin", "macbook", "revops"}


def _self_taught_only_tools(verified_tools_path: str) -> set[str]:
    """Named tools verified_tools.json lists ONLY as self-taught ("Self /
    Profile"): skills-section material, never work history."""
    import json
    import os

    if not os.path.exists(verified_tools_path):
        return set()
    try:
        with open(verified_tools_path, "r", encoding="utf-8") as f:
            tools = json.load(f).get("tools", [])
    except Exception:
        return set()
    self_taught, attributed = set(), set()
    for tool in tools:
        name = str(tool.get("name", "")).strip()
        if str(tool.get("employer", "")).strip().lower() == _SELF_TAUGHT_EMPLOYER:
            if (
                _NAMED_TOOL_RE.match(name)
                and not name.rstrip("s").isupper()
                and name.lower() not in _NOT_A_TOOL_CLAIM
            ):
                self_taught.add(name)
        else:
            attributed.add(name.lower())
    return {name for name in self_taught if name.lower() not in attributed}


_EXPERIENCE_PLACEMENT_RE = re.compile(
    r"hands[- ]on|experience|bullets?|summary|proficien|expert", re.I
)


def recommendations_claiming_self_taught(
    recs: list, verified_tools_path: str
) -> list[str]:
    """Critique recommendations that would put a self-taught tool (HubSpot,
    WordPress) into experience/summary wording. A rec that only mentions the
    Skills section is fine. Deterministic backstop for critique_resume.md,
    which the model ignored on the 2026-10-05 Testeract build."""
    tools = [t.lower() for t in _self_taught_only_tools(verified_tools_path)]
    flagged = []
    for rec in recs:
        text = str(rec)
        names_tool = any(re.search(rf"\b{re.escape(t)}\b", text.lower()) for t in tools)
        if names_tool and _EXPERIENCE_PLACEMENT_RE.search(text):
            flagged.append(rec)
    return flagged


def _check_self_taught_tools_in_experience(
    resume_data: dict,
    bullet_tuples: list[tuple[str, str, str]] | None,
    verified_tools_path: str,
) -> list[str]:
    """Flags EXPERIENCE bullets naming a self-taught-only tool. Such tools may
    appear in Skills (or Summary/Why as learning framing), never as work
    experience. A tool the company's own bank rows already name is let
    through, so a genuinely used tool (e.g. PersistIQ at Treering) isn't
    blocked by a ledger that merely tags it self-taught."""
    tools = _self_taught_only_tools(verified_tools_path)
    if not tools:
        return []
    bank_text: dict[str, str] = {}
    for bullet, company, _tags in bullet_tuples or []:
        key = _normalize_company(company)
        bank_text[key] = bank_text.get(key, "") + " " + str(bullet).lower()
    violations = []
    for entry in resume_data.get("EXPERIENCE", []):
        company = entry.get("company", "")
        if _is_career_break(company):
            continue  # certifications are learning framing, not claimed work
        key = _normalize_company(company)
        vouched = bank_text.get(key, "")
        for bullet in entry.get("achievements", []):
            for tool in tools:
                if re.search(rf"(?<!\w){re.escape(tool)}(?!\w)", bullet, re.I):
                    if tool.lower() in vouched:
                        continue
                    violations.append(
                        f"Self-taught tool '{tool}' in a {company} bullet: self-taught "
                        f"tools belong in Skills only, not work experience: {bullet!r}"
                    )
    return violations


_CLAIMED_EXPERIENCE_RE = re.compile(
    r"\b(used|using|managed|managing|owned|owning|ran|run|running|built|led|leading|"
    r"administered|administer|administering|implemented|implementing|configured|"
    r"configuring|deployed|deploying|launched|launching|drove|driving|automated|"
    r"automating|expert|proficient|proficiency|fluent|fluency|advanced|years? of|"
    r"decade|experience|building|designed|designing|created|creating|engineered|"
    r"maintained|maintaining|operated|operating|executed|executing|hands-on|"
    r"execution|campaigns?|background in|expertise)\b",
    re.I,
)
_LEARNING_FRAME_RE = re.compile(
    r"\b(self-taught|learning|learn|studying|exploring|building depth|certified|"
    r"certification|certificate|goal to|working toward|developing familiarity)\b",
    re.I,
)


def _check_self_taught_claims_in_summary_why(
    resume_data: dict, verified_tools_path: str
) -> list[str]:
    """Flags Summary/Why sentences that name a self-taught-only tool as lived
    experience. Mentioning one is fine under learning framing ("self-taught",
    "certified", "goal to learn"); claiming to have used/managed/built with it,
    or attaching a metric, is not."""
    tools = _self_taught_only_tools(verified_tools_path)
    if not tools:
        return []
    violations = []
    for label, key in (("Summary", "SUMMARY_TEXT"), ("Why section", "WHY_TEXT")):
        # Tags become spaces so "</p><p>" can't fuse two paragraphs into one
        # "sentence" and let a learning word in one excuse a claim in the next.
        text = re.sub(r"<[^>]+>", " ", resume_data.get(key) or "")
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            for tool in tools:
                if not re.search(rf"(?<!\w){re.escape(tool)}(?!\w)", sentence, re.I):
                    continue
                # "HubSpot-certified environments" says she worked inside the
                # tool, so "certified" doesn't excuse it the way a credential does.
                if _LEARNING_FRAME_RE.search(sentence) and not re.search(
                    r"certified\s+environments?", sentence, re.I
                ):
                    continue
                if _CLAIMED_EXPERIENCE_RE.search(sentence) or re.search(
                    r"\d", sentence
                ):
                    violations.append(
                        f"Self-taught tool '{tool}' framed as experience in {label}: "
                        f"use learning framing (self-taught, certified, goal to learn) "
                        f"or drop it -- {sentence[:120]!r}"
                    )
    return violations


def _check_admin_claims_in_prose(resume_data: dict) -> list[str]:
    """Summary, Why and bullets must not claim an admin role no employer
    vouches for ("Salesforce administration", "managing CRM administration").
    The Skills-line check alone left these shipping in a 2026-10-05 Testeract
    build. "Administrative" is a real job family and never matches."""
    vouched = _employer_vouched_admin_terms()
    fields = [
        ("Summary", resume_data.get("SUMMARY_TEXT") or ""),
        ("Why section", resume_data.get("WHY_TEXT") or ""),
    ]
    for role in resume_data.get("EXPERIENCE") or []:
        for bullet in role.get("achievements") or []:
            fields.append(("a bullet", bullet))
    violations = []
    for label, raw in fields:
        text = re.sub(r"<[^>]+>", " ", raw)
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            if not _ADMIN_TITLE_RE.search(sentence):
                continue
            if any(term in sentence.lower() for term in vouched):
                continue
            violations.append(
                f"Admin claim with no employer-vouched admin role in {label}: "
                f"rephrase without 'administration/administrator/Admin' -- "
                f"{sentence[:120]!r}"
            )
    return violations


_RESULT_CLAUSE_RE = re.compile(
    r"\d|\b(?:resulting|result(?:ed)?|reduc\w+|improv\w+|increas\w+|ensur\w+|"
    r"enabl\w+|achiev\w+|earn\w+|award\w+|promot\w+|recruit\w+|nominat\w+|"
    r"offer\w*|hired|streamlin\w+|establish\w*|prevent\w*|before|"
    r"so that|which|to (?:maintain|improve|ensure|support|facilitate|boost|"
    r"prevent|keep|meet|reduce|speed|protect)|maintain\w*|audit-ready|compliance)\b",
    re.IGNORECASE,
)


def task_only_bullets(resume_data: dict) -> list[tuple[str, str]]:
    """(role, bullet) for bullets that only state a task: no figure and no
    result clause. Advisory, not a violation -- a true bullet with no known
    outcome must stay as it is rather than be rewritten into an invented one.
    The fix is to add the real outcome to the bullet bank
    (scripts/enrich_clerical_bullets.py), which the build then draws on."""
    flagged = []
    for role in resume_data.get("EXPERIENCE") or []:
        name = role.get("company") or role.get("title") or ""
        for bullet in role.get("achievements") or []:
            if not _RESULT_CLAUSE_RE.search(re.sub(r"<[^>]+>", " ", bullet)):
                flagged.append((name, bullet))
    return flagged


_CLIENT_LIST_SHARE = 0.5  # fraction of a role's client names a bullet can repeat


def client_list_bullets(resume_data: dict) -> list[tuple[str, str]]:
    """(role, bullet) for bullets that mostly re-list the role's own
    `clients` line. Advisory: the Clients: line already names them, so such
    a bullet spends a slot saying it again instead of what the work was."""
    flagged = []
    for role in resume_data.get("EXPERIENCE") or []:
        clients = [
            c.strip().lower()
            for c in (role.get("clients") or "").split(",")
            if c.strip()
        ]
        if len(clients) < 2:
            continue
        name = role.get("company") or role.get("title") or ""
        for bullet in role.get("achievements") or []:
            text = _strip_html(bullet).lower()
            hits = sum(1 for c in clients if c in text)
            if hits >= 2 and hits / len(clients) >= _CLIENT_LIST_SHARE:
                flagged.append((name, bullet))
    return flagged


_SUMMARY_PHRASE_RE = re.compile(r"\b(resonates? deeply|self[- ]taught)\b", re.I)
_EMPLOYER_SENTENCE_RE = re.compile(
    r"^(?:[A-Z][\w&.'-]*\s+){0,4}(?:is|are)\s+(?:a|an|the)\s+(?:leading|leader|pioneer|"
    r"innovative|premier|fast-growing|mission-driven|company|platform|organization)\b"
    r"|^(?:your|the company's|its) (?:mission|vision|platform|commitment)\b",
    re.I,
)


def check_summary_phrasing(resume_data: dict) -> list[str]:
    """Summary-only advisories (tailor_resume.md's Summary Rules): no
    "resonates deeply", no "self-taught" (learning framing uses other
    words there), and no sentence spent describing the employer. Warnings,
    not violations -- the same non-blocking treatment as
    check_summary_specificity()."""
    raw = _strip_html(resume_data.get("SUMMARY_TEXT", "") or "")
    notes = [
        f"Summary uses {m.group(0)!r} -- reword it"
        for m in _SUMMARY_PHRASE_RE.finditer(raw)
    ]
    for sentence in re.split(r"(?<=[.!?])\s+", raw):
        if _EMPLOYER_SENTENCE_RE.search(sentence.strip()):
            notes.append(
                f"Summary sentence describes the employer instead of the candidate: {sentence.strip()!r}"
            )
    return notes


_NEAR_DUPLICATE_THRESHOLD = 0.75
_MIN_COMPARE_WORDS = 4  # too few words left after the verb to call a duplicate


def _bullet_words(text: str) -> set[str]:
    # Drop the opening verb: the duplicate-verb repair swaps it ("Provided" ->
    # "Fielded") without changing the content, which would otherwise hide the pair.
    return set(re.sub(r"[^\w\s]", "", text.lower()).split()[1:])


def _check_near_duplicate_bullets(resume_data: dict) -> list[str]:
    """Flag pairs of bullets whose word-level Jaccard similarity exceeds
    the threshold -- nearly identical text that a reader would perceive as
    the same accomplishment stated twice."""
    violations = []
    bullets = []
    for container_key, list_key in (
        ("EXPERIENCE", "achievements"),
        ("EDUCATION", "bullets"),
    ):
        for entry in resume_data.get(container_key, []):
            company = entry.get("company", entry.get("school", "?"))
            for b in entry.get(list_key, []):
                bullets.append((b.strip().lstrip("- "), company))
    for i in range(len(bullets)):
        words_i = _bullet_words(bullets[i][0])
        if len(words_i) < _MIN_COMPARE_WORDS:
            continue
        for j in range(i + 1, len(bullets)):
            words_j = _bullet_words(bullets[j][0])
            if len(words_j) < _MIN_COMPARE_WORDS:
                continue
            intersection = len(words_i & words_j)
            union = len(words_i | words_j)
            if union and intersection / union >= _NEAR_DUPLICATE_THRESHOLD:
                violations.append(
                    f"Near-duplicate bullets ({intersection}/{union} words shared): "
                    f"{bullets[i][0]!r} ({bullets[i][1]}) vs {bullets[j][0]!r} ({bullets[j][1]})"
                )
    return violations


_MIGRATED_OBJECT_RE = re.compile(
    r"^migrated\s+(?:and\s+\w+\s+)?(?:(?:the|a|an|\w+(?:'s)?)\s+){0,3}"
    r"(?:data|records|database|databases|crm|systems?|accounts|contacts|content|workflows?)\b",
    re.I,
)
_TEAM_OBJECT_RE = re.compile(
    r"^executed\s+(?:a\s+|the\s+)?(?:[\w-]+\s+){0,2}?"
    r"(?:team|group|pod|reps?|people|staff|managers?)\b",
    re.I,
)


# "Launched" and "Executed" need an object that can be launched or carried
# out. The duplicate-verb fixer swaps from object-blind synonym groups, so it
# checks candidates against this too ("Launched front-office operations").
_LAUNCHED_OBJECT_RE = re.compile(
    r"^launched\s+(?:\S+\s+){0,6}?"
    r"(?:campaigns?|programs?|initiatives?|products?|pilots?|series|newsletters?|"
    r"sequences?|cadences?|websites?|sites?|pages?|features?|events?|webinars?|"
    r"podcasts?|channels?|launch(?:es)?|brands?|services?|tools?|platforms?|apps?|"
    r"pipelines?|playbooks?|courses?|workshops?|offers?|promotions?|tests?|experiments?|"
    r"functions?|committees?|models?|teams?|rebrands?|projects?|strateg(?:y|ies))\b",
    re.I,
)
_EXECUTED_TASKS_RE = re.compile(
    r"^executed\s+(?:\S+\s+){0,4}?(?:tasks?|duties|support)\b",
    re.I,
)


def verb_fit_problem(bullet: str) -> str | None:
    """Returns why the bullet's opening verb doesn't fit its object, or None."""
    text = bullet.strip().lstrip("- ")
    lower = text.lower()
    if lower.startswith("migrated") and not _MIGRATED_OBJECT_RE.search(text):
        return (
            "'Migrated' must describe moving data between systems; use "
            "'Corrected', 'Organized' or 'Consolidated' for documents/files"
        )
    if _TEAM_OBJECT_RE.search(text):
        return "'Executed' must take a plan or campaign, not a team; use 'Led' or 'Managed'"
    if _EXECUTED_TASKS_RE.search(text):
        return (
            "'Executed' must take a plan, campaign or process, not routine tasks; "
            "use 'Processed', 'Handled' or 'Completed'"
        )
    if lower.startswith("launched ") and not _LAUNCHED_OBJECT_RE.search(text):
        return (
            "'Launched' must take a campaign, program or product, not ongoing "
            "operations or a person; use 'Ran', 'Managed' or 'Established'"
        )
    return None


def _check_verb_fit(resume_data: dict) -> list[str]:
    violations = []
    for entry in resume_data.get("EXPERIENCE", []):
        for b in entry.get("achievements", []):
            problem = verb_fit_problem(b)
            if problem:
                text = b.strip().lstrip("- ")
                violations.append(f"{problem}: {text[:100]!r}")
    return violations


def _check_experience_completeness(resume_data: dict) -> list[str]:
    violations = []
    for i, job in enumerate(resume_data.get("EXPERIENCE", [])):
        missing = [f for f in ("title", "company", "period") if not job.get(f)]
        if missing:
            violations.append(
                f"Experience entry {i} is missing required field(s) {missing}: {job!r}"
            )
        if not job.get("achievements"):
            violations.append(
                f"Experience entry {i} ({job.get('company', 'unknown company')!r}) has no achievement bullets"
            )
    return violations


def _normalize_company(name) -> str:
    """Company name reduced to lowercase alphanumerics and single spaces.

    Punctuation is dropped because this project's own sources disagree on it
    for the same employer: `profile.yml` says "Element 8 / Strategy LLC" while
    `cv.md` says "Element 8 + Strategy, LLC". The builder writes the work
    history from the KB, so it emits the KB's spelling -- and a roster check
    that compares punctuation reports a company as missing that is sitting
    right there in the document. That false "missing" then burns the
    validator's limited fix attempts asking for an entry that already exists.
    """
    return " ".join(re.sub(r"[^0-9a-z]+", " ", str(name).casefold()).split())


def _check_role_roster(resume_data: dict, role_roster: list[str]) -> list[str]:
    """Every company the profile declares must have an EXPERIENCE entry.

    Nothing enforced this before, at any layer, and three employers -- Element
    8 / Strategy LLC, VML and Callahan Creek, the entire page-2 work history --
    were silently absent from the shipped resume. The roster reached the model
    as prose only; the one clause that said "every company must appear" lived
    in a schema `description`, and sanitize_schema() strips descriptions before
    they reach the API, so it was never actually sent. Meanwhile
    _check_experience_completeness() validates fields on entries that *are*
    present and structurally cannot see an absent company.

    Matching is deliberately loose -- normalized case/whitespace, and a
    containment test in either direction. The resume legitimately annotates a
    company name the profile states plainly ("Inside Sales Team" in profile.yml
    vs. "Inside Sales Team (Now Alleyoop)" in the document), and an exact-match
    check flags that as missing. That false positive isn't just noise: each one
    consumes an attempt from the validator's 4-attempt fix loop that a genuinely
    absent employer needed. This check exists to catch a company that is *gone*,
    so it should only fire when no entry mentions it at all.

    Situational roles are excluded by the caller: they're conditional by design
    and their absence is correct.
    """
    if not role_roster:
        return []

    present = [
        _normalize_company(job.get("company", ""))
        for job in resume_data.get("EXPERIENCE", [])
    ]
    violations = []
    for company in role_roster:
        needle = _normalize_company(company)
        if not needle:
            continue
        if not any(needle in entry or entry in needle for entry in present if entry):
            violations.append(
                f"Role roster: {company!r} is declared in the profile but has no EXPERIENCE entry"
            )
    return violations


def _check_role_order(resume_data: dict, role_roster: list[str]) -> list[str]:
    """EXPERIENCE entries must appear in the same order as profile.yml's
    roles: list -- that list order is reverse-chronological by each role's
    actual period dates (verified against COMPANY_META / bullet-bank.md),
    so it's a fixed fact like Education's fixed order, not a per-JD
    judgment call the model should be re-deriving every run. Observed
    live: Mercor (08/2025) rendered after Inside Sales Team (10/2015-
    08/2016) and Treering (08/2016-08/2024), even though the roster order
    already had it first.

    Loose matching mirrors _check_role_roster() (title parentheticals like
    "(Now Alleyoop)"). A company missing entirely is _check_role_roster()'s
    job, not this one -- it's simply skipped here so one absence doesn't
    also register as a false order violation.
    """
    if not role_roster:
        return []

    normalized_roster = [_normalize_company(c) for c in role_roster]
    matched_indices = []
    for job in resume_data.get("EXPERIENCE", []):
        entry = _normalize_company(job.get("company", ""))
        if not entry:
            continue
        if "career break" in entry or "professional development" in entry:
            continue
        for i, needle in enumerate(normalized_roster):
            if needle and (needle in entry or entry in needle):
                matched_indices.append(i)
                break

    if matched_indices != sorted(matched_indices):
        return [
            "Work history order: EXPERIENCE entries are not in the profile's "
            "declared reverse-chronological order. Expected order: "
            + ", ".join(role_roster)
        ]
    return []


def _check_bullet_counts(
    resume_data: dict,
    role_bullet_minimums: dict,
    role_bullet_maximums: dict | None = None,
) -> list[str]:
    """Each EXPERIENCE entry must meet its role's min_bullets floor, and --
    for roles that declare one -- stay at or under its max_bullets ceiling,
    both from profile.yml. Same floor build_role_rules_block()'s "Per-Role
    Bullet Count Targets" table already tells the model, with nothing
    checking it was followed. Observed live: Element 8 / Strategy LLC,
    VML, and Callahan Creek each shipped with 2 achievement bullets
    against a declared min_bullets of 3.

    max_bullets is opt-in (most roles have no ceiling, since a role can
    legitimately grow past its target when space allows) -- used for roles
    pinned to an exact count, e.g. Mercor at exactly 2 bullets.

    Loose matching mirrors _check_role_roster() (title parentheticals like
    "(Now Alleyoop)"). A company with no declared minimum/maximum (absent
    from the roster, or the roster wasn't supplied) is skipped for that
    check -- this enforces a floor/ceiling, not presence.
    """
    role_bullet_maximums = role_bullet_maximums or {}
    if not role_bullet_minimums and not role_bullet_maximums:
        return []

    violations = []
    for job in resume_data.get("EXPERIENCE", []):
        entry = _normalize_company(job.get("company", ""))
        if not entry:
            continue
        count = len(job.get("achievements") or [])
        for company, minimum in role_bullet_minimums.items():
            needle = _normalize_company(company)
            if needle and (needle in entry or entry in needle):
                if count < minimum:
                    violations.append(
                        f"Bullet count: {job.get('company')!r} has {count} achievement "
                        f"bullet(s), below its required minimum of {minimum}"
                    )
                break
        for company, maximum in role_bullet_maximums.items():
            needle = _normalize_company(company)
            if needle and (needle in entry or entry in needle):
                if count > maximum:
                    violations.append(
                        f"Bullet count: {job.get('company')!r} has {count} achievement "
                        f"bullet(s), above its required maximum of {maximum}"
                    )
                break
    return violations


def _stem_word(word: str) -> str:
    """Simple deterministic stemmer for inflection matching."""
    w = word.lower().strip()
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("tion") and len(w) > 5:
        return w[:-4]
    if w.endswith("sion") and len(w) > 5:
        return w[:-4]
    if w.endswith("ment") and len(w) > 5:
        return w[:-4]
    if w.endswith("ing") and len(w) > 4:
        return w[:-3]
    if w.endswith("ed") and len(w) > 3:
        return w[:-2]
    if w.endswith("es") and len(w) > 3:
        return w[:-2]
    if w.endswith("s") and not w.endswith("ss") and len(w) > 2:
        return w[:-1]
    return w


def _keyword_matches_haystack(kw: str, haystack: str) -> bool:
    """Checks if a keyword appears in the haystack verbatim, with slash/hyphen normalization,
    plural/singular inflection, or multi-word stem matches."""
    if not kw:
        return False
    kw_raw = kw.lower().strip()
    # 1. Exact word-bounded regex
    if re.search(rf"\b{re.escape(kw_raw)}\b", haystack):
        return True

    # 2. Slash / Hyphen normalization (e.g. B2B/SaaS -> B2B SaaS)
    kw_norm = re.sub(r"[\/\-_]+", " ", kw_raw).strip()
    haystack_norm = re.sub(r"[\/\-_]+", " ", haystack)
    if re.search(rf"\b{re.escape(kw_norm)}\b", haystack_norm):
        return True

    # 3. Word-level stemming and inflection for multi-word or single-word phrases
    kw_words = [w for w in re.split(r"[\s\/\-_]+", kw_raw) if w]
    if not kw_words:
        return False

    if len(kw_words) == 1:
        w = kw_words[0]
        stem = _stem_word(w)
        pattern = (
            rf"\b{re.escape(stem)}[a-z]*\b"
            if len(stem) >= 3
            else rf"\b{re.escape(stem)}\b"
        )
        if re.search(pattern, haystack):
            return True
    else:
        stems = [_stem_word(w) for w in kw_words if len(w) >= 3]
        if stems and all(
            re.search(rf"\b{re.escape(s)}[a-z]*\b", haystack) for s in stems
        ):
            return True

    return False


def check_keyword_coverage(
    resume_data: dict, jd_keywords: dict, ats_match_rules: dict
) -> dict:
    """Deterministic JD-keyword coverage check (B18, phase-9-backlog.md).
    Neither half of this existed before: ats_match.yaml supplied weights
    and thresholds with no extraction/matching logic behind them, and
    extract_keywords.md's Step-1 output (jd_keywords, already computed
    before the builder ever runs) was never routed anywhere to be checked
    against the finished document. This is the matching logic, using
    ats_match.yaml's own threshold bands to report the result.

    Exact & stemmed match: matches keywords verbatim, with slash/hyphen
    normalization, plural/singular inflections, and multi-word stem equivalence.

    Returns a report dict, never a pass/fail violation. A missing keyword
    the candidate genuinely doesn't have is not something the pipeline
    should invent to close the gap, so this is surfaced for a human to
    see, not auto-corrected the way validate()'s violations are."""
    haystack = " ".join(
        [
            _strip_html(resume_data.get("SUMMARY_TEXT", "")),
            _strip_html(resume_data.get("WHY_TEXT", "")),
            " ".join(resume_data.get("SKILLS", [])),
            " ".join(_all_bullets(resume_data)),
            " ".join(job.get("title", "") for job in resume_data.get("EXPERIENCE", [])),
        ]
    ).lower()

    all_keywords = (
        list(jd_keywords.get("tools", []))
        + list(jd_keywords.get("hard_skills", []))
        + list(jd_keywords.get("core_functions", []))
    )
    matched, missing = [], []
    for kw in all_keywords:
        if not kw:
            continue
        if _keyword_matches_haystack(kw, haystack):
            matched.append(kw)
        else:
            missing.append(kw)

    total = len(matched) + len(missing)
    score = round(100 * len(matched) / total) if total else 100

    thresholds = ats_match_rules.get("thresholds", {}) or {}
    if score >= thresholds.get("excellent_match", 85):
        band = "excellent_match"
    elif score >= thresholds.get("good_match", 70):
        band = "good_match"
    elif score >= thresholds.get("weak_match", 50):
        band = "weak_match"
    else:
        band = "poor_match"

    return {"score": score, "band": band, "matched": matched, "missing": missing}


# Size words that stand in for a number. A 2026-09-14 summary said "driving
# significant accuracy improvements" and "reducing processing time
# substantially" while the candidate's own bullets carried the real figures
# (15%, 96%) -- the vagueness hid the strongest evidence on the page.
_VAGUE_MAGNITUDE_RE = re.compile(
    r"\b(significant(?:ly)?|substantial(?:ly)?|dramatic(?:ally)?|considerabl[ey]|"
    r"notabl[ey]|greatly|vastly|massive(?:ly)?|tremendous(?:ly)?|markedly)\b",
    re.IGNORECASE,
)
# Legitimate technical usage, not a stand-in for a figure.
_VAGUE_MAGNITUDE_EXEMPT_RE = re.compile(
    r"\bstatistical(?:ly)?\s+significan|\bsignificant\s+(?:figures|digits)\b"
    r"|\bsignificance\b",
    re.IGNORECASE,
)
# Count words standing in for a real figure ("thousands of schools" where
# the source bullet said "1,578 schools"). Matched against the noun the
# count attaches to, so "thousands of emails" isn't "fixed" with a figure
# about schools.
_COUNT_STANDIN_RE = re.compile(
    r"\b(thousands|hundreds|millions|dozens)\s+of\s+([a-z][a-z-]*)",
    re.IGNORECASE,
)
# A specific figure followed by the noun it quantifies, in the bank's own
# source text ("1,578 schools", "$15.1M portfolio", "100+ districts").
_NUMBER_THEN_NOUN_RE = re.compile(
    r"(\$?\d[\d,.]*[%MK+]?\s+)([a-z][a-z-]*)", re.IGNORECASE
)


def _fold_noun(word: str) -> str | None:
    """Folds plural/singular so 'schools' in the rewrite matches 'schools'
    (or 'school') in the source. Returns None for stopwords that are part of
    the metric syntax rather than a quantified noun ("of", "and", "in")."""
    w = word.lower().rstrip("s")
    if w in {"o", "and", "in", "the", "a", "an", "to", "per", "plus"}:
        return None
    return w


def _check_vague_magnitudes(
    resume_data: dict, bullet_tuples: list[tuple[str, str, str]] | None = None
) -> list[str]:
    """Flags a vague size word in the Summary or a bullet. Soft (see
    orchestrator.partition_violations): the fix loop is asked to replace it
    with the verified figure or a concrete result, but it never fails a build.

    With bullet_tuples, also flags count-stand-ins ("thousands of schools")
    that replaced a figure the company's OWN bullet-bank source carries
    ("1,578 schools") -- a 2026-09-17 sample build swapped the verified
    1,578 for "thousands", hiding the strongest evidence in the bullet.
    Only fires when the source really has the figure and the rewrite really
    lost it; a count-stand-in with no source figure anywhere is legitimate
    vagueness about a genuinely uncounted fact, and "hundreds of companies"
    with no bank context (e.g. a polish.py partial validation) stays
    unflagged."""
    fields = [("Summary", _strip_html(resume_data.get("SUMMARY_TEXT") or ""))]
    fields += [("bullet", b) for b in _all_bullets(resume_data)]
    violations = []
    for label, text in fields:
        if not text:
            continue
        scrubbed = _VAGUE_MAGNITUDE_EXEMPT_RE.sub(" ", text)
        match = _VAGUE_MAGNITUDE_RE.search(scrubbed)
        if match:
            violations.append(
                f"Vague magnitude '{match.group(0)}' in {label}: state the verified figure "
                f"from the candidate's own bullets instead, or describe the concrete result "
                f"-- {text[:90]!r}"
            )

    if bullet_tuples:
        # noun (lowercase, singular/plural-folded) -> display numbers the
        # company's own source bullets attach to it ("1,578 schools").
        source_nouns: dict[str, set[str]] = {}
        for bullet, _company, _tags in bullet_tuples:
            for m in _NUMBER_THEN_NOUN_RE.finditer(bullet):
                noun = _fold_noun(m.group(2))
                if noun:
                    source_nouns.setdefault(noun, set()).add(m.group(1))
        if source_nouns:
            for entry in resume_data.get("EXPERIENCE", []):
                company = entry.get("company", "")
                for achievement in entry.get("achievements", []):
                    for m in _COUNT_STANDIN_RE.finditer(achievement):
                        group_2 = m.group(2)
                        if group_2 is None:
                            continue
                        folded = _fold_noun(group_2)
                        if folded is None:
                            continue
                        figures = source_nouns.get(folded, set())
                        missing = [
                            f for f in figures if f.rstrip("+") not in achievement
                        ]
                        if missing:
                            violations.append(
                                f"Vague count '{m.group(0)}' in a {company} bullet stands in "
                                f"for the verified figure(s) {', '.join(sorted(missing))} from "
                                f"this company's own bullet-bank source -- state the figure "
                                f"instead: {achievement!r}"
                            )
    return violations


def _check_prose_rhythm(resume_data: dict) -> list[str]:
    """Offline stylometry on the resume's PROSE sections (Summary, Why) --
    bullets are one-sentence fragments where sentence rhythm doesn't apply.
    Reuses voice_metrics.py's sentence splitter/stats (the same machinery
    validate_coverletter applies to cover letters), with resume-tuned bars:
    the Summary is only 5 lines, so a monotonous-rhythm flag fires only on
    a clearly uniform sample (< 2.0 words std-dev across 5+ sentences) and
    a run-on flag at the shared 55-word ceiling. Soft -- see
    orchestrator.partition_violations; a nudge toward varied pacing, never
    a failed build."""
    try:
        import voice_metrics
    except ImportError:
        return []

    violations = []
    for label, key in (("Summary", "SUMMARY_TEXT"), ("Why section", "WHY_TEXT")):
        text = _strip_html(resume_data.get(key) or "")
        if not text:
            continue
        sentences = voice_metrics.split_sentences(text)
        if len(sentences) < 5:
            continue
        stats = voice_metrics.compute_sentence_length_stats(sentences)
        if stats["std_dev"] < 2.0:
            violations.append(
                f"Prose rhythm in {label}: sentence lengths are uniform (std-dev "
                f"{stats['std_dev']:.1f} words across {len(sentences)} sentences). Vary pacing -- "
                f"a short punchy sentence alongside a longer one. -- {text[:90]!r}"
            )
        if stats["max"] > 55:
            violations.append(
                f"Prose rhythm in {label}: longest sentence is {stats['max']} words "
                f"(over the 55-word run-on ceiling). Split it. -- {text[:90]!r}"
            )
    return violations


def _check_date_anchors(resume_data: dict) -> list[str]:
    """School-year/calendar/season anchors a bullet never needs ("...raised
    reply rates by X% in the 2020-21 school year") -- the role's period line
    already dates the work, and the qualifier makes a durable achievement
    read as expired. The rewrite path rejects and best_version() bypasses
    its margin for these (see rewrite_bullets.date_anchors); this soft check
    is the final backstop for anchors that reach the resume by any other
    path. Soft, like vague magnitudes."""
    try:
        from rewrite_bullets import date_anchors
    except ImportError:
        return []
    violations = []
    for b in _all_bullets(resume_data):
        anchors = date_anchors(b)
        if anchors:
            violations.append(
                f"Date anchor ({', '.join(anchors)}) in bullet: drop the calendar/school-year "
                f"qualifier -- the role's period line already dates the work; state the "
                f"achievement timelessly -- {b[:90]!r}"
            )
    return violations


def _check_why_filler(resume_data: dict) -> list[str]:
    """The resume's "Why [Company]?" section gets the same filler check as a
    cover letter (filler_phrases.py). Soft, like vague magnitudes."""
    import filler_phrases

    return [
        f"Generic filler line in Why section: {sentence!r} -- replace it with a specific "
        f"fact tied to this company, or cut it."
        for sentence in filler_phrases.filler_sentences(
            resume_data.get("WHY_TEXT") or ""
        )
    ]


_FALLBACK_TOOLS = (
    "outreach.io",
    "outreach",
    "salesforce",
    "salesforce crm",
    "hubspot",
    "vidyard",
    "persistiq",
    "mailchimp",
    "mindnode",
    "canva",
    "google sheets",
    "thnks",
)

# Spellings the model may use for a tool the ledger records under another
# name. Each key is allowed outright; the value is only documentation of
# what it stands for.
_TOOL_SYNONYMS = {
    "sf": "salesforce crm",
    "sfdc": "salesforce crm",
    "salesforce": "salesforce crm",
    "excel": "google sheets / g-connector",
    "google sheet": "google sheets / g-connector",
    "sheets": "google sheets / g-connector",
    "illustrator": "adobe creative suite",
    "photoshop": "adobe creative suite",
    "indesign": "adobe creative suite",
    "html": "html (email)",
    "css": "html (email)",
    "persistiq": "persist",
}


def _verified_tool_terms(verified_tools_path: str) -> set[str]:
    """Every term the profile's verified_tools.json vouches for.

    Falls back to a small built-in list when the ledger is missing, so a
    profile that has not been bootstrapped does not flag every skill.
    """
    import json
    import os

    terms: set[str] = set()
    if not os.path.exists(verified_tools_path):
        return {tool.lower() for tool in _FALLBACK_TOOLS}
    try:
        with open(verified_tools_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        for tool in data.get("tools", []):
            terms.add(tool["name"].lower())
            # Also add category name words
            if tool.get("category"):
                for w in re.split(r"[,;/ \s]+", tool["category"].lower()):
                    if len(w) > 3:
                        terms.add(w)
    except Exception:
        # A malformed ledger must not fail the build: whatever was read
        # before the error still counts as verified.
        pass
    return terms


def _profile_terms(profile_yml_path: str) -> set[str]:
    """Tag names, tag keywords and target-role words from profile.yml."""
    import os

    import profile_paths
    import yaml

    pdata: dict[str, Any] = {}
    if os.path.exists(profile_yml_path):
        try:
            with open(profile_yml_path, "r", encoding="utf-8") as f:
                pdata = yaml.safe_load(f) or {}
        except Exception:
            pdata = {}
    else:
        try:
            pdata = profile_paths.profile_yaml() or {}
        except Exception:
            pdata = {}

    terms: set[str] = set()
    if not pdata:
        return terms
    for tag in pdata.get("tags", []):
        terms.add(tag["name"].lower())
        for kw in tag.get("keywords", []):
            terms.add(kw.lower())
    target_roles = pdata.get("target_roles", {}) or {}
    for role_group in ["primary", "secondary"]:
        for role in target_roles.get(role_group, []):
            for w in role.lower().split():
                if len(w) > 3:
                    terms.add(w)
    return terms


def _term_is_allowed(part: str, allowed_terms: set[str]) -> bool:
    """Whether one skills-line item is vouched for by `allowed_terms`.

    Three widening passes: the exact phrase, the phrase overlapping an
    allowed term in either direction ("salesforce crm" vs. "salesforce"),
    and finally every word of it being allowed on its own.
    """
    if part in allowed_terms:
        return True

    def contains_term(text: str, term: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text) is not None

    for allowed in allowed_terms:
        if contains_term(allowed, part) or contains_term(part, allowed):
            return True
    words = [w.strip("(),./") for w in part.split() if len(w.strip("(),./")) > 2]
    return bool(words) and all(
        w in allowed_terms
        or any(
            contains_term(allowed, w) or contains_term(w, allowed)
            for allowed in allowed_terms
        )
        for w in words
    )


def _skills_line_items(line: str) -> list[tuple[str, str]]:
    """Splits a skills line into (original, normalized) item pairs."""
    # Strip bold header category part e.g. "**Sales Operations:** Salesforce CRM"
    clean_line = re.sub(r"^\*\*.+?\*\*[:\-]?\s*", "", line)
    items = []
    for p in re.split(r"[,;|]", clean_line):
        clean_part = p.strip().strip("[]()\"'").lower()
        if clean_part:
            items.append((p.strip(), clean_part))
    return items


def _check_hallucinated_tools(resume_data: dict) -> list[str]:
    """
    Checks if any skills or tools mentioned in the SKILLS section of the resume are
    not present in the verified tools list or master profile configuration.
    """
    import os

    # Locate knowledge base for the active profile. Previously this called
    # profile_paths.get_kb_dir() -- a function that has never existed
    # (the real one is kb_dir()) -- so the except branch's hardcoded
    # profiles/morgan/knowledge_base fallback fired unconditionally, on
    # every call, for every profile. Harmless only by coincidence, since
    # the sole real profile is named "morgan"; for any other profile this
    # silently validated tools against a different person's knowledge
    # base. Let failures genuinely propagate now -- validating against
    # the wrong profile's data is worse than a loud crash (F3).
    import profile_paths

    kb_dir = profile_paths.kb_dir()

    verified_tools_path = os.path.join(kb_dir, "verified_tools.json")
    profile_yml_path = os.path.join(kb_dir, "profile.yml")

    allowed_terms = {
        # Common general-purpose categories and terms
        "management",
        "strategy",
        "coaching",
        "ops",
        "enablement",
        "onboarding",
        "copywriting",
        "writing",
        "design",
        "brand",
        "voice",
        "tone",
        "analytics",
        "reporting",
        "metrics",
        "training",
        "governance",
        "automation",
        "campaigns",
        "process mapping",
        "diagramming",
        "templates",
        "hygiene",
        "crm",
        "esp",
        "lead generation",
        "prospecting",
        "b2b",
        "lifecycle marketing",
        "customer marketing",
        # Lifecycle and campaign marketing core competencies
        "segmentation",
        "retention",
        "drip",
        "email",
        "lifecycle",
        "marketing",
        "customer",
        "journey",
        "funnel",
        "flow",
        "flows",
        "testing",
        "a/b testing",
        "optimization",
        "acquisition",
        "engagement",
        "nurture",
        "newsletters",
        "trigger",
        "triggers",
        # Design & creative core skills
        "typography",
        "layout",
        "ideation",
        "visual storytelling",
        "presentation design",
        "graphic design",
        "creative direction",
        "brand identity",
        "art direction",
        # AI & modern workflow competencies
        "prompt engineering",
        "prompting",
        "ai",
        "ai-assisted",
        "ai-accelerated",
        "workflow automation",
        "data pipeline design",
        "content transformation",
        # Content strategy competencies
        "content strategy",
        "content marketing",
        "derivative content",
        "content repurposing",
        "editorial calendar",
        "integrated marketing",
        "campaign messaging",
    }

    allowed_terms |= _verified_tool_terms(verified_tools_path)
    allowed_terms |= _profile_terms(profile_yml_path)
    allowed_terms |= set(_TOOL_SYNONYMS)

    violations = []
    for line in resume_data.get("SKILLS", []) or []:
        for orig_part, part in _skills_line_items(line):
            if not _term_is_allowed(part, allowed_terms):
                violations.append(
                    f"Strict Semantic Guardrail: Hallucinated skill or tool detected: {orig_part!r} "
                    f"(not present in verified_tools.json or profile.yml)"
                )

    return violations


def _check_bullet_star_quality(resume_data: dict) -> list[str]:
    """
    Programmatic STAR/XYZ Syntax Quality Grader.
    Scores each EXPERIENCE bullet point on whether it complies with the
    Google XYZ formula (Accomplished [X] as measured by [Y] by doing [Z]) or STAR.
    Requires each experience achievement bullet to have:
      - A strong active verb (e.g. Led, Optimized, Spearheaded) (30 points)
      - A quantified metric or evidence (e.g. 15%, $20K, 12-member, etc.) (40 points)
      - An outcome or causal connector indicating a business result (30 points)
    If the score is below 70, a validation violation is raised.
    """
    active_verbs = {
        "accelerated",
        "accomplished",
        "achieved",
        "acquired",
        "acted",
        "adapted",
        "addressed",
        "administered",
        "advised",
        "advocated",
        "aligned",
        "allocated",
        "analyzed",
        "anchored",
        "answered",
        "anticipated",
        "applied",
        "appointed",
        "appraised",
        "approved",
        "arbitrated",
        "architected",
        "arranged",
        "articulated",
        "assembled",
        "assessed",
        "assigned",
        "assisted",
        "attained",
        "audited",
        "authored",
        "authorized",
        "automated",
        "awarded",
        "balanced",
        "bargained",
        "benchmarked",
        "blended",
        "blocked",
        "bolstered",
        "boosted",
        "bought",
        "branded",
        "bridged",
        "budgeted",
        "built",
        "calculated",
        "calibrated",
        "campaigned",
        "capitalized",
        "captured",
        "carried",
        "cartographed",
        "carved",
        "cataloged",
        "categorized",
        "caught",
        "caused",
        "centralized",
        "certified",
        "chaired",
        "challenged",
        "championed",
        "channeled",
        "charted",
        "checked",
        "chose",
        "chronicled",
        "circulated",
        "cited",
        "clarified",
        "classified",
        "cleared",
        "closed",
        "co-authored",
        "coached",
        "coalesced",
        "collaborated",
        "collated",
        "collected",
        "combined",
        "commanded",
        "commended",
        "commissioned",
        "committed",
        "communicated",
        "compared",
        "compiled",
        "completed",
        "composed",
        "compounded",
        "computed",
        "conceived",
        "conceptualized",
        "conciliated",
        "conducted",
        "conferred",
        "configured",
        "forecasted",
        "formulated",
        "fostered",
        "founded",
        "framed",
        "franchised",
        "fulfilled",
        "funded",
        "gained",
        "gathered",
        "generated",
        "governed",
        "graded",
        "graduated",
        "granted",
        "grew",
        "grouped",
        "guaranteed",
        "guided",
        "halved",
        "handled",
        "harbored",
        "harvested",
        "headed",
        "heightened",
        "helped",
        "heralded",
        "hired",
        "hosted",
        "hypothesized",
        "identified",
        "illustrated",
        "implemented",
        "imported",
        "improved",
        "improvised",
        "increased",
        "indexed",
        "indoctrinated",
        "induced",
        "influenced",
        "informed",
        "infused",
        "initiated",
        "injected",
        "innovated",
        "inspected",
        "inspired",
        "installed",
        "instigated",
        "instituted",
        "instructed",
        "insured",
        "integrated",
        "intended",
        "intensified",
        "interfaced",
        "interpreted",
        "intervened",
        "interviewed",
        "introduced",
        "invented",
        "inventoried",
        "investigated",
        "invested",
        "invigorated",
        "invited",
        "involved",
        "isolated",
        "issued",
        "itemized",
        "joined",
        "journaled",
        "judged",
        "justified",
        "kept",
        "keyed",
        "kindled",
        "launched",
        "lectured",
        "led",
        "licensed",
        "lightened",
        "linked",
        "liquidated",
        "listened",
        "litigated",
        "lobbied",
        "located",
        "logged",
        "lowered",
        "maintained",
        "managed",
        "mapped",
        "marketed",
        "mastered",
        "maximized",
        "measured",
        "mediated",
        "mentored",
        "merged",
        "met",
        "mined",
        "minimized",
        "modeled",
        "moderated",
        "modified",
        "monitored",
        "motivated",
        "mounted",
        "multiplied",
        "navigated",
        "negotiated",
        "nested",
        "netted",
        "neutralized",
        "nominated",
        "normalized",
        "noticed",
        "notified",
        "nurtured",
        "objected",
        "observed",
        "obtained",
        "occupied",
        "offered",
        "officiated",
        "offset",
        "onboarded",
        "opened",
        "operated",
        "orchestrated",
        "ordered",
        "organized",
        "oriented",
        "originated",
        "outperformed",
        "outsourced",
        "overcame",
        "overhauled",
        "oversaw",
        "owned",
        "packaged",
        "paired",
        "paneled",
        "parlayed",
        "participated",
        "partnered",
        "passed",
        "patented",
        "patrolled",
        "penned",
        "perceived",
        "performed",
        "persuaded",
        "phased",
        "piloted",
        "pinpointed",
        "pioneered",
        "placed",
        "planned",
        "played",
        "policed",
        "portrayed",
        "positioned",
        "posted",
        "practiced",
        "predicted",
        "prepared",
        "prescribed",
        "presented",
        "presided",
        "prevented",
        "priced",
        "prioritized",
        "processed",
        "procured",
        "produced",
        "profiled",
        "programmed",
        "projected",
        "promoted",
        "prompted",
        "proofread",
        "propagated",
        "proposed",
        "prosecuted",
        "protected",
        "proved",
        "provided",
        "provisioned",
        "pruned",
        "publicized",
        "published",
        "purchased",
        "pursued",
        "quadrupled",
        "qualified",
        "quantified",
        "quelled",
        "queried",
        "questioned",
        "queued",
        "raised",
        "ranked",
        "rated",
        "reached",
        "realigned",
        "reaped",
        "rebuilt",
        "recalculated",
        "recalled",
        "received",
        "recognized",
        "recommend",
        "recommended",
        "reconciled",
        "recorded",
        "recovered",
        "recruited",
        "rectified",
        "redesigned",
        "redeveloped",
        "reduced",
        "referred",
        "refinanced",
        "refined",
        "reframed",
        "regulated",
        "rehabilitated",
        "reinforced",
        "reintroduced",
        "reinvested",
        "rejuvenated",
        "related",
        "released",
        "relieved",
        "remedied",
        "remodeled",
        "renegotiated",
        "renovated",
        "reorganized",
        "repaired",
        "repatriated",
        "replaced",
        "replied",
        "reported",
        "represented",
        "reproduced",
        "reprogrammed",
        "requested",
        "required",
        "rescued",
        "researched",
        "reserved",
        "resettled",
        "resolved",
        "respected",
        "responded",
        "restored",
        "restructured",
        "retained",
        "retrieved",
        "revamped",
        "revealed",
        "reverenced",
        "reversed",
        "reviewed",
        "revised",
        "revitalized",
        "revived",
        "rewarded",
        "routed",
        "safeguarded",
        "salvaged",
        "saved",
        "scaled",
        "scanned",
        "scheduled",
        "schooled",
        "screened",
        "scrutinized",
        "secured",
        "segmented",
        "selected",
        "sensed",
        "separated",
        "served",
        "serviced",
        "settled",
        "shaded",
        "shaped",
        "shared",
        "shepherded",
        "shielded",
        "shipped",
        "shortened",
        "showed",
        "shrank",
        "sidestepped",
        "signaled",
        "simplified",
        "simulated",
        "singled",
        "sketched",
        "skilled",
        "slashed",
        "smoothed",
        "socialized",
        "sold",
        "solicited",
        "solved",
        "sorted",
        "sourced",
        "sparked",
        "spearheaded",
        "specialized",
        "specified",
        "spectated",
        "spent",
        "spoke",
        "sponsored",
        "spread",
        "stabilized",
        "staffed",
        "staged",
        "standardized",
        "steered",
        "stimulated",
        "stipulated",
        "stopped",
        "strategized",
        "streamlined",
        "strengthened",
        "stressed",
        "structured",
        "studied",
        "subdivided",
        "subcontracted",
        "submitted",
        "substantiated",
        "substituted",
        "subverted",
        "succeeded",
        "suggested",
        "summarized",
        "superseded",
        "supervised",
        "supplied",
        "supported",
        "surpassed",
        "surveyed",
        "swept",
        "symbolized",
        "synergized",
        "synthesized",
        "systematized",
        "tabulated",
        "tackled",
        "tagged",
        "tailored",
        "targeted",
        "taught",
        "teamed",
        "telecasted",
        "tempered",
        "tended",
        "terminated",
        "tested",
        "testified",
        "themed",
        "thickened",
        "thrived",
        "tied",
        "tightened",
        "tolerated",
        "tooled",
        "topographed",
        "traced",
        "tracked",
        "traded",
        "trained",
        "transacted",
        "transcribed",
        "transferred",
        "transformed",
        "translated",
        "transmitted",
        "transported",
        "traversed",
        "treasured",
        "treated",
        "triaged",
        "triggered",
        "trimmed",
        "tripled",
        "troubleshot",
        "turned",
        "tutored",
        "typeset",
        "umpired",
        "uncovered",
        "underwrote",
        "unfolded",
        "unified",
        "united",
        "unleashed",
        "unlocked",
        "unveiled",
        "updated",
        "upgraded",
        "upholstered",
        "urged",
        "ushered",
        "utilized",
        "vacated",
        "validated",
        "valued",
        "vanquished",
        "vectored",
        "veered",
        "ventured",
        "verbalized",
        "verified",
        "versed",
        "vetoed",
        "vetted",
        "viewed",
        "visited",
        "visualized",
        "voiced",
        "volunteered",
        "voted",
        "vouched",
        "waged",
        "waived",
        "walked",
        "wanted",
        "warned",
        "warranted",
        "washed",
        "watched",
        "weathered",
        "weighed",
        "welcomed",
        "welded",
        "whipped",
        "widened",
        "will",
        "winnowed",
        "wired",
        "withdrew",
        "withstood",
        "won",
        "worked",
        "wrote",
        "yielded",
        "zoned",
    }

    result_indicators = [
        "resulting",
        "driving",
        "to increase",
        "to optimize",
        "to boost",
        "to reduce",
        "to scale",
        "boosting",
        "reducing",
        "growing",
        "capturing",
        "securing",
        "generating",
        "delivering",
        "optimizing",
        "expanding",
        "leading to",
        "which led to",
        "to support",
        "to enable",
        "to drive",
        "to facilitate",
        "thereby",
        "saving",
        "exceeding",
        "surpassing",
        "achieving",
        "reclaiming",
        "attaining",
        "outperforming",
        "increasing",
        "optimising",
        "capturing",
        "facilitating",
        "saving",
        "trimming",
        "shaping",
        "streamlining",
        "empowering",
        "enhancing",
    ]

    # A number is the strongest form of XYZ's "as measured by," but it
    # isn't the only legitimate one -- a promotion, a leadership hand-off,
    # or a named stakeholder outcome are real evidence of impact too.
    # Without this, the metric check alone (40 of 100 points) makes it
    # mathematically impossible for any purely qualitative bullet to ever
    # clear the 70-point threshold, regardless of how well-written it is
    # (see docs/review/master_audit_document.md F9).
    QUALITATIVE_EVIDENCE_PHRASES = [
        "promoted to",
        "promoted from",
        "recognized by",
        "recognized for",
        "selected to",
        "selected as",
        "trusted with",
        "trusted to",
        "became the go-to",
        "became a trusted",
        "praised by",
        "praised for",
        "adopted company-wide",
        "adopted org-wide",
        "asked to lead",
        "tapped to lead",
        "handpicked",
        "entrusted with",
        "earned the trust of",
        "rebuilt trust with",
        "restored confidence",
        "chosen to lead",
        "recommended by",
        "nominated for",
        "named as",
        "appointed to",
    ]

    violations = []
    for job in resume_data.get("EXPERIENCE", []):
        company = job.get("company", "unknown company")
        if (
            "career break" in company.lower()
            or "professional development" in company.lower()
        ):
            continue
        for bullet in job.get("achievements", []):
            score = 100
            reasons = []

            # 1. Action Verb check
            verb = opening_verb(bullet)
            if not verb or verb not in active_verbs:
                score -= 30
                reasons.append("no strong past-tense active verb found at start")

            lowered = bullet.lower()

            # 2. Metric or qualitative-evidence check. Only the full
            # 40-point penalty (no metric AND no qualitative evidence)
            # should be enough to fail a bullet on this axis alone; a
            # bullet with strong qualitative evidence of impact costs less.
            metrics = _extract_metric_signatures(bullet)
            has_qualitative_evidence = any(
                phrase in lowered for phrase in QUALITATIVE_EVIDENCE_PHRASES
            )
            if not metrics and not has_qualitative_evidence:
                score -= 40
                reasons.append(
                    "no quantified metric or qualitative evidence of impact found"
                )
            elif not metrics:
                score -= 15
                reasons.append(
                    "no quantified metric (qualitative evidence of impact present)"
                )

            # 3. Outcome / Causal Connector check
            has_outcome = any(indicator in lowered for indicator in result_indicators)
            if not has_outcome:
                score -= 30
                reasons.append("no explicit business outcome or causal connector found")

            if score < 70:
                violations.append(
                    f"STAR/XYZ Quality Grader (Score {score}/100) inside [{company}]: "
                    f"Bullet lacks sufficient STAR structure (reasons: {', '.join(reasons)}). "
                    f"Please reformulate bullet to follow the XYZ format ('Accomplished [X], as measured by [Y], by doing [Z]'): {bullet!r}"
                )
    return violations


def _check_boilerplate_and_cliches(resume_data: dict) -> list[str]:
    """
    Checks for generic AI-sounding clichés and boilerplate phrases that degrade signaling value,
    ensuring Morgan's authentic, bold, systems-driven voice is maintained.
    """
    cliches = [
        "proven track record",
        "results-oriented professional",
        "results-driven professional",
        "highly motivated",
        "passion for innovation",
        "cross-functional collaboration",
        "dynamic team player",
        "strong communication skills",
        "strategic visionary",
        "synergistic approach",
        "leverage my skills",
        "thought leader",
        "out of the box",
        "go-to person",
        "value-add",
        "best-in-class",
        "passionate about",
        "proven track record of",
    ]
    violations = []

    haystacks = (
        [_strip_html(resume_data.get("SUMMARY_TEXT", ""))]
        + resume_data.get("SKILLS", [])
        + [_strip_html(resume_data.get("WHY_TEXT", ""))]
        + _all_bullets(resume_data)
    )

    for text in haystacks:
        lowered = text.lower()
        for phrase in cliches:
            if re.search(rf"\b{re.escape(phrase)}\b", lowered):
                violations.append(
                    f"Voice Authenticity Guardrail: Generic AI cliché phrase '{phrase}' detected. "
                    f"Rewrite with authentic, direct, active-voice descriptions: {text!r}"
                )
    return violations


def _check_demographic_and_age_bias(resume_data: dict) -> list[str]:
    """
    Checks for demographic, age, marital, or non-inclusive bias indicators:
    - Graduation dates older than 15 years in education entries
    - Personal demographic markers (marital status, DOB, children, gender pronouns in non-Why fields)
    - Non-inclusive tech jargon ('rockstar', 'ninja', 'guru', 'wizard', 'man-hours', 'master/slave')
    """
    violations = []

    # 1. Graduation year check (>15 years ago, e.g. < 2011)
    for edu in resume_data.get("EDUCATION", []):
        year_str = edu.get("year", "") or edu.get("period", "")
        years = re.findall(r"\b(19\d{2}|20\d{2})\b", year_str)
        for y in years:
            if int(y) < 2011:
                violations.append(
                    f"Demographic/Age Bias Warning: Education graduation year '{y}' is >15 years old ({edu.get('degree', '')} at {edu.get('institution', '')}). "
                    f"Consider omitting graduation year to prevent subconscious age screening."
                )

    # 2. Demographic and non-inclusive phrasing check
    prohibited_bias_patterns = [
        (r"\b(?:date of birth|dob|born in)\b", "Date of birth declaration detected"),
        (
            r"\b(?:marital status|married|divorced|(?:i am|i'm|currently|status:)\s+single|single (?:mom|dad|mother|father|parent))\b",
            "Marital status declaration detected",
        ),
        (r"\b(?:father of|mother of|children)\b", "Family status declaration detected"),
        (r"\b(?:rockstar|ninja|guru|wizard)\b", "Non-inclusive tech jargon detected"),
        (
            r"\b(?:man-hours|manhours)\b",
            "Gendered phrasing ('man-hours') detected -- use 'person-hours' or 'work-hours'",
        ),
        (
            r"\bmaster/slave\b",
            "Non-inclusive terminology ('master/slave') detected -- use 'primary/replica' or 'leader/follower'",
        ),
    ]

    haystacks = (
        [_strip_html(resume_data.get("SUMMARY_TEXT", ""))]
        + resume_data.get("SKILLS", [])
        + _all_bullets(resume_data)
    )

    for text in haystacks:
        lowered = text.lower()
        for pattern, label in prohibited_bias_patterns:
            if re.search(pattern, lowered):
                violations.append(f"Demographic/Bias Linter: {label} in: {text!r}")

    return violations


def _check_keyword_density_ceiling(
    resume_data: dict, max_density: float = 0.035
) -> list[str]:
    """
    Ensures no single content keyword exceeds the 3.5% density ceiling
    to prevent AI ATS keyword-stuffing penalties.
    """
    STOPWORDS = {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "then",
        "else",
        "when",
        "at",
        "by",
        "for",
        "with",
        "about",
        "against",
        "between",
        "into",
        "through",
        "during",
        "before",
        "after",
        "above",
        "below",
        "to",
        "from",
        "up",
        "down",
        "in",
        "out",
        "on",
        "off",
        "over",
        "under",
        "again",
        "further",
        "then",
        "once",
        "here",
        "there",
        "all",
        "any",
        "both",
        "each",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "no",
        "nor",
        "not",
        "only",
        "own",
        "same",
        "so",
        "than",
        "too",
        "very",
        "s",
        "t",
        "can",
        "will",
        "just",
        "don",
        "should",
        "now",
        "of",
        "as",
        "is",
        "was",
        "are",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "having",
        "do",
        "does",
        "did",
        "doing",
        "across",
        "company",
        "including",
        "per",
    }

    all_texts = (
        [_strip_html(resume_data.get("SUMMARY_TEXT", ""))]
        + [_strip_html(resume_data.get("WHY_TEXT", ""))]
        + resume_data.get("SKILLS", [])
        + _all_bullets(resume_data)
    )
    full_corpus = " ".join(all_texts).lower()
    words = re.findall(r"\b[a-z]{3,}\b", full_corpus)
    if not words:
        return []

    total_words = len(words)
    counts: dict[str, int] = {}
    for w in words:
        if w not in STOPWORDS:
            counts[w] = counts.get(w, 0) + 1

    violations = []
    for word, count in counts.items():
        density = count / total_words
        if density > max_density and count >= 5:
            violations.append(
                f"ATS Keyword Density Ceiling: Keyword '{word}' appears {count} times "
                f"({density:.1%} of {total_words} words), exceeding the {max_density:.1%} natural density limit."
            )
    return violations


def _check_summary_4element_formula(resume_data: dict) -> list[str]:
    """
    Enforces the standard 4-element Professional Summary formula:
    1. Seniority / Experience span (e.g. '8 years', 'Senior', 'Lead')
    2. Professional Title / Discipline (e.g. 'Product Manager', 'Lifecycle Marketer')
    3. Core Skills / Competencies (e.g. 'CRM', 'Go-to-Market', 'Analytics')
    4. Key Achievement / Quantified Outcome (e.g. 'Scaled outreach to 50,000+ contacts')
    """
    raw = resume_data.get("SUMMARY_TEXT", "") or ""
    if not raw:
        return []

    clean_text = _strip_html(raw).strip()
    if not clean_text:
        return []

    missing_elements = []

    # 1. Seniority or Years of Experience
    has_years = bool(
        re.search(
            r"\b(?:\d+\+?\s?(?:years?|yrs?)|senior|lead|principal|staff|director|head|founding)\b",
            clean_text,
            re.IGNORECASE,
        )
    )
    if not has_years:
        missing_elements.append("Years of Experience or Seniority level")

    # 2. Professional Title / Discipline
    has_title = bool(
        re.search(
            r"\b(?:marketer|manager|strategist|engineer|developer|designer|architect|lead|director|specialist|consultant|analyst|producer|writer)\b",
            clean_text,
            re.IGNORECASE,
        )
    )
    if not has_title:
        missing_elements.append("Professional Role/Discipline title")

    # 3. Quantified Impact / Key Result (metric or outcome)
    has_metric = bool(_METRIC_PATTERN.search(clean_text))
    has_outcome = any(
        term in clean_text.lower()
        for term in (
            "scaled",
            "recovered",
            "grew",
            "built",
            "spearheaded",
            "orchestrated",
            "drove",
            "delivered",
            "increased",
            "optimized",
            "reduced",
            "led",
        )
    )
    if not (has_metric or has_outcome):
        missing_elements.append("Key Achievement or Measurable Outcome")

    if missing_elements:
        return [
            f"Professional Summary 4-Element Formula: Summary is missing [{', '.join(missing_elements)}]. "
            f"Expected '[Years/Seniority] + [Discipline] + [Core Skills] + [Key Achievement]': {clean_text!r}"
        ]
    return []


def _check_cross_section_redundancy(
    resume_data: dict, min_gram_words: int = 6
) -> list[str]:
    """
    Detects word sequences (>= 6 words) duplicated across distinct resume sections
    (e.g., verbatim overlap between Summary and an Experience bullet).
    """
    sections = {}

    summary = _strip_html(resume_data.get("SUMMARY_TEXT", "")).strip()
    if summary:
        sections["Summary"] = summary

    why = _strip_html(resume_data.get("WHY_TEXT", "")).strip()
    if why:
        sections["Why"] = why

    bullets = _all_bullets(resume_data)
    if bullets:
        sections["Experience"] = " ".join(bullets)

    # Tokenize each section into normalized words
    section_tokens = {}
    for sec_name, sec_text in sections.items():
        tokens = [w.lower() for w in re.findall(r"\b[a-z0-9]+\b", sec_text)]
        section_tokens[sec_name] = tokens

    # Build n-grams per section
    section_ngrams = {}
    for sec_name, tokens in section_tokens.items():
        ngrams = set()
        for i in range(len(tokens) - min_gram_words + 1):
            ngram = " ".join(tokens[i : i + min_gram_words])
            ngrams.add(ngram)
        section_ngrams[sec_name] = ngrams

    violations = []
    sec_names = list(section_ngrams.keys())
    reported_ngrams = set()

    for i in range(len(sec_names)):
        for j in range(i + 1, len(sec_names)):
            sec_a = sec_names[i]
            sec_b = sec_names[j]
            overlap = section_ngrams[sec_a].intersection(section_ngrams[sec_b])
            for dup in overlap:
                if dup not in reported_ngrams:
                    reported_ngrams.add(dup)
                    violations.append(
                        f"Cross-Section Redundancy Warning: Identical phrase sequence '{dup}' "
                        f"appears in both {sec_a} and {sec_b}. Avoid verbatim repetition across sections."
                    )
    return violations


def validate(
    resume_data: dict,
    style_rules: dict,
    role_roster: list[str] | None = None,
    role_bullet_minimums: dict | None = None,
    enforce_star: bool = False,
    role_bullet_maximums: dict | None = None,
    bullet_tuples: list[tuple[str, str, str]] | None = None,
) -> list[str]:
    """role_roster and role_bullet_minimums/role_bullet_maximums/bullet_tuples
    are optional so callers that legitimately validate a partial document
    (polish.py's single-section edits) aren't forced to supply them; omitting
    any of them skips its checks rather than failing them."""
    violations: list[str] = []
    violations.extend(_check_forbidden_phrases(resume_data, style_rules))
    violations.extend(_check_internal_notes(resume_data))
    violations.extend(_check_forbidden_openers(resume_data, style_rules))
    violations.extend(_check_unique_opening_verbs(resume_data, style_rules))
    violations.extend(_check_tagline_length(resume_data, style_rules))
    violations.extend(_check_bullet_lengths(resume_data, style_rules))
    violations.extend(_check_bullet_widows(resume_data, style_rules))
    violations.extend(_check_skills_line_lengths(resume_data, style_rules))
    violations.extend(_check_skills_title_case(resume_data))
    violations.extend(_check_skills_item_fragments(resume_data))
    violations.extend(_check_thin_skill_categories(resume_data))
    violations.extend(_check_hallucinated_tools(resume_data))
    violations.extend(_check_vague_magnitudes(resume_data, bullet_tuples))
    violations.extend(_check_why_filler(resume_data))
    violations.extend(_check_date_anchors(resume_data))
    violations.extend(_check_prose_rhythm(resume_data))
    violations.extend(
        _check_pronouns_outside_why(
            resume_data,
            summary_first_person=bool(style_rules.get("summary_first_person", False)),
        )
    )
    violations.extend(_check_bullet_trailing_punctuation(resume_data))
    violations.extend(_check_metric_uniqueness(resume_data))
    violations.extend(_check_metric_provenance(resume_data, bullet_tuples))
    violations.extend(_check_foreign_numbers(resume_data, bullet_tuples))
    violations.extend(_check_treering_only_terms(resume_data))
    violations.extend(_check_mercor_only_terms(resume_data))
    import os

    import profile_paths

    violations.extend(
        _check_self_taught_tools_in_experience(
            resume_data,
            bullet_tuples,
            os.path.join(profile_paths.kb_dir(), "verified_tools.json"),
        )
    )
    violations.extend(
        _check_self_taught_claims_in_summary_why(
            resume_data,
            os.path.join(profile_paths.kb_dir(), "verified_tools.json"),
        )
    )
    import claims_ledger

    violations.extend(claims_ledger.check_resume(resume_data))
    violations.extend(_check_admin_claims_in_prose(resume_data))
    violations.extend(_check_near_duplicate_bullets(resume_data))
    violations.extend(_check_verb_fit(resume_data))
    violations.extend(_check_experience_completeness(resume_data))
    violations.extend(_check_role_roster(resume_data, role_roster or []))
    violations.extend(_check_role_order(resume_data, role_roster or []))
    violations.extend(
        _check_bullet_counts(
            resume_data, role_bullet_minimums or {}, role_bullet_maximums or {}
        )
    )
    violations.extend(_check_demographic_and_age_bias(resume_data))
    violations.extend(_check_keyword_density_ceiling(resume_data))
    violations.extend(_check_cross_section_redundancy(resume_data))
    if (
        enforce_star
        or style_rules.get("enforce_star", False)
        or style_rules.get("enforce_summary_formula", False)
    ):
        violations.extend(_check_summary_4element_formula(resume_data))
        violations.extend(_check_bullet_star_quality(resume_data))
        violations.extend(_check_boilerplate_and_cliches(resume_data))
    return violations
