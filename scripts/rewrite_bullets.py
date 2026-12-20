#!/usr/bin/env python3
"""
rewrite_bullets.py  —  CACHE-OPTIMIZED VERSION

Agentic rewrite loop for resume bullets.

Pipeline per bullet:
  1. Pull is_representative=True rows where next_action in (REWRITE, REVIEW)
     from bullet-bank-cluster-map.csv
  2. Rewrite using Gemini, guided by weaknesses + Tags persona + knowledge base context
  3. Re-score using the same rubric as bullet-bank-audited.py
  4. If next_action=KEEP AND manager_test=PASS → write to keeper CSV + update cluster map
     Else pick best version (original vs rewrite) and loop with updated notes
  5. Max 3 attempts per bullet. On failure → status=MANUAL
  6. KEEP bullets already in the cluster map are seeded into the keeper CSV at startup
  7. On restart, bullets whose original text already appears in a prior output run
     OR in bullet-bank-keepers.csv are skipped automatically (resumable runs).

CACHE OPTIMIZATION — three-tier prompt structure:

  Tier 1 — static_prefix  (built ONCE at startup, identical for every bullet)
    profile.yml + verified_facts + verified_tools + verified_projects.
    Placed at the TOP of every contents payload so the API can cache-hit the prefix.

  Tier 2 — segment bundles  (built ONCE per unique company+tags combo)
    CV section excerpt + background summary + Treering evidence (claims,
    screenshot metrics, verified metrics). Warmed by warm_segment_cache() before
    the loop. All bullets sharing the same company+tags pair get the same frozen
    string, maximising per-group prefix reuse.

  Tier 3 — per-bullet tail  (the ONLY part that varies per call)
    Persona descriptor + weaknesses + bullet text. No boilerplate here — all
    output-contract instructions live in the system prompt (Tier 0) so the
    merged Gemma payload starts with an identical, stable header on every call.

Cache observability:
  Every rewrite call logs cachedContentTokenCount from the usage dict returned
  by generate() alongside kb_context length so you can verify provider-side
  cache hits directly.

Knowledge base files loaded at startup:
  - cv.md                          → role section matching bullet's company only
  - user-background-guide.md       → tag-keyed summary
  - profile.yml                    → target roles, superpowers, deal-breakers (trimmed)
  - verified-claims.csv            → tag-filtered rows (Treering bullets only, max 15)
  - extracted-screenshot-metrics.csv → screenshot-sourced metrics (Treering only)
  - verified_facts.json            → 18 high-confidence factual claims
  - verified_metrics.json          → verified numeric metrics
  - verified_projects.json         → verified project descriptions and scopes
  - verified_tools.json            → verified tools Morgan actually used (guards HF002)
  - recruiter_memory_patterns.json → recruiter reading patterns (score prompts only)

Rules loaded at startup (resume-engine/rules/):
  - language_quality.yaml   → weak verbs, buzzwords, AI patterns, verb scoring
  - verb_taxonomy.yaml      → verb library by role category + priority tiers
  - verb_intent_mapping.yaml → maps accomplishment intent → correct verb family
  - hard_failures.yaml      → 7 critical fail conditions (HF001–HF007)
  - truthfulness_rules.yaml → 4 truthfulness tests
  - style_rules.yaml        → style guidance
  - formatting_rules.yaml   → date format and forbidden layout elements

Usage:
  python rewrite_bullets.py                    # process all REWRITE + REVIEW reps
  python rewrite_bullets.py --limit 20         # cap for testing
  python rewrite_bullets.py --dry-run          # print prompts, no API calls
  python rewrite_bullets.py --retry-manual     # re-run all MANUAL bullets
  python rewrite_bullets.py --retry-manual --model gemma-4-31b-it

Outputs (profiles/<profile>/knowledge_base/):
  bullet-bank-cluster-map-updated.csv   updated cluster map with rewrite results
  bullet-bank-keepers.csv               bullets that achieved KEEP + PASS
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from typing import TYPE_CHECKING, Optional, cast

# _LAZY_HEAVY_DEPS -- pandas is imported inside the functions that use it,
# not here. orchestrator.py reaches this module via bullet_feedback on every
# entry point, so a module-level `import pandas` reintroduced the Lite Mode
# crash that removing it from orchestrator.py was meant to fix: plain
# `resume` died at ModuleNotFoundError before printing anything.
# requirements-lite.txt (Android/Termux) omits pandas on purpose.
# (master_audit_document F20.)
import yaml
from pydantic import BaseModel, Field

if TYPE_CHECKING:  # annotations only -- pandas is imported lazily per function
    import pandas as pd

# ---------------------------------------------------------------------------
# PATH RESOLUTION
#
# Layout:
#   resume-builder/          ← PROJECT_ROOT
#     scripts/               ← SCRIPT_DIR  (this file lives here)
#     resume-engine/
#       knowledge_base/
#       rules/
#
# SCRIPT_DIR   = .../resume-builder/scripts
# PROJECT_ROOT = .../resume-builder          (one dirname up, not two)
# ---------------------------------------------------------------------------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))  # resume-builder/scripts
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)  # resume-builder/

if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
import cli_art
import diffline  # noqa: E402
import profile_paths  # noqa: E402
import theme  # noqa: E402

KB_DIR = profile_paths.kb_dir()
RULES_DIR = os.path.join(PROJECT_ROOT, "resume-engine", "rules")
SCORING_DIR = os.path.join(PROJECT_ROOT, "resume-engine", "scoring")

import decision_scoring  # noqa: E402
import gemini_client  # noqa: E402

# orchestrator.py lives in the same scripts/ directory as this file.
# Import GeminiClient only — orchestrator.py has no module-level client object.
from gemini_client import (  # noqa: E402
    SCORING_FALLBACKS,
    GeminiClient,
    SustainedFailureError,
)

CLUSTER_MAP_IN = os.path.join(KB_DIR, "bullet-bank-cluster-map.csv")
CLUSTER_MAP_OUT = os.path.join(KB_DIR, "bullet-bank-cluster-map-updated.csv")
KEEPERS_OUT = os.path.join(KB_DIR, "bullet-bank-keepers.csv")

KB_CV = os.path.join(KB_DIR, "cv.md")
KB_BACKGROUND = os.path.join(KB_DIR, "user-background-guide.md")
KB_PROFILE = os.path.join(KB_DIR, "profile.yml")
KB_VERIFIED_CLAIMS = os.path.join(KB_DIR, "verified-claims.csv")
KB_SCREENSHOT_METRICS = os.path.join(KB_DIR, "extracted-screenshot-metrics.csv")
KB_VERIFIED_FACTS = os.path.join(KB_DIR, "verified_facts.json")
KB_VERIFIED_METRICS = os.path.join(KB_DIR, "verified_metrics.json")
KB_VERIFIED_PROJECTS = os.path.join(KB_DIR, "verified_projects.json")
KB_VERIFIED_TOOLS = os.path.join(KB_DIR, "verified_tools.json")
KB_AUDITED_BANK = os.path.join(KB_DIR, "bullet-bank-keepers-audited.csv")
KB_RECRUITER_PATTERNS = os.path.join(KB_DIR, "recruiter_memory_patterns.json")
KB_VOICE_ANCHORS = os.path.join(KB_DIR, "voice-anchors.md")

# ---------------------------------------------------------------------------
# MODEL STRATEGY
#
# REWRITE_MODEL: gemma-4-31b-it — primary rewrite model. Has the largest
#   free-tier daily quota by a wide margin. rewrite_bullets.py is the
#   highest-volume script in the pipeline (up to 3 API calls per bullet),
#   so using the model with the biggest free allotment here is intentional.
#   rewrite_bullets.py (the masterpiece!) was specifically tuned for Gemma.
#
# REWRITE_FALLBACK_MODEL: gemini-3.5-flash-lite — activated automatically
#   after MAX_REWRITE_PARSE_FAILURES consecutive parse failures on a single
#   bullet. Reliable JSON compliance as a safety net.
#
# SCORE_MODEL: gemini-decision-1 (2026-12-16) -- typed questions answered
#   with probabilities, no text. It replaced gemini-3.1-flash-lite after the
#   line-set comparison; see decision_scoring.py for the evidence, the
#   believability cutoff, and how older 3.1 Flash-Lite scores are handled.
#   No fallback model: a scorer on another scale would decide keep or
#   rewrite against the wrong cutoff, so a failed call raises instead.
# ---------------------------------------------------------------------------
REWRITE_MODEL = "gemma-4-31b-it"
REWRITE_FALLBACK_MODEL = "gemini-3.5-flash-lite"
SCORE_MODEL = decision_scoring.MODEL
MAX_ATTEMPTS = 3
MAX_REWRITE_PARSE_FAILURES = 2
GEMMA_MINIMAL_JSON = True

# best_version(): minimum composite-score win a rewrite needs to displace
# the bank's own bullet. See best_version's docstring for why this exists.
VOICE_CONSERVATION_MARGIN = 5

# Gemma calls use model_fallback=False (see process_bullet) so flash-lite
# never inherits Gemma's slim context via GeminiClient's internal swap.
# That means GeminiClient.generate()'s own max_retries=6 default -- with
# its escalating 8/16/32/64/90/90s backoff -- would burn ~5 minutes of
# guaranteed-fail waiting on any bullet still too large for the 16k TPM
# cap after slimming, before process_bullet()'s own handoff ever fires.
# A tight cap here restores the fast-fail speed the old internal
# 2-consecutive-failure fallback used to provide.
GEMMA_MAX_RETRIES = 2

# Observed failure mode (2026-07-16): with no cap, a model can produce a
# valid answer up front, then degenerate into repeating a phrase (e.g.
# echoing an instruction back at itself) until it exhausts its output
# budget -- one repro hit 65,520 output tokens on a 3-field JSON schema
# that normally needs ~150. The unterminated JSON was unparseable even
# though the real answer was intact near the start (see parse_json's
# salvage fallback in gemini_client.py). This cap bounds the wasted
# tokens/latency on that failure mode; it does not by itself guarantee
# parseable output, since a capped response can still be truncated
# mid-loop -- the salvage fallback is what actually recovers the answer.
REWRITE_MAX_OUTPUT_TOKENS = 2048

# ---------------------------------------------------------------------------
# SLEEP CONSTANTS
# ---------------------------------------------------------------------------
_IS_TEST_OR_CI = (
    os.environ.get("CI") == "true" or os.environ.get("RESUME_BUILDER_TESTING") == "1"
)
SLEEP_BETWEEN_BULLETS = 0 if _IS_TEST_OR_CI else 5
SLEEP_BETWEEN_SCORES = 0 if _IS_TEST_OR_CI else 5
SLEEP_ON_RETRY = 0 if _IS_TEST_OR_CI else 8

CSV_FLUSH_EVERY = 5

SCORE_COLS = [
    "accuracy_score",
    "believability_score",
    "clarity_score",
    "ats_value",
    "manager_test",
    "score_model",
]
NUMERIC_SCORE_COLS = [
    "accuracy_score",
    "believability_score",
    "clarity_score",
    "ats_value",
]
STRING_SCORE_COLS = ["manager_test", "weaknesses", "score_model"]

DONE_STATUSES = {"KEEP", "MANUAL"}
MAX_CLAIMS_ROWS = 12
MAX_GEMMA_FILTER_ROWS = 5  # tighter cap for Gemma's slim tier -- see docs/superpowers/specs/2026-07-15-gemma-slim-context-design.md

# TAG_CONTEXT/BACKGROUND_IDENTITY/BACKGROUND_TAGS/CV_SECTION_KEYWORDS/
# CLAIM_TAG_KEYWORDS/TREERING_KEYWORDS used to be hardcoded here (this
# file predates the engine/profile split and was never updated when
# orchestrator.py's copies were genericized 2026-07-17) -- all per-profile
# now: TAG_CONTEXT/CLAIM_TAG_KEYWORDS come from profile.yml's tags: (see
# _tag_context_map()/_claim_tag_keywords_map() below and
# profile_paths.tags()'s docstring); BACKGROUND_IDENTITY/BACKGROUND_TAGS/
# CV_SECTION_KEYWORDS come from fixed_content.py (see
# profile_paths.fixed_content_module()); the Treering-only deep-evidence
# gate comes from profile.yml's deep_evidence_keywords: (see
# is_deep_evidence_bullet() below).

# ---------------------------------------------------------------------------
# PYDANTIC SCHEMAS
#
# GeminiClient.generate() calls response_schema.model_json_schema() to build
# the responseSchema payload, so the schema argument MUST be a Pydantic model
# class — not a raw dict. These are the two schemas used by rewrite_bullets.py.
# ---------------------------------------------------------------------------


class RewriteOutputSchema(BaseModel):
    rewritten_bullet: str = Field(
        description="Single rewritten resume bullet sentence."
    )
    reasoning: str = Field(default="", description="Explanation of changes made.")
    context_gaps: str = Field(
        default="", description="Missing context that limited the rewrite."
    )


class RewriteOutputMinimalSchema(BaseModel):
    """Minimal schema used for Gemma calls (GEMMA_MINIMAL_JSON=True)."""

    rewritten_bullet: str = Field(
        description="Single rewritten resume bullet sentence."
    )


class ScoreOutputSchema(BaseModel):
    accuracy_score: int = Field(
        description="0-100: specific, grounded, traceable claim"
    )
    believability_score: int = Field(
        description="0-100: would a skeptical hiring manager believe this?"
    )
    clarity_score: int = Field(description="0-100: immediately clear on first read")
    ats_value: int = Field(
        description="0-100: high-value ATS keywords without stuffing"
    )
    manager_test: str = Field(description="Strictly 'PASS' or 'FAIL'")
    weaknesses: str = Field(
        description="Specific explanation of flaws. 'None' if all scores high."
    )
    score_notes: str = Field(
        default="", description="1-2 sentences of overall feedback."
    )


# ---------------------------------------------------------------------------
# RULES LOADER
# ---------------------------------------------------------------------------


def _load_yaml_safe(path: str, label: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        cli_art.console.print(
            f"   {theme.colorize_icon('success')} Rules loaded: {label}", soft_wrap=True
        )
        return data
    except Exception as e:
        cli_art.console.print(
            f"   {theme.colorize_icon('warning')} Could not load rules {label}: {e}",
            soft_wrap=True,
        )
        return {}


def _yaml_to_str(data: dict) -> str:
    try:
        return cast(
            "str", yaml.dump(data, default_flow_style=False, allow_unicode=True).strip()
        )
    except Exception as e:
        cli_art.friendly_warning(
            e,
            "formatting the rules for the AI",
            "falling back to a simpler format, which may lower rewrite quality",
        )
        return str(data)


class RulesBundle:
    def __init__(self, rules_dir: str, scoring_dir: str | None = None):
        cli_art.console.print(
            f"\n{theme.colorize_icon('hint')} Loading rules bundle...", soft_wrap=True
        )

        # scoring_dir defaults to the sibling "scoring" dir next to rules_dir
        # (resume-engine/rules -> resume-engine/scoring), matching every
        # caller in this codebase; only override for tests/custom layouts.
        if scoring_dir is None:
            scoring_dir = os.path.join(os.path.dirname(rules_dir), "scoring")

        lq = _load_yaml_safe(
            os.path.join(rules_dir, "language_quality.yaml"), "language_quality"
        )
        vt = _load_yaml_safe(
            os.path.join(rules_dir, "verb_taxonomy.yaml"), "verb_taxonomy"
        )
        vim = _load_yaml_safe(
            os.path.join(rules_dir, "verb_intent_mapping.yaml"), "verb_intent_mapping"
        )
        hf = _load_yaml_safe(
            os.path.join(rules_dir, "hard_failures.yaml"), "hard_failures"
        )
        tr = _load_yaml_safe(
            os.path.join(rules_dir, "truthfulness_rules.yaml"), "truthfulness_rules"
        )
        sr = _load_yaml_safe(os.path.join(rules_dir, "style_rules.yaml"), "style_rules")
        # manager_test.yaml (full scoring/ rubric — hard_fail_conditions incl.
        # scope_inflation, protected_bullets) and believability.yaml (realism/
        # human_language criteria with worked bad-example patterns) were never
        # loaded here even though audit_bullet_bank.py and orchestrator.py's
        # critique loop both correctly pull them from scoring/ — meaning the
        # rewrite step's own accept/reject judgment ran on a much thinner
        # rubric than everything scoring bullets elsewhere in the pipeline.
        mt = _load_yaml_safe(
            os.path.join(scoring_dir, "manager_test.yaml"), "manager_test (scoring)"
        )
        bel = _load_yaml_safe(
            os.path.join(scoring_dir, "believability.yaml"), "believability"
        )

        # Truthfulness/anti-fabrication guardrails (hard_failures,
        # truthfulness_rules, scope & believability) are identical in both
        # the full and Gemma-slim blocks below -- these are the rules where
        # a miss costs the most (a fabricated or inflated claim reaching a
        # real resume), so they're never candidates for trimming. Only the
        # verb-intent and style-rules payloads vary between variants.
        def _build_rewrite_block(
            verb_intent_data: dict, style_rules_data: dict, style_heading: str
        ) -> str:
            return "\n".join(
                [
                    "=== VERB INTENT MAP ===",
                    "Before choosing a verb, identify the accomplishment intent (creation, implementation,",
                    "optimization, automation, analysis, revenue_generation, training, leadership, etc.)",
                    "and select from the matching preferred_verbs list below.",
                    _yaml_to_str(verb_intent_data),
                    "",
                    "=== VERB TAXONOMY (priority tiers) ===",
                    "Use elite > strong > acceptable. NEVER use verbs in the avoid list.",
                    "Per-bullet exception: when the bullet's own tags (shown in the prompt below) "
                    "match any tag name in archetype_allows.match_tags, the verbs in "
                    "archetype_allows.allowed_from_avoid are acceptable openers for that bullet -- "
                    "for craft/creative work the honest verb IS the plain creation verb. For every "
                    "other bullet the avoid list applies in full.",
                    _yaml_to_str(
                        {
                            "priority_tiers": vt.get("priority_tiers", {}),
                            "avoid": vt.get("avoid", []),
                            "archetype_allows": vt.get("archetype_allows", {}),
                        }
                    ),
                    "",
                    "=== LANGUAGE QUALITY RULES ===",
                    "Flag and replace any weak verbs, buzzwords, or AI-pattern phrases listed below.",
                    "Verb scoring: elite=100, strong=85, acceptable=70, weak=40, generic=20.",
                    _yaml_to_str(
                        {
                            "weak_verbs": lq.get("weak_verbs", {}),
                            "buzzwords": lq.get("buzzwords", {}),
                            "ai_language_patterns": lq.get("ai_language_patterns", {}),
                            "specificity_checks": lq.get("specificity_checks", {}),
                            "final_principle": lq.get("final_principle", ""),
                        }
                    ),
                    "",
                    "=== HARD FAILURE CONDITIONS ===",
                    "Any bullet triggering one of these conditions must be rewritten — do NOT pass it:",
                    _yaml_to_str(hf),
                    "",
                    "=== TRUTHFULNESS RULES ===",
                    "Apply these four tests before finalising any bullet:",
                    _yaml_to_str(tr),
                    "",
                    "=== SCOPE & BELIEVABILITY GUARDRAILS ===",
                    "A rewrite must keep the SAME underlying achievement, scope, ownership, and",
                    "seniority as the original bullet — only the phrasing may improve. Making a bullet",
                    "sound more impressive by inflating scope, ownership, or scale (even without",
                    "inventing a fact) is a hard failure, not a style win. Study the bad-example",
                    "patterns below and never produce phrasing that reads like them:",
                    _yaml_to_str(
                        {
                            "hard_fail_conditions": mt.get("hard_fail_conditions", []),
                            "protected_bullets": mt.get("protected_bullets", []),
                        }
                    ),
                    _yaml_to_str(
                        {
                            "believability_criteria_and_examples": bel.get(
                                "criteria", {}
                            ),
                            "believability_penalties": bel.get("penalties", {}),
                            "context_anchoring": bel.get("context_anchoring", {}),
                        }
                    ),
                    "",
                    style_heading,
                    _yaml_to_str(style_rules_data),
                ]
            )

        self.rewrite_rules_block = _build_rewrite_block(vim, sr, "=== STYLE RULES ===")

        # Gemma-slim variant: gemma-4-31b-it has a 16k TPM cap (confirmed
        # 2026-07-16, not the "unlimited" this account used to have) --
        # the KB static prefix plus the largest per-company segment alone
        # already runs ~10k tokens, leaving only ~4k tokens of headroom
        # for the system prompt before a request exceeds the entire
        # per-minute budget in one shot (verified: Treering [email][brand]
        # at ~16,814 estimated tokens 429'd on every retry across 128s+ of
        # backoff -- not a transient/velocity issue, the request is simply
        # bigger than the whole budget). The full rules block is ~2x that
        # headroom on its own.
        #
        # Cuts below are confined to two categories, NOT to the
        # truthfulness/believability content above:
        #   1. Document-layout rules (typography, page layout, tagline,
        #      skills-section positioning, page-level ATS formatting) --
        #      dead weight for a single bullet-text rewrite regardless of
        #      model; a rewrite call cannot act on "page_count: 2" or
        #      "name_font: DM Serif Display".
        #   2. Verb guidance duplicated elsewhere in this same prompt --
        #      verb_intent_mapping's per-category prose (description +
        #      weak/strong examples) restates what VERB TAXONOMY's
        #      elite/strong tiers and LANGUAGE QUALITY's weak_verbs already
        #      cover structurally; style_rules' domain-organized
        #      verb_upgrades tables (data_and_ops, content_and_comms, etc.)
        #      are the same swap logic VERB INTENT MAP already encodes via
        #      accomplishment-intent -> preferred_verbs.
        def _rule_text(item) -> str:
            # A couple of style_rules.yaml list entries contain an unintended
            # colon (e.g. "Recommended verbs: Architected, Authored, ..."),
            # which YAML parses as a {key: value} dict instead of a plain
            # string like their neighbors. Filtering below needs to match
            # against the text regardless of which shape a given entry took.
            if isinstance(item, dict):
                return next(iter(item.keys()), "")
            return str(item)

        gemma_verb_intent = {
            "intent_categories": {
                intent: {
                    "signals": data.get("signals", []),
                    "preferred_verbs": data.get("preferred_verbs", {}),
                }
                for intent, data in vim.get("intent_categories", {}).items()
            },
            "selection_rules": vim.get("selection_rules", {}),
            "verb_replacements": vim.get("verb_replacements", {}),
            "final_principle": vim.get("final_principle", ""),
        }
        gemma_style_rules = {
            "philosophy": [
                p
                for p in sr.get("philosophy", [])
                if any(
                    kw in _rule_text(p).lower()
                    for kw in (
                        "bullet",
                        "metric",
                        "verb",
                        "cares test",
                        "systems not tasks",
                    )
                )
            ],
            "writing_style": sr.get("writing_style", {}),
            "bullet_structure": sr.get("bullet_structure", {}),
            "verb_rules": [
                r
                for r in sr.get("verb_rules", [])
                if not _rule_text(r).startswith("Recommended verbs")
            ],
            "vague_verbs": sr.get("vague_verbs", []),
            "forbidden_openers": sr.get("forbidden_openers", []),
            "forbidden_phrases": sr.get("forbidden_phrases", []),
            "punctuation_rules": sr.get("punctuation_rules", []),
            "metrics_rules": sr.get("metrics_rules", {}),
            "tool_mention_rules": sr.get("tool_mention_rules", {}),
            "redundancy_rules": sr.get("redundancy_rules", {}),
        }
        self.rewrite_rules_block_gemma = _build_rewrite_block(
            gemma_verb_intent,
            gemma_style_rules,
            "=== STYLE RULES (bullet-level subset) ===",
        )

        self.score_rules_block = "\n".join(
            [
                "=== SCORING CRITERIA ===",
                "",
                "HARD FAILURES (any of these → automatic believability_score <= 50 AND manager_test=FAIL):",
                _yaml_to_str(hf),
                "",
                "VERB SCORING:",
                _yaml_to_str(lq.get("verb_scoring", {})),
                "",
                "LANGUAGE QUALITY — penalise these:",
                _yaml_to_str(
                    {
                        "weak_verbs": lq.get("weak_verbs", {}),
                        "buzzwords": lq.get("buzzwords", {}),
                        "ai_language_patterns": lq.get("ai_language_patterns", {}),
                    }
                ),
                "",
                "TRUTHFULNESS TESTS — fail any bullet that does not pass all four:",
                _yaml_to_str(tr),
                "",
                "MANAGER TEST:",
                _yaml_to_str(lq.get("manager_test", {})),
                "",
                "SCOPE & BELIEVABILITY — a bullet can be technically true and still fail",
                "believability_score if it inflates scope, ownership, or seniority beyond what",
                "the original supported. Any hard_fail_condition below is an automatic",
                "manager_test=FAIL regardless of other scores:",
                _yaml_to_str(mt),
                _yaml_to_str(
                    {
                        "believability_criteria_and_examples": bel.get("criteria", {}),
                        "believability_penalties": bel.get("penalties", {}),
                        "context_anchoring": bel.get("context_anchoring", {}),
                    }
                ),
                "",
                "REDUNDANCY — the bullet's own Role/Company is provided in the input below.",
                "If the bullet's text restates that SAME company's name, or includes an unneeded",
                "specific calendar month/season + year, treat it as a clarity_score and",
                "accuracy_score deduction (adjective_padding-level, not a hard fail) per:",
                _yaml_to_str(sr.get("redundancy_rules", {})),
            ]
        )

        cli_art.console.print(
            f"   {theme.colorize_icon('hint')} Rewrite rules block: {len(self.rewrite_rules_block):,} chars",
            soft_wrap=True,
        )
        cli_art.console.print(
            f"   {theme.colorize_icon('hint')} Gemma rules block (slim): {len(self.rewrite_rules_block_gemma):,} chars",
            soft_wrap=True,
        )
        cli_art.console.print(
            f"   {theme.colorize_icon('hint')} Score rules block:   {len(self.score_rules_block):,} chars\n",
            soft_wrap=True,
        )


# ---------------------------------------------------------------------------
# FILE LOADERS
# ---------------------------------------------------------------------------


def load_text_file(path: str, label: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read().strip()
        cli_art.console.print(
            f"   {theme.colorize_icon('success')} Loaded {label} ({len(content):,} chars)",
            soft_wrap=True,
        )
        return content
    except Exception as e:
        cli_art.console.print(
            f"   {theme.colorize_icon('warning')} Could not load {label}: {e}",
            soft_wrap=True,
        )
        return ""


def load_json_file(path: str, label: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        content = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        cli_art.console.print(
            f"   {theme.colorize_icon('success')} Loaded {label} ({len(content):,} chars)",
            soft_wrap=True,
        )
        return content
    except Exception as e:
        cli_art.console.print(
            f"   {theme.colorize_icon('warning')} Could not load {label}: {e}",
            soft_wrap=True,
        )
        return ""


# Tokens shared by a large share of ledger names, or by nearly every job
# posting, say nothing about any one skill. Without this, a single JD word
# ("marketing") would admit hundreds of unrelated ledger entries.
TOOL_TOKEN_STOPWORDS = frozenset(
    {
        "and",
        "for",
        "the",
        "with",
        "data",
        "team",
        "tools",
        "tool",
        "management",
        "manager",
        "marketing",
        "digital",
        "content",
        "social",
        "media",
        "online",
        "platform",
        "software",
        "system",
        "systems",
        "strategy",
        "analytics",
        "design",
        "web",
        "email",
    }
)


def _all_tokens(text: str) -> set:
    """Every lowercase word token, generic ones included.

    "+", "#" and "." are inside the character class on purpose -- "C++",
    "C#", "Node.js" and "ASP.NET" are single tokens. They are stripped from
    the END, though: sentence punctuation would otherwise ride along, so a
    posting ending "...and Kubernetes." yielded the token "kubernetes." and
    never matched the ledger's "Kubernetes".
    """
    tokens = re.findall(r"[a-z0-9][a-z0-9+#.]{1,}", str(text or "").lower())
    return {
        stripped for stripped in (t.rstrip(".+#") for t in tokens) if len(stripped) >= 3
    }


def tool_tokens(name: str) -> set:
    """The DISTINCTIVE tokens of a name -- generic words removed.

    Used for two things only: deciding whether a name is specific enough
    to match at all, and finding adjacent names. It is deliberately NOT
    what a match is tested with -- see the note in _matches_jd().
    """
    return _all_tokens(name) - TOOL_TOKEN_STOPWORDS


def _matches_jd(name: str, jd_all_tokens: set) -> bool:
    """Whether a posting names this tool.

    Matching tests the COMPLETE token set while requiring at least one
    DISTINCTIVE token. Generic words must still be present when they are
    part of a name -- they are merely not sufficient on their own.

    Getting this wrong is subtle: "analytics" is a stopword, so
    "Adobe Analytics" reduces to {"adobe"}, and testing the distinctive
    set alone let a posting that says only "Adobe" match it -- the exact
    partial match the all-tokens rule exists to prevent. Requiring a
    distinctive token separately is what still keeps a pure-boilerplate
    name like "marketing strategy" from matching everything.
    """
    if not jd_all_tokens:
        return False
    distinctive = tool_tokens(name)
    if not distinctive:
        return False
    return _all_tokens(name) <= jd_all_tokens


def rank_tools_for_prompt(
    tools: list,
    jd_text: str = "",
    attested_names=None,
    max_chars: int | None = None,
    max_rows: int | None = None,
) -> list:
    """Order a verified-tool list by how much it can earn in a screen, and
    cut it to whatever the caller's budget allows.

    Used by EVERY tier that sends tools to a model, so the tiers cannot
    disagree about what matters. Size is only half the point: the tools
    section is the list a rewrite may NAME, so a tool the POSTING asks for
    and the candidate actually has must survive the cut, or the rewrite
    cannot surface the keyword an ATS and a recruiter screen on.

    Priority order, highest first:

    1. JD-matched AND attested -- the posting asks for it and there is
       evidence behind it. The best keyword available.
    2. JD-matched -- the posting asks for it and the ledger verifies it.
       This is the ATS half, and the reason this is not an evidence-only
       filter.
    3. Attested -- backed by evidence even if this posting never names it.
    4. JD-adjacent -- shares a distinctive token with a JD-matched name,
       so "Salesforce" in a posting also admits "Salesforce Marketing
       Cloud". How vendor families and near-miss phrasings get through.
    5. Everything else, in its original order.

    `attested_names` is whatever the CALLER can prove -- the bullet bank
    for a global tier, one employer's own entries for a per-employer one.
    Every name still comes from the candidate's own verified ledger, so
    this only reorders truthful claims; it never invents one.

    Returns the full list, reordered, when no budget is given. Never
    returns an empty list for a non-empty input: an empty tools section
    tells a model it may claim no tools at all, which is a worse failure
    than an oversized prompt (that one merely reroutes to a bigger model).
    """
    entries = [t for t in tools or [] if isinstance(t, dict) and t.get("name")]
    if not entries:
        return list(tools or [])

    attested = set(attested_names or ())
    jd_all = _all_tokens(jd_text)

    jd_matched = set()
    if jd_all:
        for entry in entries:
            if _matches_jd(entry["name"], jd_all):
                jd_matched.add(entry["name"])

    adjacent_tokens = set()
    for name in jd_matched:
        adjacent_tokens |= tool_tokens(name)

    def tier(entry) -> int:
        name = entry["name"]
        in_jd = name in jd_matched
        in_attested = name in attested
        if in_jd and in_attested:
            return 0
        if in_jd:
            return 1
        if in_attested:
            return 2
        if adjacent_tokens and (tool_tokens(name) & adjacent_tokens):
            return 3
        return 4

    ranked = sorted(range(len(entries)), key=lambda i: (tier(entries[i]), i))
    selected = [entries[i] for i in ranked]

    if max_rows is not None and len(selected) > max_rows:
        selected = selected[:max_rows]

    if max_chars is not None and len(compact_tools_text(selected)) > max_chars:
        # Binary search rather than popping one at a time: compact_tools_text
        # is itself O(n^2) (it dedupes names case-insensitively), so a linear
        # trim over a 2,000-entry ledger would call it ~1,200 times.
        lo, hi = 1, len(selected)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if len(compact_tools_text(selected[:mid])) <= max_chars:
                lo = mid
            else:
                hi = mid - 1
        selected = selected[:lo]

    return selected


def compact_tools_text(tools: list) -> str:
    """The tool ledger as the prompt needs it: names, grouped by employer.

    The prompt uses this list as a guard -- never claim a tool not on it --
    and a name is all that guard reads. Serializing whole entries (id,
    category, confidence, use_notes, tr_references) cost ~77k tokens per
    call on a 1,429-tool ledger (2026-09-16): that put every flash-lite
    call near its 250k-per-minute cap and every Gemma call far over its
    16k, so builds crawled on 429s. Names grouped this way are ~10% of it.
    """
    groups: dict = {}
    for entry in tools or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        employer = str(entry.get("employer") or "").strip() or "Any employer"
        names = groups.setdefault(employer, [])
        if name.lower() not in (n.lower() for n in names):
            names.append(name)
    return "\n".join(f"{emp}: {', '.join(names)}" for emp, names in groups.items())


def load_json_entries(path: str, list_key: str) -> list:
    """Loads a KB file shaped like {"_meta": {...}, "<list_key>": [...]}
    and returns the parsed list of entry dicts -- unlike load_json_file,
    which returns a pre-serialized compact JSON string for direct prompt
    injection, this keeps the structure so callers can filter entries."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        entries = data.get(list_key, []) if isinstance(data, dict) else []
        cli_art.console.print(
            f"   {theme.colorize_icon('success')} Loaded {list_key} entries ({len(entries)} rows)",
            soft_wrap=True,
        )
        return entries
    except Exception as e:
        cli_art.console.print(
            f"   {theme.colorize_icon('warning')} Could not load {list_key} entries: {e}",
            soft_wrap=True,
        )
        return []


def trim_profile_yml(raw: str) -> str:
    KEEP_SECTIONS = [
        "target_roles:",
        "archetypes:",
        "narrative:",
        "superpowers:",
        "background_context:",
        "deal_breakers:",
    ]
    STOP_SECTIONS = [
        "industries_of_genuine_fit:",
        "companies_previously_applied:",
        "compensation:",
        "location:",
        "cv:",
        "proof_points:",
        "key_recommendations:",
        "management_evidence:",
    ]
    lines = raw.splitlines()
    result = []
    capturing = False
    for line in lines:
        stripped = line.strip()
        if any(stripped.startswith(s) for s in KEEP_SECTIONS):
            capturing = True
        elif any(stripped.startswith(s) for s in STOP_SECTIONS):
            capturing = False
        if capturing:
            result.append(line)
    return "\n".join(result).strip()


def load_verified_claims(path: str) -> "pd.DataFrame":
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    try:
        df = pd.read_csv(path)
        if "Use in Resume?" in df.columns:
            df = df[df["Use in Resume?"].str.strip().str.lower().str.startswith("yes")]
        cli_art.console.print(
            f"   {theme.colorize_icon('success')} Loaded verified-claims ({len(df)} resume-usable rows)",
            soft_wrap=True,
        )
        return df
    except Exception as e:
        cli_art.console.print(
            f"   {theme.colorize_icon('warning')} Could not load verified-claims: {e}",
            soft_wrap=True,
        )
        return pd.DataFrame()


def load_screenshot_metrics(path: str) -> str:
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    try:
        df = pd.read_csv(path)
        content = df.to_csv(index=False)
        cli_art.console.print(
            f"   {theme.colorize_icon('success')} Loaded screenshot metrics ({len(df)} rows)",
            soft_wrap=True,
        )
        return cast("str", content)
    except Exception as e:
        cli_art.console.print(
            f"   {theme.colorize_icon('warning')} Could not load screenshot metrics: {e}",
            soft_wrap=True,
        )
        return ""


def get_verified_claims_text(df_claims: "pd.DataFrame") -> str:
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    if df_claims.empty:
        return ""
    cols = ["Claim / Finding", "Metric(s)", "Confidence", "Evidence / Detail"]
    available = [c for c in cols if c in df_claims.columns]
    return cast("str", df_claims[available].to_csv(index=False))


def is_deep_evidence_bullet(role_company: str, keywords: list) -> bool:
    """Whether role_company matches profile.yml's deep_evidence_keywords --
    see orchestrator.py's identical function for the full rationale. Empty
    keywords (a profile with no deep-evidence archive) means always False."""
    if not isinstance(role_company, str) or not keywords:
        return False
    rc = role_company.lower()
    return any(kw in rc for kw in keywords)


def _tag_context_map() -> dict:
    """Bracket-tag ("[ops]") -> persona_description, from profile.yml's
    tags: -- see orchestrator.py's identical function."""
    return {f"[{t['name']}]": t["persona_description"] for t in profile_paths.tags()}


def _claim_tag_keywords_map() -> dict:
    """Bracket-tag -> keywords, from profile.yml's tags: -- see
    orchestrator.py's identical function."""
    return {f"[{t['name']}]": (t.get("keywords") or []) for t in profile_paths.tags()}


_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers_in(text: str) -> set:
    """Multi-digit numbers in `text`, commas dropped ("2,933" -> "2933").
    Single digits are ignored: "B2B", "1:1" and "K-12"-style tokens produce
    them constantly, and they are rarely the invented metric."""
    out = set()
    for raw in _NUMBER_RE.findall(str(text or "")):
        n = raw.replace(",", "").rstrip(".")
        if n.endswith(".0"):
            n = n[:-2]
        if len(n.replace(".", "")) >= 2:
            out.add(n)
    return out


def foreign_numbers(rewritten: str, allowed_text: str) -> set:
    """Numbers a rewrite introduced that appear nowhere in `allowed_text`
    (the original bullet plus its own employer's context). A rewrite may
    rephrase, restructure and sharpen, but a number it cannot trace to this
    employer's evidence is either invented or borrowed from another job --
    the 2026-09-13 audit found both, e.g. Treering's "1,578 schools" in
    Mercor and Inside Sales Team bullets."""
    return _numbers_in(rewritten) - _numbers_in(allowed_text)


# Calendar/school-year/season anchors a bullet never needs: the role's
# period line already dates the work, and "38% reply rate across 751
# contacts in the 2020-21 season" reads as if the skill expired with the
# semester. REWRITE_SYSTEM_BASE's rewrite goals already instruct against
# these; this is the deterministic backstop for when a rewrite (or a
# margin-kept bank original) carries one anyway.
# Matches: 2020-21, 2020-2021, 2020/21 (year ranges), Q3 2021, fall 2021.
# Deliberately does NOT match: COVID-19 (2-digit), K-12, 20-30% (no
# 4-digit year head), "$15.1M", "15 years later".
_DATE_ANCHOR_RE = re.compile(
    r"\b(?:19|20)\d{2}\s*[-\u2013\u2014/]\s*\d{2,4}\b"
    r"|\bQ[1-4]\s*(?:19|20)\d{2}\b"
    r"|\b(?:spring|summer|fall|autumn|winter)\s+(?:19|20)\d{2}\b",
    re.IGNORECASE,
)


def date_anchors(text: str) -> list:
    """Returns the calendar/school-year/season anchor substrings in `text`
    ([] when the bullet is clean). Shared by the rewrite rejection path,
    best_version's margin bypass, and validate_resume's soft check."""
    if not text:
        return []
    return [m.group(0) for m in _DATE_ANCHOR_RE.finditer(text)]


def _tool_pattern(name: str):
    return re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)", re.IGNORECASE)


def build_tool_employer_index(tool_names, bank_rows) -> dict:
    """{tool name: employers whose bank bullets mention it}.

    The ledger cannot say where a tool was used -- nearly every entry is
    filed under "Self / Profile" -- but the bullet bank can. All-lowercase
    ledger names ("data quality") are concepts, not tools, and are skipped."""
    names = set()
    for n in tool_names:
        n = str(n or "").strip()
        # Bullets say "Salesforce" where the ledger says "Salesforce CRM".
        for variant in (n, re.sub(r"\s+(CRM|CMS)$", "", n)):
            if len(variant) >= 3 and variant != variant.lower():
                names.add(variant)
    rows = [(str(t or ""), str(c or "")) for t, c in bank_rows if t and c]
    index = {}
    for name in names:
        low = name.lower()
        pat = None
        employers = set()
        for text, company in rows:
            if low in text.lower():
                pat = pat or _tool_pattern(name)
                if pat.search(text):
                    employers.add(company)
        if employers:
            index[name] = employers
    return index


def treering_only_terms(rewritten: str, allowed_text: str, role_company: str) -> set:
    """Treering/IST-only tools or bodies (Outreach, Salesforce, HubSpot, Content
    Committee...) a rewrite introduced under any other employer. Unlike
    foreign_tools(), this does not depend on the bank: a poisoned bank row
    (Mercor's HubSpot, 2026-09-26) makes the bank-derived index vouch for the
    leak. Terms already in the bullet/evidence it was rewritten from pass."""
    from validate_resume import _TREERING_ONLY_COMPANY_RE, _TREERING_ONLY_TERM_RE

    if _TREERING_ONLY_COMPANY_RE.search(role_company or ""):
        return set()
    seen = lambda t: {
        m.group(0).lower() for m in _TREERING_ONLY_TERM_RE.finditer(t or "")
    }
    return seen(rewritten) - seen(allowed_text)


def foreign_tools(
    rewritten: str, allowed_text: str, role_company: str, tool_index: dict
) -> set:
    """Tool names a rewrite introduced that the bank ties only to OTHER
    employers. The numbers check (foreign_numbers) could not see this: a
    2026-09-16 audit found Treering's Salesforce work rewritten under Callahan
    Creek, Mercor, and three other roles with no number to give it away."""
    stray = set()
    rc_tokens = _employer_tokens(role_company)
    text_low = (rewritten or "").lower()
    for name, employers in tool_index.items():
        if name.lower() not in text_low:
            continue
        pat = _tool_pattern(name)
        if not pat.search(rewritten) or pat.search(allowed_text or ""):
            continue
        if any(
            rt in et or et in rt
            for emp in employers
            for et in _employer_tokens(emp)
            for rt in rc_tokens
        ):
            continue
        stray.add(name)
    return stray


def extract_cv_section(cv_text: str, role_company: str) -> str:
    """Narrows cv.md down to just this bullet's own company section, so
    the rewrite prompt (both tiers, but Gemma's 16k TPM budget feels it
    far more) carries one role's worth of resume instead of the whole
    document on every single bullet.

    Two bugs used to make this a no-op for every profile bootstrapped
    through the current pipeline, not just an edge case: (1) it only ever
    matched via fixed_content.py's CV_SECTION_KEYWORDS, a hand-curated
    list that bootstrap_bullet_bank.create_new_profile() scaffolds EMPTY
    for every new profile and nothing ever auto-populates -- so
    matched_heading was always None and this returned the full document,
    unconditionally, on every call. (2) even with that list hand-filled,
    the regex only split on "### " (level 3) headings, but
    bootstrap_profile._assemble_cv_draft() -- the thing that actually
    writes cv.md -- generates "## Title — Company (dates)" (level 2), so
    the split never found a single real boundary either. Confirmed live:
    a real profile's per-bullet Gemma segment was sending its full
    16,030-char cv.md for every company, on every bullet, contributing
    roughly 4,000 tokens per call toward the free tier's 16k Gemma TPM cap.

    Now tries the hand-curated CV_SECTION_KEYWORDS override first (so an
    existing profile's manual entries, e.g. for a nickname the automatic
    match below can't see, still win), then falls back to matching
    role_company directly against each section's own heading line, using
    the same token-normalized comparison filter_projects_by_employer()
    already uses -- so this works out of the box, with no manual setup,
    for any profile whose cv.md was generated the normal way."""
    if not cv_text or not role_company:
        return cv_text

    # Splits on level-2 OR level-3 markdown headings. Bootstrap-generated
    # cv.md uses level 2; level 3 is still supported for a hand-maintained
    # file using that older convention.
    sections = re.split(r"(?=^#{2,3} )", cv_text, flags=re.MULTILINE)

    rc_lower = role_company.lower()
    fixed_content = profile_paths.fixed_content_module()
    matched_heading = None
    for keywords, heading in fixed_content.CV_SECTION_KEYWORDS:
        if any(kw in rc_lower for kw in keywords):
            matched_heading = heading
            break

    # A section's header is its heading line plus the line after it: in a
    # "### Title\n**Company** · Location · Period" block the company sits on
    # line 2, so neither a fixed 60-character window (a long title pushes the
    # company past it) nor the heading line alone ever saw it.
    def _header(section: str) -> str:
        return "\n".join(section.strip().split("\n", 2)[:2]).lower()

    if matched_heading:
        for section in sections:
            if matched_heading.lower() in _header(section):
                return section.strip()

    rc_tokens = _employer_tokens(role_company)
    if rc_tokens:
        for section in sections:
            if any(rt in _header(section) for rt in rc_tokens):
                return section.strip()

    return cv_text


# Which bold subsection headings ("**Leadership & Operations**") inside a
# cv.md role section each bullet tag pulls in. Matched as lowercase
# substrings of the heading, so it works for any profile whose cv.md groups
# a long role into bold-headed subsections, not just one hand-named set.
CV_SUBSECTION_TAG_KEYWORDS = {
    "[mgmt]": ("leadership", "management", "team"),
    "[ops]": ("operations", "systems", "data"),
    "[enablement]": ("enablement", "training"),
    "[content]": ("content",),
    "[writing]": ("content", "writing"),
    "[brand]": ("content", "brand"),
    "[email]": ("campaign", "email", "performance"),
    "[sales]": ("sales", "leadership", "performance"),
    "[design]": ("design", "creative", "content"),
}
# Gemma-only cap on the cv excerpt. Re-measured 2026-10-13: Treering's cv.md
# section grew to 7,067 chars and pushed the worst Gemma segment bundle to
# 20,822 chars against the orchestrator's 16,500 GEMMA_SEGMENT_RESERVE_CHARS;
# everything else in that bundle is ~13,750, so the excerpt gets what's left.
GEMMA_CV_EXCERPT_MAX_CHARS = 2_500

_CV_SUBSECTION_RE = re.compile(r"^\*\*[^*]+\*\*\s*$")


def filter_cv_section_by_tags(
    cv_section: str, tags: str, max_chars: int = GEMMA_CV_EXCERPT_MAX_CHARS
) -> str:
    """Trims one role's cv.md section to the subsections this bullet's tags
    point at, for Gemma's 16k TPM budget. The full section still goes to
    the non-Gemma tier and the builder -- this only decides what Gemma sees.

    Keeps the role's header (title, company, intro), then takes bullets
    round-robin across the matching subsections -- so a two-tag bullet
    gets context for both tags instead of the first tag eating the whole
    budget -- until max_chars. No subsections, or no tag match (e.g.
    [generalist]), falls back to every subsection, still capped."""
    if not cv_section or len(cv_section) <= max_chars:
        return cv_section

    header_lines: list[str] = []
    subsections: list[tuple[str, list[str]]] = []
    for line in cv_section.split("\n"):
        if _CV_SUBSECTION_RE.match(line.strip()):
            subsections.append((line.strip(), []))
        elif subsections:
            if line.strip().startswith("- "):
                subsections[-1][1].append(line.rstrip())
        else:
            header_lines.append(line.rstrip())
    header = "\n".join(header_lines).strip()
    if not subsections:
        return cv_section[:max_chars]

    picked: list[int] = []
    for tag in re.findall(r"\[[^\]]+\]", (tags or "").lower()):
        for kw in CV_SUBSECTION_TAG_KEYWORDS.get(tag, ()):
            for i, (heading, _) in enumerate(subsections):
                if kw in heading.lower() and i not in picked:
                    picked.append(i)
    if not picked:
        picked = list(range(len(subsections)))

    kept: dict[int, list[str]] = {i: [] for i in picked}
    used = len(header) + sum(len(subsections[i][0]) + 2 for i in picked)
    depth = 0
    while True:
        added = False
        for i in picked:
            bullets = subsections[i][1]
            if depth < len(bullets) and used + len(bullets[depth]) + 1 <= max_chars:
                kept[i].append(bullets[depth])
                used += len(bullets[depth]) + 1
                added = True
        if not added:
            break
        depth += 1

    parts = [header] if header else []
    for i in sorted(picked):
        if kept[i]:
            parts.append(subsections[i][0] + "\n" + "\n".join(kept[i]))
    return "\n\n".join(parts)


def filter_claims_by_tags(
    df_claims: "pd.DataFrame", tags: str, max_rows: int = MAX_CLAIMS_ROWS
) -> "pd.DataFrame":
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    if df_claims.empty:
        return df_claims
    tags_lower = tags.lower() if isinstance(tags, str) else ""
    keywords = []
    include_all = False
    for tag, kws in _claim_tag_keywords_map().items():
        if tag in tags_lower:
            if not kws:
                include_all = True
                break
            keywords.extend(kws)
    if include_all or not keywords:
        return df_claims.head(max_rows)
    text_cols = [c for c in df_claims.columns if df_claims[c].dtype == object]
    pattern = "|".join(re.escape(k) for k in keywords)
    mask = (
        df_claims[text_cols]
        .apply(lambda col: col.str.contains(pattern, case=False, na=False))
        .any(axis=1)
    )
    filtered = df_claims[mask]
    if len(filtered) < 3:
        filtered = df_claims.head(max_rows)
    return filtered.head(max_rows)


def _employer_tokens(s: str) -> list:
    """Splits a company/employer string on common multi-name separators
    ("/", "&", "→", "+") into lowercased tokens, dropping fragments too
    short to be a meaningful name (e.g. stray punctuation). Shared by
    filter_projects_by_employer() to compare a bullet's Role/Company
    value (e.g. "Element 8 / Strategy LLC") against a verified_projects.json
    entry's employer value (e.g. "Element 8 → Strategy LLC") despite the
    two files using different separator conventions."""
    return [
        t.strip().lower() for t in re.split(r"[/&→+]", s or "") if len(t.strip()) > 2
    ]


def filter_projects_by_employer(projects: list, role_company: str) -> list:
    """Returns only the verified_projects.json entries whose "employer"
    field actually matches this bullet's own Role/Company -- see the
    root-cause note on _build_static_prefix()/_build_segment_bundle():
    verified_projects.json mixes multiple employers (10 Treering entries,
    1 VML, 1 Element 8/Strategy LLC), so including it whole (or filtering
    it by TAG alone, which matches on subject-matter keyword overlap, not
    company) let another employer's real, verified project detail bleed
    into a bullet under a different company -- e.g. a weak Treering
    bullet's rewrite borrowing the more vivid Strategy LLC brand-identity
    project, producing a bullet that's factually accurate but tagged
    under the wrong employer. Every project record already carries an
    "employer" field; this is the only filter that should ever gate
    verified_projects into a rewrite prompt."""
    rc_tokens = _employer_tokens(role_company)
    if not rc_tokens:
        return []
    matched = []
    for p in projects:
        emp_tokens = _employer_tokens(p.get("employer", ""))
        if any(rt in et or et in rt for rt in rc_tokens for et in emp_tokens):
            matched.append(p)
    return matched


def filter_json_entries_by_tags(entries: list, tags: str, max_rows: int) -> list:
    if not entries:
        return entries
    tags_lower = tags.lower() if isinstance(tags, str) else ""
    keywords = []
    include_all = False
    for tag, kws in _claim_tag_keywords_map().items():
        if tag in tags_lower:
            if not kws:
                include_all = True
                break
            keywords.extend(kws)
    if include_all or not keywords:
        return entries[:max_rows]

    def _entry_matches(entry: dict) -> bool:
        haystack = " ".join(
            str(v) for v in entry.values() if isinstance(v, str)
        ).lower()
        return any(kw in haystack for kw in keywords)

    filtered = [e for e in entries if _entry_matches(e)]
    if len(filtered) < 3:
        filtered = entries[:max_rows]
    return filtered[:max_rows]


def build_background_summary(tags: str) -> str:
    fixed_content = profile_paths.fixed_content_module()
    tags_lower = tags.lower() if isinstance(tags, str) else ""
    sections = [fixed_content.BACKGROUND_IDENTITY]
    for tag, content in fixed_content.BACKGROUND_TAGS.items():
        if tag in tags_lower:
            sections.append(content)
    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# KNOWLEDGE BASE  —  cache-optimised
# ---------------------------------------------------------------------------


class KnowledgeBase:
    def __init__(self):
        cli_art.console.print(
            f"\n{theme.colorize_icon('hint')} Loading knowledge base context...",
            soft_wrap=True,
        )
        self.cv_full = load_text_file(KB_CV, "cv.md")
        self.bg_raw = load_text_file(KB_BACKGROUND, "user-background-guide.md")
        raw_profile = load_text_file(KB_PROFILE, "profile.yml")
        self.profile = trim_profile_yml(raw_profile)
        self.df_claims = load_verified_claims(KB_VERIFIED_CLAIMS)
        self.screenshot_metrics = load_screenshot_metrics(KB_SCREENSHOT_METRICS)
        self.screenshot_df = load_verified_claims(
            KB_SCREENSHOT_METRICS
        )  # same CSV, DataFrame form for Gemma-tier filtering
        self.verified_facts = load_json_file(KB_VERIFIED_FACTS, "verified_facts.json")
        self.verified_metrics = load_json_file(
            KB_VERIFIED_METRICS, "verified_metrics.json"
        )
        self.metrics_entries = load_json_entries(KB_VERIFIED_METRICS, "metrics")
        self.projects_entries = load_json_entries(KB_VERIFIED_PROJECTS, "projects")
        # Parsed-entries forms, for the Gemma-tier filtering below -- kept
        # alongside the pre-serialized load_json_file() strings above,
        # which the FULL (flash-lite) static prefix still uses whole.
        self.facts_entries = load_json_entries(KB_VERIFIED_FACTS, "facts")
        self.tools_entries = load_json_entries(KB_VERIFIED_TOOLS, "tools")
        # Names only -- see compact_tools_text().
        self.verified_tools = compact_tools_text(self.tools_entries)
        self.tool_employers = self._load_tool_employer_index()
        self.recruiter_patterns = load_json_file(
            KB_RECRUITER_PATTERNS, "recruiter_memory_patterns.json"
        )
        self.voice_anchors = load_text_file(KB_VOICE_ANCHORS, "voice-anchors.md")
        self.deep_evidence_keywords = (yaml.safe_load(raw_profile) or {}).get(
            "deep_evidence_keywords"
        ) or []

        cli_art.console.print(
            f"   {theme.colorize_icon('hint')} profile.yml trimmed to {len(self.profile):,} chars",
            soft_wrap=True,
        )

        # Set by a caller that HAS a posting, so per-employer tool lists can
        # be ordered by what it asks for. Empty here by default and that is
        # correct, not an oversight: this class also backs bullet-bank
        # MAINTENANCE (rewrite_bullets.py's CLI, audit_keepers Stage 4),
        # which rewrites the bank generically with no JD in play. Ranking
        # then falls back to evidence-first, still better than file order.
        self.jd_text = ""

        self.static_prefix = self._build_static_prefix()
        cli_art.console.print(
            f"   {theme.colorize_icon('hint')} Static prefix (Tier 1): {len(self.static_prefix):,} chars — shared across ALL bullets",
            soft_wrap=True,
        )

        self.gemma_static_prefix = self._build_gemma_static_prefix()
        cli_art.console.print(
            f"   {theme.colorize_icon('hint')} Gemma static prefix (slim): {len(self.gemma_static_prefix):,} chars — Gemma-only, flash-lite keeps the full tier",
            soft_wrap=True,
        )

        self._segment_cache: dict = {}
        self._gemma_segment_cache: dict = {}
        cli_art.console.print(
            "   ℹ  Call warm_segment_cache(df_map) before starting the rewrite loop.\n",
            soft_wrap=True,
        )

    def _build_static_prefix(self) -> str:
        sections = []
        if self.profile:
            sections.append(
                "=== TARGET ROLES & PROFILE (from profile.yml) ===\n"
                "Use these to understand what roles this bullet needs to appeal to and what to avoid.\n"
                + self.profile
            )
        if self.verified_facts:
            sections.append(
                "=== VERIFIED FACTS (high-confidence claims — use freely) ===\n"
                "These are the only facts about this candidate's career that are evidence-backed.\n"
                "Do NOT invent facts outside this list.\n" + self.verified_facts
            )
        if self.verified_tools:
            sections.append(
                "=== VERIFIED TOOLS (HF002 guard — only claim tools listed here) ===\n"
                "Never claim proficiency with any tool not present in this list.\n"
                + self.verified_tools
            )
        # verified_projects is deliberately NOT included here -- it mixes
        # multiple employers (Treering, VML, Element 8/Strategy LLC), so
        # including it in this prefix (shared identically across every
        # bullet regardless of company) was the actual root cause of
        # cross-company content leaking into rewrites -- see
        # filter_projects_by_employer()'s docstring. It's injected per-bullet
        # in _build_segment_bundle()/_build_gemma_segment_bundle() instead,
        # filtered to the bullet's own employer.
        if self.voice_anchors:
            sections.append(
                "=== VOICE ANCHORS (real past answers, themes and quotes worth echoing) ===\n"
                + self.voice_anchors
            )
        return "\n\n".join(sections)

    def _build_gemma_static_prefix(self) -> str:
        """Slim static tier for Gemma only -- see docs/superpowers/specs/
        2026-07-15-gemma-slim-context-design.md. Keeps only guardrails
        (verified_facts) and voice_anchors (small, directly serves rewrite
        quality). Drops profile.yml entirely -- that's strategic
        career-positioning content, not needed to rewrite a single
        existing bullet.

        verified_tools is deliberately NOT included here -- see
        _build_gemma_segment_bundle(), which injects it per-bullet,
        filtered to that bullet's own employer via
        filter_projects_by_employer() (same function verified_projects
        already uses, and the same reasoning: it mixes multiple
        employers, so including it whole risked the identical
        cross-company leakage verified_projects was already fixed for).

        verified_facts stays here (it has no per-employer field the way
        tools/projects do -- a patent or degree isn't scoped to one job),
        but is capped to MAX_GEMMA_FILTER_ROWS, highest-confidence first,
        rather than included whole. Both verified_facts and verified_tools
        were previously sent in FULL on every single Gemma call with no
        size limit at all -- unlike every other KB source in this class,
        which already gets a per-bullet tag/employer filter capped at
        MAX_GEMMA_FILTER_ROWS. On this profile specifically, verified_facts
        alone (35 entries) ran to roughly 2,700 tokens and verified_tools
        (58 entries) another roughly 1,100 -- resent on every bullet,
        every retry attempt, eating directly into Gemma's 16k TPM free-tier
        cap alongside the rest of the prompt and the output budget."""
        sections = []
        if self.facts_entries:
            confidence_rank = {"high": 0, "medium": 1, "low": 2}
            ranked_facts = sorted(
                self.facts_entries,
                key=lambda f: confidence_rank.get(
                    str(f.get("confidence", "")).lower(), 3
                ),
            )
            capped_facts = ranked_facts[:MAX_GEMMA_FILTER_ROWS]
            sections.append(
                "=== VERIFIED FACTS (high-confidence claims — use freely) ===\n"
                "These are the only facts about this candidate's career that are evidence-backed.\n"
                "Do NOT invent facts outside this list.\n"
                + json.dumps(capped_facts, ensure_ascii=False, separators=(",", ":"))
            )
        if self.voice_anchors:
            sections.append(
                "=== VOICE ANCHORS (real past answers, themes and quotes worth echoing) ===\n"
                + self.voice_anchors
            )
        return "\n\n".join(sections)

    def _build_gemma_segment_bundle(self, role_company: str, tags: str) -> str:
        """Slim segment bundle for Gemma only. cv excerpt and background
        summary are unchanged (already small); verified_projects and, for
        Treering bullets, claims/metrics/screenshots are tag-filtered to
        MAX_GEMMA_FILTER_ROWS instead of included whole or at the looser
        MAX_CLAIMS_ROWS cap.

        verified_projects.json mixes multiple employers (10 Treering
        entries, 1 VML, 1 Element 8/Strategy LLC). This used to filter it
        by TAG alone (no company check), which let Treering-specific
        project detail leak into non-Treering bullets purely on keyword
        overlap (e.g. an "Inside Sales Team" bullet tagged [email] still
        matched Treering's "Outreach.io Platform Rollout" project) --
        gating it behind is_deep_evidence_bullet only patched the symptom
        for Treering-tagged bullets, and as a side effect meant VML/
        Strategy LLC bullets never got their own real project detail
        either, since deep_evidence_keywords is Treering-only. Filtering
        by the project's own "employer" field via
        filter_projects_by_employer() (see its docstring) fixes both: any
        company only ever sees its own projects, and every company with
        real project data gets to use it, not just Treering."""
        sections = []
        # extract_cv_section() returns the WHOLE cv.md when it can't find this
        # company's section. That used to go in as a "CAREER OVERVIEW" -- every
        # other employer's metrics, handed to a rewrite of this one employer's
        # bullet. A 2026-09-13 audit found all 17 Mercor rewrites (Mercor had
        # no cv.md section) had turned into Treering accomplishments this way.
        # No section means no CV context, never someone else's.
        cv_section = extract_cv_section(self.cv_full, role_company)
        if cv_section and cv_section != self.cv_full:
            cv_section = filter_cv_section_by_tags(cv_section, tags)
            sections.append(f"=== ROLE CONTEXT (cv.md excerpt) ===\n{cv_section}")
        bg_summary = build_background_summary(tags)
        if bg_summary:
            sections.append(f"=== BACKGROUND CONTEXT ===\n{bg_summary}")

        filtered_projects = filter_projects_by_employer(
            self.projects_entries, role_company
        )[:MAX_GEMMA_FILTER_ROWS]
        if filtered_projects:
            sections.append(
                f"=== VERIFIED PROJECTS ({role_company} only) ===\n"
                "Use these to add accurate project detail and scope. Do NOT use project "
                "detail from any other employer, even if it seems more impressive.\n"
                + json.dumps(
                    filtered_projects, ensure_ascii=False, separators=(",", ":")
                )
            )

        # filter_projects_by_employer() only actually looks at an
        # "employer" field -- verified_tools.json entries have the exact
        # same {name, employer} shape as verified_projects.json ones, so
        # this is a real reuse, not a misnomer. Same reasoning as the
        # projects filter above: without this, verified_tools was sent in
        # FULL (all 58 entries on this profile) in the Gemma STATIC
        # prefix, uncapped, on every single call -- see
        # _build_gemma_static_prefix()'s docstring.
        # Ranked by what THIS posting asks for before the cap, not sliced
        # in file order: employer scoping decides WHICH tools may be
        # claimed (a truthfulness rule -- another employer's tool here is
        # the cross-company contamination foreign_numbers() exists to
        # catch), and the JD decides which of them are worth the five
        # slots. Previously whichever five came first in the file won,
        # which is unrelated to what the posting screens on.
        filtered_tools = rank_tools_for_prompt(
            filter_projects_by_employer(self.tools_entries, role_company),
            jd_text=self.jd_text,
            attested_names=set(self.tool_employers or {}),
            max_rows=MAX_GEMMA_FILTER_ROWS,
        )
        if filtered_tools:
            sections.append(
                f"=== VERIFIED TOOLS ({role_company} only, HF002 guard) ===\n"
                "Never claim proficiency with any tool not present in this list.\n"
                + json.dumps(filtered_tools, ensure_ascii=False, separators=(",", ":"))
            )

        if is_deep_evidence_bullet(role_company, self.deep_evidence_keywords):
            filtered_claims = filter_claims_by_tags(
                self.df_claims, tags, max_rows=MAX_GEMMA_FILTER_ROWS
            )
            claims_text = get_verified_claims_text(filtered_claims)
            if claims_text:
                sections.append(
                    f"=== VERIFIED CLAIMS & METRICS ({role_company} — resume-usable, tag-filtered) ===\n"
                    "Use these to inject real, verified metrics where appropriate. "
                    "Do NOT use metrics marked Medium or Low confidence as hard facts.\n"
                    + claims_text
                )
            filtered_screenshots = filter_claims_by_tags(
                self.screenshot_df, tags, max_rows=MAX_GEMMA_FILTER_ROWS
            )
            if not filtered_screenshots.empty:
                sections.append(
                    "=== SCREENSHOT-SOURCED METRICS (tag-filtered) ===\n"
                    + filtered_screenshots.to_csv(index=False)
                )
            filtered_metrics = filter_json_entries_by_tags(
                self.metrics_entries, tags, MAX_GEMMA_FILTER_ROWS
            )
            if filtered_metrics:
                sections.append(
                    "=== VERIFIED METRICS (authoritative — tag-filtered) ===\n"
                    f"These are the ONLY numeric metrics that may be cited as hard facts in {role_company} bullets.\n"
                    + json.dumps(
                        filtered_metrics, ensure_ascii=False, separators=(",", ":")
                    )
                )
        return "\n\n".join(sections)

    def _build_segment_bundle(self, role_company: str, tags: str) -> str:
        sections = []
        # extract_cv_section() returns the WHOLE cv.md when it can't find this
        # company's section. That used to go in as a "CAREER OVERVIEW" -- every
        # other employer's metrics, handed to a rewrite of this one employer's
        # bullet. A 2026-09-13 audit found all 17 Mercor rewrites (Mercor had
        # no cv.md section) had turned into Treering accomplishments this way.
        # No section means no CV context, never someone else's.
        cv_section = extract_cv_section(self.cv_full, role_company)
        if cv_section and cv_section != self.cv_full:
            sections.append(f"=== ROLE CONTEXT (cv.md excerpt) ===\n{cv_section}")
        bg_summary = build_background_summary(tags)
        if bg_summary:
            sections.append(f"=== BACKGROUND CONTEXT ===\n{bg_summary}")

        filtered_projects = filter_projects_by_employer(
            self.projects_entries, role_company
        )
        if filtered_projects:
            sections.append(
                f"=== VERIFIED PROJECTS ({role_company} only) ===\n"
                "Use these to add accurate project detail and scope. Do NOT use project "
                "detail from any other employer, even if it seems more impressive.\n"
                + json.dumps(
                    filtered_projects, ensure_ascii=False, separators=(",", ":")
                )
            )

        if is_deep_evidence_bullet(role_company, self.deep_evidence_keywords):
            filtered_claims = filter_claims_by_tags(self.df_claims, tags)
            claims_text = get_verified_claims_text(filtered_claims)
            if claims_text:
                sections.append(
                    f"=== VERIFIED CLAIMS & METRICS ({role_company} — resume-usable, tag-filtered) ===\n"
                    "Use these to inject real, verified metrics where appropriate. "
                    "Do NOT use metrics marked Medium or Low confidence as hard facts.\n"
                    + claims_text
                )
            if self.screenshot_metrics:
                sections.append(
                    f"=== SCREENSHOT-SOURCED METRICS ===\n{self.screenshot_metrics}"
                )
            if self.verified_metrics:
                sections.append(
                    "=== VERIFIED METRICS (authoritative — use these numbers, not guesses) ===\n"
                    f"These are the ONLY numeric metrics that may be cited as hard facts in {role_company} bullets.\n"
                    + self.verified_metrics
                )
        return "\n\n".join(sections)

    @staticmethod
    def _normalize_tags(tags_str: str) -> str:
        """Normalize tag string by sorting individual tags alphabetically.
        '[email][content]' and '[content][email]' both normalize to '[content][email]'.
        """
        tag_list = re.findall(r"\[([^\]]+)\]", tags_str)
        return "".join(f"[{tag}]" for tag in sorted(tag_list))

    def warm_segment_cache(self, df: "pd.DataFrame") -> None:
        # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
        import pandas as pd

        self._segment_cache = {}
        self._gemma_segment_cache = {}
        raw_pairs = df[["Role / Company", "Tags"]].drop_duplicates()
        # Normalize tags and deduplicate (same company+tags in different order become one cache entry)
        unique_pairs = {
            (str(row["Role / Company"]), self._normalize_tags(str(row["Tags"])))
            for _, row in raw_pairs.iterrows()
        }
        pairs = sorted(unique_pairs)
        cli_art.console.print(
            f"\n{theme.colorize_icon('hint')} Warming segment cache for {len(pairs)} unique (company, tags) combos...",
            soft_wrap=True,
        )
        for rc, tags in pairs:
            bundle = self._build_segment_bundle(rc, tags)
            self._segment_cache[(rc, tags)] = bundle
            gemma_bundle = self._build_gemma_segment_bundle(rc, tags)
            self._gemma_segment_cache[(rc, tags)] = gemma_bundle
            deep_evidence_flag = (
                " [+claims]"
                if is_deep_evidence_bullet(rc, self.deep_evidence_keywords)
                else ""
            )
            cli_art.console.print(
                f"   {theme.colorize_icon('hint')} ({rc[:30]!r}, {tags[:40]!r}) → {len(bundle):,} chars{deep_evidence_flag} (Gemma: {len(gemma_bundle):,} chars)",
                soft_wrap=True,
            )
        cli_art.console.print(
            f"   {theme.colorize_icon('success')} {len(self._segment_cache)} segment bundles ready.\n",
            soft_wrap=True,
        )

    def context_block_for_bullet(self, role_company: str, tags: str) -> str:
        normalized_tags = self._normalize_tags(tags)
        key = (role_company, normalized_tags)
        if key not in self._segment_cache:
            cli_art.console.print(
                f"   {theme.colorize_icon('warning')} Cache miss for {key} — building segment on demand.",
                soft_wrap=True,
            )
            self._segment_cache[key] = self._build_segment_bundle(
                role_company, normalized_tags
            )
        segment = self._segment_cache[key]
        return f"{self.static_prefix}\n\n{segment}" if segment else self.static_prefix

    def context_block_for_bullet_gemma(self, role_company: str, tags: str) -> str:
        normalized_tags = self._normalize_tags(tags)
        key = (role_company, normalized_tags)
        if key not in self._gemma_segment_cache:
            cli_art.console.print(
                f"   {theme.colorize_icon('warning')} Gemma cache miss for {key} — building segment on demand.",
                soft_wrap=True,
            )
            self._gemma_segment_cache[key] = self._build_gemma_segment_bundle(
                role_company, normalized_tags
            )
        segment = self._gemma_segment_cache[key]
        return (
            f"{self.gemma_static_prefix}\n\n{segment}"
            if segment
            else self.gemma_static_prefix
        )

    def _load_tool_employer_index(self) -> dict:
        try:
            import pandas as pd

            bank = pd.read_csv(KB_AUDITED_BANK, dtype=str).fillna("")
            rows = zip(bank["Bullet Point"], bank["Role / Company"])
        except Exception:
            return {}
        return build_tool_employer_index(
            [t.get("name") for t in self.tools_entries if isinstance(t, dict)], rows
        )

    def company_scoped_context(self, role_company: str, tags: str) -> str:
        """The part of a bullet's rewrite context that is about its OWN
        employer (cv.md section, that employer's projects and, for
        deep-evidence roles, its metrics) -- context_block_for_bullet()
        minus the static prefix every bullet shares. This is the evidence a
        rewrite's numbers must come from; see foreign_numbers()."""
        full = self.context_block_for_bullet(role_company, tags)
        if full.startswith(self.static_prefix):
            return full[len(self.static_prefix) :]
        return full

    def recruiter_context_block(self) -> str:
        if not self.recruiter_patterns:
            return ""
        return cast(
            str,
            "=== RECRUITER READING PATTERNS (what hiring managers notice first) ===\n"
            "Use these patterns to calibrate believability and manager_test scoring.\n"
            + self.recruiter_patterns,
        )


# ---------------------------------------------------------------------------
# SYSTEM PROMPTS
# ---------------------------------------------------------------------------

REWRITE_SYSTEM_BASE = """\
You are an industry-leading resume writer specialising in B2B SaaS and marketing careers.

Output rules — apply without exception:
- Your response must begin with {{ and end with }}. No other characters before or after.
- Raw JSON only. No markdown fences, no preamble, no commentary, no labels, no explanations.
- Do not repeat, echo, or paraphrase any part of the input.
- "rewritten_bullet" must be a single resume bullet sentence, never a list.

JSON shape (full schema):
{{"rewritten_bullet": "", "reasoning": "", "context_gaps": ""}}

Minimal schema (Gemma / minimal mode — used when instructed):
{{"rewritten_bullet": ""}}

Rewrite goals:
- Pass the manager test: a hiring manager scanning quickly should understand what was done,
  how it was done, and why it mattered.
- Improve clarity, specificity, and ATS value.
- Sound human and believable, not inflated or AI-written.
- Use a strong past-tense action verb.
- Stay under 30 words where possible; never exceed 40 words.
- Use only information supported by the provided context.
- Use only metrics verified in the provided context.
- Do not invent scope, ownership, tools, or results.
- Do not anchor achievements to school years, calendar dates, or seasons (e.g. "in the
  2020-21 school year", "during Q3") — the role's period line already carries the
  timeframe. Drop such qualifiers entirely rather than rewording them.
- Do not append filler purpose clauses ("ensuring optimal performance and accuracy",
  "to support high-value campaign execution") — end on the concrete outcome instead.

If the context is not strong enough to support an improved claim, keep the rewrite
conservative and explain the limitation in context_gaps.

{rules_block}
"""

SCORE_SYSTEM_BASE = """\
You are a resume quality auditor. Score the following resume bullet on five dimensions.
Respond ONLY with valid JSON, no markdown fences:
{{
  "accuracy_score": <0-100 int>,
  "believability_score": <0-100 int>,
  "clarity_score": <0-100 int>,
  "ats_value": <0-100 int>,
  "manager_test": <"PASS" or "FAIL">,
  "weaknesses": "",
  "score_notes": "<1-2 sentences of overall feedback>"
}}

{rules_block}

{recruiter_block}
"""


def build_system_prompts(rules: RulesBundle, kb: KnowledgeBase) -> tuple:
    rewrite_system = REWRITE_SYSTEM_BASE.format(rules_block=rules.rewrite_rules_block)
    rewrite_system_gemma = REWRITE_SYSTEM_BASE.format(
        rules_block=rules.rewrite_rules_block_gemma
    )
    score_system = SCORE_SYSTEM_BASE.format(
        rules_block=rules.score_rules_block,
        recruiter_block=kb.recruiter_context_block(),
    )
    cli_art.console.print(
        f"   {theme.colorize_icon('hint')}  Rewrite system prompt: {len(rewrite_system):,} chars (stable across ALL calls)",
        soft_wrap=True,
    )
    cli_art.console.print(
        f"   {theme.colorize_icon('hint')}  Gemma rewrite system prompt (slim): {len(rewrite_system_gemma):,} chars",
        soft_wrap=True,
    )
    cli_art.console.print(
        f"   {theme.colorize_icon('hint')} Score system prompt:   {len(score_system):,} chars",
        soft_wrap=True,
    )
    return rewrite_system, rewrite_system_gemma, score_system


# ---------------------------------------------------------------------------
# PERSONA HELPER
# ---------------------------------------------------------------------------


def persona_context(tags: str) -> str:
    tag_context = _tag_context_map()
    if not isinstance(tags, str) or not tags.strip():
        return "this candidate's target roles"
    parts = [tag_context[tag] for tag in tag_context if tag in tags.lower()]
    return ", ".join(parts) if parts else "this candidate's target roles"


# ---------------------------------------------------------------------------
# PROMPT BUILDER  (Tier 3 — per-bullet tail only)
# ---------------------------------------------------------------------------


def build_rewrite_prompt(
    bullet: str,
    tags: str,
    weaknesses: str,
    kb_context: str,
    attempt: int,
    prev_scores: dict | None = None,
    minimal_schema: bool = False,
) -> str:
    persona = persona_context(tags)
    weakness_text = (
        weaknesses.strip()
        if weaknesses and weaknesses.strip()
        else "Improve clarity, specificity, and believability."
    )

    parts = []

    if kb_context:
        parts.extend(
            [
                "Use only supported facts from this context:",
                kb_context,
                "",
            ]
        )

    parts.extend(
        [
            f"Rewrite this bullet for {persona} roles.",
            f"Bullet tags: {tags or '(none)'} -- used by the VERB TAXONOMY's archetype_allows exception.",
            f"Known weaknesses to fix: {weakness_text}",
            f"Bullet to rewrite: {bullet}",
        ]
    )

    if minimal_schema:
        parts.extend(["", 'Output JSON: {"rewritten_bullet":""}'])
    else:
        parts.extend(
            [
                "",
                'Output JSON: {"rewritten_bullet":"","reasoning":"","context_gaps":""}',
            ]
        )

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# CACHE-HIT LOGGING HELPER
# ---------------------------------------------------------------------------


def _log_cache_stats(usage: dict, kb_context_chars: int, attempt: int) -> None:
    if not isinstance(usage, dict):
        usage = {}

    prompt_tokens = usage.get("promptTokenCount", 0)
    output_tokens = usage.get("candidatesTokenCount", 0)
    total_tokens = usage.get("totalTokenCount", 0)
    cached_tokens = usage.get("cachedContentTokenCount", 0)

    token_part = f"prompt: {prompt_tokens:,} | output: {output_tokens:,} | total: {total_tokens:,}"

    if cached_tokens and cached_tokens > 0:
        cli_art.console.print(
            f"   {theme.colorize_icon('hint')} tokens — {token_part} | {theme.colorize_icon('hint')} cached: {cached_tokens:,}",
            soft_wrap=True,
        )
    else:
        cli_art.console.print(
            f"   {theme.colorize_icon('hint')} tokens — {token_part}", soft_wrap=True
        )


# ---------------------------------------------------------------------------
# SCORING
# ---------------------------------------------------------------------------


def score_bullet(
    bullet: str,
    tags: str,
    score_system: str,
    role_company: str = "",
    dry_run: bool = False,
) -> dict:
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    if dry_run:
        return {
            "accuracy_score": 90,
            "believability_score": 90,
            "clarity_score": 90,
            "ats_value": 90,
            "manager_test": "PASS",
            "weaknesses": "",
            "score_notes": "dry-run",
            "score_model": SCORE_MODEL,
        }

    scores = decision_scoring.score(
        bullet, role_company, persona_context(tags), score_system
    )
    time.sleep(SLEEP_BETWEEN_SCORES)
    for col in NUMERIC_SCORE_COLS:
        scores[col] = pd.to_numeric(scores.get(col), errors="coerce")
    return scores


def _is_meaningful_weakness(text: str) -> bool:
    t = str(text or "").strip().lower()
    return t not in (
        "",
        "none",
        "nan",
        "n/a",
        "no major weaknesses",
        "no significant weaknesses",
    )


def decide_action(scores: dict) -> str:
    """KEEP / REVIEW / REWRITE / NEEDS_AUDIT.

    Decision 1 scores (score_model set) use decision_scoring.decide(); the
    thresholds below are for the bank's older 3.1 Flash-Lite scores, which
    sit on a different scale and carry no score_model.
    """
    if decision_scoring.is_decision_scored(scores):
        return decision_scoring.decide(scores)

    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    mgr = str(scores.get("manager_test", "")).strip().upper()
    accuracy = pd.to_numeric(scores.get("accuracy_score"), errors="coerce")
    believability = pd.to_numeric(scores.get("believability_score"), errors="coerce")
    clarity = pd.to_numeric(scores.get("clarity_score"), errors="coerce")
    ats_value = pd.to_numeric(scores.get("ats_value"), errors="coerce")
    weaknesses = str(scores.get("weaknesses", "")).strip()

    if pd.isna(accuracy) and pd.isna(believability):
        return "NEEDS_AUDIT"
    if mgr == "FAIL":
        return "REWRITE"
    if pd.notna(believability) and believability < 80:
        return "REWRITE"
    if pd.notna(accuracy) and accuracy < 85:
        return "REWRITE"

    strong_keep = (
        mgr == "PASS"
        and pd.notna(accuracy)
        and accuracy >= 90
        and pd.notna(believability)
        and believability >= 88
        and pd.notna(clarity)
        and clarity >= 85
    )
    if strong_keep:
        return "KEEP"
    if _is_meaningful_weakness(weaknesses):
        return "REVIEW"
    if pd.notna(ats_value) and ats_value < 75:
        return "REVIEW"
    return "KEEP"


def is_keeper(scores: dict) -> bool:
    """Decision 1's manager test barely separated true from false bullets
    (0.55), so for its scores the believability cutoff alone decides."""
    if decision_scoring.is_decision_scored(scores):
        return decide_action(scores) == "KEEP"
    return (
        decide_action(scores) == "KEEP"
        and str(scores.get("manager_test", "")).strip().upper() == "PASS"
    )


def best_version(
    original_bullet: str,
    original_scores: dict,
    rewritten_bullet: str,
    rewritten_scores: dict,
) -> tuple:
    decision_pair = [
        decision_scoring.is_decision_scored(s)
        for s in (original_scores, rewritten_scores)
    ]
    if decision_pair[0] != decision_pair[1]:
        # Different scales; process_bullet rescores the original first.
        raise ValueError("best_version() needs both versions scored by the same model")
    margin = (
        decision_scoring.REWRITE_WIN_MARGIN
        if decision_pair[0]
        else VOICE_CONSERVATION_MARGIN
    )

    def composite(s):
        if decision_pair[0]:
            return decision_scoring.composite(s)
        # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
        import pandas as pd

        vals = [
            pd.to_numeric(s.get(c, 0), errors="coerce") or 0
            for c in [
                "accuracy_score",
                "believability_score",
                "clarity_score",
                "ats_value",
            ]
        ]
        mgr_bonus = 10 if str(s.get("manager_test", "")).upper() == "PASS" else 0
        return sum(vals) + mgr_bonus

    # A rewrite must BUY its way in. The four scored dimensions measure
    # keyword density and claim specificity, not voice -- a rewrite that
    # merely reworded the same achievement in ATS-ese can score a point or
    # two higher while reading less like the candidate. Bank bullets start
    # pre-audited (often the candidate's own wording), so a rewrite only
    # displaces one when its composite win exceeds this margin.
    # 2026-09-17: before this margin, rewrites won ties outright, which is
    # how "Secured a long-term freelance contract" degraded into "Won a
    # sustained freelance contract after ... commercial client deployment".
    #
    # Date-anchor rules, decided BEFORE the margin (the composite can't see
    # this failure mode). A rewrite that drops an anchor the original
    # carried wins outright; a rewrite that INTRODUCES one loses outright.
    original_anchors = date_anchors(original_bullet)
    rewrite_anchors = date_anchors(rewritten_bullet)
    if rewrite_anchors and not original_anchors:
        return original_bullet, original_scores
    if original_anchors and not rewrite_anchors:
        return rewritten_bullet, rewritten_scores
    if composite(rewritten_scores) >= composite(original_scores) + margin:
        return rewritten_bullet, rewritten_scores
    return original_bullet, original_scores


# ---------------------------------------------------------------------------
# KEEPER CSV
# ---------------------------------------------------------------------------

KEEPER_COLS = [
    "Bullet Point",
    "original_bullet",
    "Role / Company",
    "Tags",
    "accuracy_score",
    "believability_score",
    "clarity_score",
    "ats_value",
    "manager_test",
    "weaknesses",
    "score_model",
    "source",
    "rewrite_attempts",
    "rewrite_reasoning",
    "context_gaps",
    "rewrite_date",
    "source_cluster_id",
    "audit_status",
]


def load_or_init_keepers(path: str, df_map: "pd.DataFrame") -> "pd.DataFrame":
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    if os.path.exists(path):
        cli_art.console.print(
            f"   {theme.colorize_icon('hint')} Loading existing keepers: {path}",
            soft_wrap=True,
        )
        df = pd.read_csv(path)
        for col in KEEPER_COLS:
            if col not in df.columns:
                df[col] = ""
        return df

    cli_art.console.print(
        f"   {theme.colorize_icon('hint')} Seeding keeper CSV from existing KEEP+PASS bullets in cluster map...",
        soft_wrap=True,
    )
    mask = (df_map["next_action"].str.strip().str.upper() == "KEEP") & (
        df_map["manager_test"].str.strip().str.upper() == "PASS"
    )
    df_seed = df_map[mask].copy()
    df_seed["original_bullet"] = df_seed["Bullet Point"]
    df_seed["source"] = "original"
    df_seed["rewrite_attempts"] = 0
    df_seed["rewrite_reasoning"] = ""
    df_seed["context_gaps"] = ""
    df_seed["rewrite_date"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    df_seed["source_cluster_id"] = df_seed.get("cluster_id", "")
    for col in KEEPER_COLS:
        if col not in df_seed.columns:
            df_seed[col] = ""
    df_keepers = df_seed[KEEPER_COLS].copy()
    df_keepers.to_csv(path, index=False)
    cli_art.console.print(
        f"   {theme.colorize_icon('success')} Keeper CSV created with {len(df_keepers)} seed bullets: {path}",
        soft_wrap=True,
    )
    return df_keepers


def append_keeper(df_keepers: "pd.DataFrame", row: dict, path: str) -> "pd.DataFrame":
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    new_row = {col: row.get(col, "") for col in KEEPER_COLS}
    new_row["rewrite_date"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    df_keepers = pd.concat([df_keepers, pd.DataFrame([new_row])], ignore_index=True)
    df_keepers.to_csv(path, index=False)
    return df_keepers


# ---------------------------------------------------------------------------
# DTYPE HELPERS
# ---------------------------------------------------------------------------


def _safe_str(v) -> str:
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    if v is None:
        return ""
    if isinstance(v, float) and pd.isna(v):
        return ""
    return str(v)


def _safe_numeric(v):
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    return pd.to_numeric(v, errors="coerce")


def ensure_writable_dtypes(df: "pd.DataFrame") -> "pd.DataFrame":
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    object_cols = [
        "Bullet Point",
        "Role / Company",
        "Tags",
        "weaknesses",
        "final_bullet",
        "rewrite_status",
        "rewrite_reasoning",
        "context_gaps",
        "next_action",
        "manager_test",
    ]
    for col in object_cols:
        if col in df.columns:
            df[col] = df[col].astype("object")
    if "rewrite_attempts" in df.columns:
        df["rewrite_attempts"] = pd.to_numeric(df["rewrite_attempts"], errors="coerce")
    return df


def load_already_processed(
    output_path: str, keepers_path: str, retry_manual: bool = False
) -> set:
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    done = set()
    skip_statuses = {"KEEP"} if retry_manual else DONE_STATUSES

    if os.path.exists(output_path):
        try:
            df = pd.read_csv(output_path)
            if "rewrite_status" in df.columns and "Bullet Point" in df.columns:
                done_mask = (
                    df["rewrite_status"].str.strip().str.upper().isin(skip_statuses)
                )
                done |= set(df.loc[done_mask, "Bullet Point"].dropna().str.strip())
                if "final_bullet" in df.columns:
                    done |= set(df.loc[done_mask, "final_bullet"].dropna().str.strip())
        except Exception as e:
            cli_art.console.print(
                f"   {theme.colorize_icon('warning')} Could not read cluster map output for resume check: {e}",
                soft_wrap=True,
            )

    if os.path.exists(keepers_path):
        try:
            df_k = pd.read_csv(keepers_path)
            if "Bullet Point" in df_k.columns:
                done |= set(df_k["Bullet Point"].dropna().str.strip())
            if "final_bullet" in df_k.columns:
                done |= set(df_k["final_bullet"].dropna().str.strip())
            # original_bullet is what actually matches a future run's raw
            # target text (Bullet Point here holds the FINAL rewritten
            # text, not what was fed in) -- see the comment where
            # keeper_row is built in main(). Older rows written before
            # this column existed just contribute nothing extra here,
            # same as before.
            if "original_bullet" in df_k.columns:
                done |= set(df_k["original_bullet"].dropna().str.strip())
            cli_art.console.print(
                f"   {theme.colorize_icon('hint')} Keepers CSV: {len(df_k)} rows added to done set.",
                soft_wrap=True,
            )
        except Exception as e:
            cli_art.console.print(
                f"   {theme.colorize_icon('warning')} Could not read keepers CSV for resume check: {e}",
                soft_wrap=True,
            )

    return done


# ---------------------------------------------------------------------------
# BULLET PROCESSOR
# ---------------------------------------------------------------------------


def _after_parse_failure(
    error: Exception, attempt: int, failures: int, active_model: str
) -> str:
    """Reports an unparseable rewrite and returns the model to try next.

    Switches to the fallback model once a run of parse failures says the
    current one is not producing usable JSON.
    """
    cli_art.console.print(
        f"   {theme.colorize_icon('warning')} Rewrite parse error (attempt {attempt}): {error}",
        soft_wrap=True,
    )
    if (
        failures >= MAX_REWRITE_PARSE_FAILURES
        and active_model != REWRITE_FALLBACK_MODEL
    ):
        cli_art.console.print(
            f"   {theme.colorize_icon('warning')} Switching to fallback model: {REWRITE_FALLBACK_MODEL}",
            soft_wrap=True,
        )
        return REWRITE_FALLBACK_MODEL
    return active_model


def _rejection_reason(
    rewritten: str,
    evidence: str,
    role_company: str,
    kb: KnowledgeBase,
) -> tuple[str, str] | None:
    """Why a rewrite must be thrown away unscored, if it must be.

    Returns (console message, weaknesses text for the next attempt), or
    None when the rewrite is clean. Checked in the original order --
    foreign numbers, then borrowed tools, then calendar anchors -- so a
    rewrite failing more than one is reported the same way it always was.
    """
    stray = foreign_numbers(rewritten, evidence)
    if stray:
        # Never scored, never kept: a number this employer's evidence
        # can't account for is invented or borrowed from another job.
        # The next attempt is told why via the weaknesses it's shown.
        return (
            "Rejected: rewrite introduced number(s) not in this role's "
            f"evidence ({', '.join(sorted(stray))}).",
            f"The previous rewrite introduced numbers ({', '.join(sorted(stray))}) "
            f"that are not in this bullet or in {role_company}'s own evidence. Use "
            "only numbers already present there; never borrow metrics from another role.",
        )

    treering_terms = treering_only_terms(rewritten, evidence, role_company)
    if treering_terms:
        return (
            "Rejected: rewrite introduced Treering/IST-only term(s) "
            f"({', '.join(sorted(treering_terms))}).",
            f"The previous rewrite introduced {', '.join(sorted(treering_terms))}, "
            f"which was only used at Treering/IST, not {role_company}. Use only "
            f"tools already in this bullet or in {role_company}'s own evidence.",
        )

    borrowed = foreign_tools(
        rewritten,
        evidence,
        role_company,
        getattr(kb, "tool_employers", {}) or {},
    )
    if borrowed:
        return (
            "Rejected: rewrite introduced tool(s) this role's bullets never "
            f"use ({', '.join(sorted(borrowed))}).",
            f"The previous rewrite introduced tools ({', '.join(sorted(borrowed))}) "
            f"that belong to another role's work, not {role_company}'s. Use only "
            f"tools already in this bullet or in {role_company}'s own evidence.",
        )

    anchors = date_anchors(rewritten)
    if anchors:
        # Same shape as the foreign_numbers rejection: the rewrite goals
        # already ban school-year/calendar anchors ("...in the 2020-21
        # school year") -- the role's period line dates the work. A rewrite
        # that keeps one is told why and asked to drop the qualifier.
        return (
            "Rejected: rewrite keeps a calendar/school-year anchor "
            f"({', '.join(anchors)}).",
            f"The previous rewrite kept a calendar/school-year anchor "
            f"({', '.join(anchors)}). The role's period line already dates the "
            f"work -- DROP the qualifier entirely (do not reword it) and state "
            f"the achievement timelessly.",
        )

    return None


def process_bullet(
    row: "pd.Series",
    kb: KnowledgeBase,
    rewrite_system: str,
    rewrite_system_gemma: str,
    score_system: str,
    dry_run: bool,
    start_model: str | None = None,
) -> dict:
    """start_model overrides which model the first attempt targets --
    defaults to REWRITE_MODEL (Gemma), matching every existing caller's
    behavior. Pass REWRITE_FALLBACK_MODEL to skip Gemma entirely for
    bullets already known to need it (e.g. audit_keepers.py's
    --auto-rewrite queue, which only ever contains bullets that already
    failed a first Gemma-led pass)."""
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    original_bullet = str(row["Bullet Point"]).strip()
    tags = str(row.get("Tags", ""))
    role_company = str(row.get("Role / Company", ""))
    original_scores = {col: row.get(col) for col in SCORE_COLS + ["weaknesses"]}

    kb_context_gemma = kb.context_block_for_bullet_gemma(role_company, tags)
    kb_context_full = kb.context_block_for_bullet(role_company, tags)
    # What a rewrite's numbers may be traced to -- see foreign_numbers().
    scoped_context = kb.company_scoped_context(role_company, tags)

    if not decision_scoring.is_decision_scored(original_scores):
        # The bank's stored scores came from 3.1 Flash-Lite, on another
        # scale; best_version() needs the original scored the same way as
        # each rewrite it is compared against.
        original_scores = score_bullet(
            original_bullet,
            tags,
            score_system,
            role_company=role_company,
            dry_run=dry_run,
        )
        if not dry_run and is_keeper(original_scores):
            # Queued by the old scorer, cleared by this one: keep the bank's
            # own words. Rewriting it could only trade them for a version
            # that clears the same bar, possibly with a lower score.
            cli_art.console.print(
                f"   {theme.colorize_icon('success')} Original clears the keeper bar on rescore; kept as written.",
                soft_wrap=True,
            )
            return {
                "final_bullet": original_bullet,
                "rewrite_status": "KEEP",
                "rewrite_attempts": 0,
                "rewrite_reasoning": "Kept as written: cleared the keeper bar on a Decision 1 rescore.",
                "context_gaps": "",
                "source": "original",
                **{col: original_scores.get(col, "") for col in SCORE_COLS},
                "weaknesses": original_scores.get("weaknesses", ""),
            }

    current_bullet = original_bullet
    current_scores = original_scores.copy()
    last_rewrite = last_reasoning = last_gaps = ""
    active_rewrite_model = start_model or REWRITE_MODEL
    # A Gemma failure on an earlier bullet benches it, so this bullet does
    # not pay the 65s pacing and retry ladder to rediscover that.
    if gemini_client.is_benched(active_rewrite_model):
        active_rewrite_model = REWRITE_FALLBACK_MODEL
    rewrite_parse_failures = 0

    for attempt in range(1, MAX_ATTEMPTS + 1):
        cli_art.console.print(
            f"   {theme.colorize_icon('hint')} Attempt {attempt}/{MAX_ATTEMPTS}... (model: {active_rewrite_model})",
            soft_wrap=True,
        )

        is_gemma_attempt = "gemma" in active_rewrite_model.lower()
        kb_context = kb_context_gemma if is_gemma_attempt else kb_context_full
        active_rewrite_system = (
            rewrite_system_gemma if is_gemma_attempt else rewrite_system
        )

        use_minimal_schema = GEMMA_MINIMAL_JSON and is_gemma_attempt
        runner_schema = (
            RewriteOutputMinimalSchema if use_minimal_schema else RewriteOutputSchema
        )

        prompt = build_rewrite_prompt(
            bullet=current_bullet,
            tags=tags,
            weaknesses=str(current_scores.get("weaknesses", "")),
            kb_context=kb_context,
            attempt=attempt,
            prev_scores=current_scores if attempt > 1 else None,
            minimal_schema=use_minimal_schema,
        )

        if dry_run:
            cli_art.console.rule(
                f"DRY RUN PROMPT (attempt {attempt})", style="dim", align="left"
            )
            cli_art.console.print(cli_art._escape_markup(prompt), soft_wrap=True)
            rewritten = f"[DRY RUN] {original_bullet}"
            reasoning = "dry-run"
            gaps = ""
        else:
            try:
                raw, usage = GeminiClient.generate(
                    model=active_rewrite_model,
                    system_instruction=active_rewrite_system,
                    contents=prompt,
                    temperature=0.7,
                    response_schema=runner_schema,
                    # False for BOTH models here, not just Gemma's attempt --
                    # MODEL_FALLBACKS is bidirectional (flash-lite -> Gemma
                    # too), and a flash-lite call that internally bounced to
                    # Gemma on a transport error would hand Gemma the FULL
                    # context it was built with, right back into the same
                    # oversized-prompt problem this whole feature exists to
                    # prevent. The explicit handoff above is the only path
                    # that's allowed to switch models for this call.
                    model_fallback=False,
                    max_retries=GEMMA_MAX_RETRIES if is_gemma_attempt else 6,
                    max_output_tokens=REWRITE_MAX_OUTPUT_TOKENS,
                )
                _log_cache_stats(usage, len(kb_context), attempt)

                if raw is None and is_gemma_attempt:
                    # Gemma exhausted its own retries (model_fallback=False,
                    # so no internal swap happened) -- a confirmed capacity
                    # exhaustion, not a one-off parse hiccup. Hand off to
                    # flash-lite with the FULL context immediately rather
                    # than retrying Gemma again with the same slim context.
                    cli_art.console.print(
                        f"   {theme.colorize_icon('warning')} Gemma exhausted retries — switching to fallback model: {REWRITE_FALLBACK_MODEL}",
                        soft_wrap=True,
                    )
                    gemini_client.bench_model(active_rewrite_model)
                    active_rewrite_model = REWRITE_FALLBACK_MODEL
                    time.sleep(SLEEP_ON_RETRY)
                    continue

                parsed = GeminiClient.parse_json(raw)
                rewritten = str(parsed.get("rewritten_bullet", "")).strip()
                reasoning = str(parsed.get("reasoning", "")).strip()
                gaps = str(parsed.get("context_gaps", "")).strip()

                if not rewritten:
                    raise ValueError("Empty rewritten_bullet in response")

            except SustainedFailureError:
                raise
            except Exception as e:
                rewrite_parse_failures += 1
                active_rewrite_model = _after_parse_failure(
                    e, attempt, rewrite_parse_failures, active_rewrite_model
                )
                time.sleep(SLEEP_ON_RETRY)
                continue

        rejection = _rejection_reason(
            rewritten,
            f"{original_bullet}\n{current_bullet}\n{scoped_context}",
            role_company,
            kb,
        )
        if rejection:
            message, weaknesses_note = rejection
            cli_art.console.print(
                f"   {theme.colorize_icon('warning')} {message}",
                soft_wrap=True,
            )
            current_scores["weaknesses"] = weaknesses_note
            if attempt < MAX_ATTEMPTS:
                time.sleep(SLEEP_ON_RETRY)
            continue

        last_rewrite = rewritten
        last_reasoning = reasoning
        last_gaps = gaps

        # The before/after pair, not just the after. A rewrite is the one
        # thing in this loop worth a human judgment, and it cannot be judged
        # against a bullet that was never shown -- this line used to print
        # the new text alone, truncated at 80 characters. See diffline.py for
        # why the sign column is always there and why nothing is struck out.
        for diff_line in diffline.render_rewrite(current_bullet, rewritten, reasoning):
            cli_art.console.print(f"   {diff_line}", soft_wrap=True)

        new_scores = score_bullet(
            rewritten, tags, score_system, role_company=role_company, dry_run=dry_run
        )
        action = decide_action(new_scores)
        cli_art.console.print(
            f"   {theme.colorize_icon('evaluate')} Scores → accuracy={new_scores.get('accuracy_score')} "
            f"bel={new_scores.get('believability_score')} "
            f"clarity={new_scores.get('clarity_score')} "
            f"ats={new_scores.get('ats_value')} "
            f"mgr={new_scores.get('manager_test')} → {action}",
            soft_wrap=True,
        )
        cli_art.console.print()

        if is_keeper(new_scores):
            return {
                "final_bullet": rewritten,
                "rewrite_status": "KEEP",
                "rewrite_attempts": attempt,
                "rewrite_reasoning": reasoning,
                "context_gaps": gaps,
                "source": "rewrite",
                **{col: new_scores.get(col, "") for col in SCORE_COLS},
                "weaknesses": new_scores.get("weaknesses", ""),
            }

        current_bullet, current_scores = best_version(
            current_bullet, current_scores, rewritten, new_scores
        )
        current_scores["weaknesses"] = new_scores.get("weaknesses", "")

        if attempt < MAX_ATTEMPTS:
            time.sleep(SLEEP_ON_RETRY)

    cli_art.console.print(
        f"   {theme.colorize_icon('warning')} Max attempts reached. Marking as MANUAL.",
        soft_wrap=True,
    )
    return {
        "final_bullet": current_bullet,
        "rewrite_status": "MANUAL",
        "rewrite_attempts": MAX_ATTEMPTS,
        "rewrite_reasoning": last_reasoning,
        "context_gaps": last_gaps,
        "source": "rewrite",
        **{col: current_scores.get(col, "") for col in SCORE_COLS},
        "weaknesses": current_scores.get("weaknesses", ""),
    }


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------


def main():
    # Lazy pandas -- see _LAZY_HEAVY_DEPS at the top of this module.
    import pandas as pd

    parser = argparse.ArgumentParser(description="Agentic bullet rewriter")
    parser.add_argument(
        "--limit", type=int, default=None, help="Max bullets to process"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Print prompts, no API calls"
    )
    parser.add_argument(
        "--retry-manual", action="store_true", help="Re-run MANUAL bullets"
    )
    parser.add_argument(
        "--model", type=str, default=None, help="Override rewrite model"
    )
    args = parser.parse_args()

    global REWRITE_MODEL
    if args.model:
        REWRITE_MODEL = args.model
        cli_art.console.print(
            f"{theme.colorize_icon('hint')} Model override: {REWRITE_MODEL}",
            soft_wrap=True,
        )

    cli_art.console.print(
        f"\n{theme.colorize_icon('hint')} Loading cluster map: {CLUSTER_MAP_IN}",
        soft_wrap=True,
    )
    df_map = pd.read_csv(CLUSTER_MAP_IN)
    df_map = ensure_writable_dtypes(df_map)

    required_cols = [
        "Bullet Point",
        "Role / Company",
        "Tags",
        "next_action",
        "is_representative",
    ]
    for col in required_cols:
        if col not in df_map.columns:
            raise ValueError(f"Missing required column in cluster map: {col}")

    target_actions = {"REWRITE", "REVIEW"}
    if args.retry_manual:
        target_actions.add("MANUAL")

    mask_rep = (
        df_map["is_representative"]
        .astype(str)
        .str.strip()
        .str.lower()
        .isin(["true", "1", "yes"])
    )
    mask_action = df_map["next_action"].str.strip().str.upper().isin(target_actions)
    df_todo = df_map[mask_rep & mask_action].copy()

    cli_art.console.print(
        f"   {theme.colorize_icon('hint')} Total cluster map rows:         {len(df_map)}",
        soft_wrap=True,
    )
    cli_art.console.print(
        f"   {theme.colorize_icon('hint')} Representative + target action: {len(df_todo)}",
        soft_wrap=True,
    )

    already_done = load_already_processed(
        CLUSTER_MAP_OUT, KEEPERS_OUT, retry_manual=args.retry_manual
    )
    if already_done:
        before = len(df_todo)
        df_todo = df_todo[~df_todo["Bullet Point"].str.strip().isin(already_done)]
        cli_art.console.print(
            f"   {theme.colorize_icon('hint')}  Skipping {before - len(df_todo)} already-processed bullets",
            soft_wrap=True,
        )

    # A bullet removed on purpose, or the raw bullet a removed keeper was
    # rewritten from, is settled -- rewriting it would recreate the removal.
    import bullet_bank_state

    removed = bullet_bank_state.load_removed(bullet_bank_state.removed_path(KB_DIR))
    if len(removed):
        before = len(df_todo)
        df_todo = df_todo[~df_todo["Bullet Point"].map(removed.settles)]
        if before != len(df_todo):
            cli_art.console.print(
                f"   {theme.colorize_icon('hint')}  Skipping {before - len(df_todo)} removed bullets (removed-bullets.csv)",
                soft_wrap=True,
            )

    if args.limit:
        df_todo = df_todo.head(args.limit)

    cli_art.console.print(
        f"   {theme.colorize_icon('hint')}  Bullets to process this run:    {len(df_todo)}\n",
        soft_wrap=True,
    )

    if df_todo.empty:
        cli_art.console.print(
            f"{theme.colorize_icon('success')} Nothing to process. All bullets are already done.",
            soft_wrap=True,
        )
        return

    rules = RulesBundle(RULES_DIR, SCORING_DIR)
    kb = KnowledgeBase()
    kb.warm_segment_cache(df_todo)
    rewrite_system, rewrite_system_gemma, score_system = build_system_prompts(rules, kb)

    if os.path.exists(CLUSTER_MAP_OUT):
        df_out = pd.read_csv(CLUSTER_MAP_OUT)
        df_out = ensure_writable_dtypes(df_out)
    else:
        df_out = df_map.copy()
        for col in [
            "final_bullet",
            "rewrite_status",
            "rewrite_attempts",
            "rewrite_reasoning",
            "context_gaps",
            "score_model",
        ]:
            if col not in df_out.columns:
                df_out[col] = ""
        df_out = ensure_writable_dtypes(df_out)

    df_keepers = load_or_init_keepers(KEEPERS_OUT, df_map)

    total = len(df_todo)
    n_keep = 0
    n_manual = 0
    bullets_since_flush = 0

    for i, (idx, row) in enumerate(df_todo.iterrows(), 1):
        bullet_preview = str(row["Bullet Point"])[:60]
        cli_art.console.rule(
            f"[{i}/{total}] {bullet_preview}...", style="dim", align="left"
        )
        cli_art.console.print(
            cli_art._escape_markup(
                f"   Tags: {row.get('Tags', '')}  |  Action: {row.get('next_action', '')}"
            ),
            soft_wrap=True,
        )

        result = process_bullet(
            row,
            kb,
            rewrite_system,
            rewrite_system_gemma,
            score_system,
            dry_run=args.dry_run,
        )

        out_mask = (
            df_out["Bullet Point"].str.strip() == str(row["Bullet Point"]).strip()
        )
        for col, val in result.items():
            if col in df_out.columns:
                df_out.loc[out_mask, col] = (
                    _safe_str(val)
                    if col
                    in STRING_SCORE_COLS
                    + [
                        "final_bullet",
                        "rewrite_status",
                        "rewrite_reasoning",
                        "context_gaps",
                    ]
                    else _safe_numeric(val) if col in NUMERIC_SCORE_COLS else val
                )

        if result["rewrite_status"] == "KEEP":
            n_keep += 1
            source_cluster_id = ""
            if "cluster_id" in row and pd.notna(row["cluster_id"]):
                try:
                    source_cluster_id = int(float(str(row["cluster_id"])))
                except (ValueError, TypeError):
                    source_cluster_id = str(row["cluster_id"])

            keeper_row = {
                "Bullet Point": result["final_bullet"],
                # source_cluster_id alone can't be trusted to identify "the
                # same achievement" across runs -- cluster_id is a content
                # hash of the WHOLE bank, so it legitimately changes
                # whenever the bank's content changes (an edit, a dedup
                # pass, a fresh document ingested), and single_linkage_
                # cluster()'s membership/representative-election can also
                # shift between runs even when nothing relevant changed.
                # Keeping the literal original text this row was rewritten
                # FROM means a future run can recognize "I've already
                # turned this exact achievement into a keeper" by text,
                # independent of whatever cluster_id it happens to carry
                # this time.
                "original_bullet": str(row["Bullet Point"]).strip(),
                "Role / Company": row.get("Role / Company", ""),
                "Tags": row.get("Tags", ""),
                "source": result.get("source", "rewrite"),
                "source_cluster_id": source_cluster_id,
                "rewrite_attempts": result.get("rewrite_attempts", 0),
                "rewrite_reasoning": result.get("rewrite_reasoning", ""),
                "context_gaps": result.get("context_gaps", ""),
                **{col: result.get(col, "") for col in SCORE_COLS},
                "weaknesses": result.get("weaknesses", ""),
            }
            df_keepers = append_keeper(df_keepers, keeper_row, KEEPERS_OUT)
            cli_art.console.print(
                f"   {theme.colorize_icon('success')} KEEPER saved (source_cluster_id={source_cluster_id}).",
                soft_wrap=True,
            )
        else:
            n_manual += 1
            cli_art.console.print(
                f"   {theme.colorize_icon('warning')} MANUAL — best version retained.",
                soft_wrap=True,
            )

        bullets_since_flush += 1
        is_last = i == total
        if bullets_since_flush >= CSV_FLUSH_EVERY or is_last:
            df_out.to_csv(CLUSTER_MAP_OUT, index=False)
            bullets_since_flush = 0
            cli_art.console.print(
                f"   {theme.colorize_icon('hint')} Flushed cluster map ({i}/{total} bullets processed).",
                soft_wrap=True,
            )

        if i < total:
            time.sleep(SLEEP_BETWEEN_BULLETS)

    cli_art.console.rule("Run complete", style="dim", align="left")
    cli_art.console.print(
        f"{theme.colorize_icon('success')} Run complete: {total} bullets processed",
        soft_wrap=True,
    )
    cli_art.console.print(
        cli_art._escape_markup(f"   KEEP:   {n_keep}"), soft_wrap=True
    )
    cli_art.console.print(
        cli_art._escape_markup(f"   MANUAL: {n_manual}"), soft_wrap=True
    )
    cli_art.console.print(
        cli_art._escape_markup(f"   Cluster map → {CLUSTER_MAP_OUT}"), soft_wrap=True
    )
    cli_art.console.print(
        cli_art._escape_markup(f"   Keepers     → {KEEPERS_OUT}"), soft_wrap=True
    )


if __name__ == "__main__":
    main()
