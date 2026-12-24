"""
cited_text.py — Checks that every sentence a model writes about the candidate
or the company says only what its named sources say.

The writer returns each sentence with the ids it drew on. Code checks what code
can (the ids are real, every number is in them). A second model then reads the
sentence beside those sources and nothing else, and quotes any words they
don't support. Seeing only the named sources is what makes it work: beside the
whole library, "1,400+ accounts" looks fine in any sentence.
"""

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import story_library
from gemini_client import (
    GeminiClient,
    SustainedFailureError,
    ask_by_hand,
    generate_first_free,
    is_benched,
)

logger = logging.getLogger(__name__)

# On 90 sentences neither was tuned on, the first reader caught 17 of 19 false
# ones. On the 6 hardest, the first caught 1 and the second 5, so both read.
JUDGE_MODEL = "gemini-3.5-flash-lite"
SECOND_MODELS = ("gemini-3.6-flash", "gemini-3-flash-preview")
READERS = 2
# For a sentence about what the candidate would like to do in the new job.
HOPE = "hope"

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

_HOPE_RE = re.compile(
    r"I['’]d\b|I would\b|I['’]m (?:eager|excited)|I hope|I want", re.I
)
_PAST_RE = re.compile(
    r"\b(?:experience|background|years|I['’]ve|I have|my own)\b", re.I
)

_JUDGE = """You check a job applicant's writing against its sources, before it is sent.

For each numbered SENTENCE you get the only SOURCES it may rely on. Break the sentence into every separate thing it claims as fact about the applicant or the company: each action, role, audience, number, tool, scope, outcome, and each link between two of them ("X earned Y", "X for Y", "first to X"). Then, for each claim, copy the exact words from the sources or from ALWAYS TRUE that back it.

Set "backed" to false, and leave "support" empty, when the claim:
- is bigger than the source: "thousands" for 1,400, "every rep" for "teammates", "consistently" for one month, "campaigns" for a single campaign, "led" for "supported", "built" for "helped with"
- gives a number, result or rank to something the source doesn't give it to
- names an audience, industry, tool, task or outcome that isn't there
- says one thing led to a result when the source only gives the result: "That approach helped me beat my target"
- breaks a LIMIT

Set "backed" to true when the claim only rephrases, shortens or generalizes what the source says: "wrote emails to parents" for "wrote email campaigns for PTA parents".

These are not claims, so leave them out: feelings, tastes and hopes ("I love", "I admire", "I'd be glad to"), calling themself by the new job's title, and what the new job involves, who it serves or where it is. "I know how to" and "my experience in" are claims."""

_JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "claims": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "claim": {"type": "string"},
                                "support": {"type": "string"},
                                "backed": {"type": "boolean"},
                            },
                            "required": ["claim", "support", "backed"],
                        },
                    },
                },
                "required": ["n", "claims"],
            },
        }
    },
    "required": ["results"],
}


class JudgeError(Exception):
    """The check couldn't be run, so nothing it covers can be trusted."""


@dataclass
class Sentence:
    text: str
    sources: list[str] = field(default_factory=list)


def split(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z“\"'])", text.strip())
    return [p for p in parts if p]


def year_problem(sentence: str, spans: dict[str, int]) -> str:
    """A year count has to sit in a sentence naming the employer it belongs to.
    "I spent 8 years on phones and filing" is false when the eight years were
    in sales, and no other check would notice."""
    for m in _YEARS_RE.finditer(sentence):
        said = m[1].lower()
        n = int(said) if said.isdigit() else _NUMBER_WORDS.get(said, 0)
        if m[2] or not any(
            n == span and name.split()[0].lower() in sentence.lower()
            for name, span in spans.items()
        ):
            return f"{m[0]!r} must be true of an employer named in the same sentence"
    return ""


def code_problem(s: Sentence, sources: dict[str, str], spans: dict[str, int]) -> str:
    """Why this sentence can't stand, or "" when code finds nothing."""
    if problem := year_problem(s.text, spans):
        return problem
    if not s.sources:
        return "names no source"
    if unknown := [i for i in s.sources if i not in sources and i != HOPE]:
        return f"names a source that doesn't exist: {', '.join(unknown)}"
    known = " ".join(sources[i] for i in s.sources if i in sources)
    # Year counts are checked above, and "B2B" and "K-12" hold no numbers.
    text = re.sub(r"\b[A-Za-z]+\d+[A-Za-z]+\b|\bK-12\b", "", _YEARS_RE.sub("", s.text))
    if missing := story_library.numbers(text) - story_library.numbers(known):
        return f"has {', '.join(sorted(missing))}, which its sources don't"
    return ""


def is_only_hope(s: Sentence) -> bool:
    """ "I'd love to help your team" claims nothing, but readers trip on it."""
    return (
        s.sources == [HOPE]
        and bool(_HOPE_RE.match(s.text))
        and not _PAST_RE.search(s.text)
    )


def read_twice(
    sentences: list[Sentence], sources: dict[str, str], always: str, title: str = ""
) -> tuple[list[str], int]:
    """(verdicts, how many readers there were). A sentence fails if either
    reader finds a problem. The second reader's free quota is small, so it can
    be missing; the first can't, and raises."""
    todo = [i for i, s in enumerate(sentences) if not is_only_hope(s)]
    asked = [sentences[i] for i in todo]
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(_second, asked, sources, always, title)
        first = judge(asked, sources, always, title=title)
        second = waiting.result()
    out = [""] * len(sentences)
    for n, i in enumerate(todo):
        out[i] = first[n] or (second[n] if second else "")
    return out, READERS if second is not None else 1


def _second(
    asked: list, sources: dict, always: str, title: str = ""
) -> list[str] | None:
    for model in SECOND_MODELS:
        if is_benched(model):
            continue
        try:
            return judge(asked, sources, always, model, title)
        except Exception as e:  # a missing second opinion is reported, not fatal
            logger.info("second fact check on %s failed: %s", model, e)
    return None


def judge(
    sentences: list[Sentence],
    sources: dict[str, str],
    always: str,
    model: str = JUDGE_MODEL,
    title: str = "",
) -> list[str]:
    """One entry per sentence: "" when supported, or what isn't and why."""
    if not sentences:
        return []
    blocks = []
    for n, s in enumerate(sentences, 1):
        given = [f"  - {sources[i]}" for i in s.sources if i in sources]
        if HOPE in s.sources:
            given.append("  - (The applicant calls this a hope for the new job.)")
        blocks.append(f"SENTENCE {n}: {s.text}\nSOURCES {n}:\n" + "\n".join(given))
    asked = f"ALWAYS TRUE:\n{always}\n\n" + "\n\n".join(blocks)
    if model == JUDGE_MODEL:
        try:
            text, _ = GeminiClient.generate(
                model, _JUDGE, asked, response_schema=_JUDGE_SCHEMA
            )
        except SustainedFailureError:
            text = None
        text = text or ask_by_hand(_JUDGE, asked, _JUDGE_SCHEMA)
    else:  # only worth having if it is a different model, so no stand-in
        text = generate_first_free(
            (model,), _JUDGE, asked, response_schema=_JUDGE_SCHEMA
        )
    try:
        rows = GeminiClient.parse_json(text)["results"]
        found = {int(r["n"]): r for r in rows}
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as e:
        raise JudgeError(f"the fact check returned nothing usable: {e}") from e
    asked_again: dict[int, str] = {}
    if missing := [n for n in range(1, len(sentences) + 1) if n not in found]:
        if len(missing) == len(sentences):
            raise JudgeError("the fact check skipped every sentence")
        rest = judge([sentences[n - 1] for n in missing], sources, always, model, title)
        asked_again = dict(zip(missing, rest))
    out = []
    for n, s in enumerate(sentences, 1):
        if n in asked_again:
            out.append(asked_again[n])
            continue
        read = " ".join([always, *(sources[i] for i in s.sources if i in sources)])
        claims = [
            c
            for c in found[n].get("claims") or []
            if not _is_job_title(str(c.get("claim") or ""), title)
        ]
        out.append(_unbacked(claims, read))
    return out


_LABEL_RE = re.compile(r"(?:I am|I'm|The applicant is)(?: an?)? ([^,.;]+)\.?", re.I)


def _is_job_title(claim: str, title: str) -> bool:
    """Whether a claim is only the new job's title, as in "I'm a marketer who".
    Approved resumes open that way, but readers told so still ask for proof."""

    def stems(text: str) -> set[str]:
        words = re.findall(r"[a-z]+", text.lower())
        return {w[:6] for w in words if w not in ("and", "of", "for", "the")}

    m = _LABEL_RE.fullmatch(claim.strip())
    found = stems(m[1]) if m else set()
    return bool(found) and "senior" not in found and found <= stems(title)


def _unbacked(claims: list, given: str) -> str:
    """The first claim without real support. A quote the sources don't contain
    counts as none: a model that can't find support sometimes writes some."""
    for c in claims:
        if not c.get("backed"):
            return f"nothing backs {c.get('claim', '')!r}"
        if not _is_quoted(str(c.get("support") or ""), given):
            return f"the support given for {c.get('claim', '')!r} isn't in the sources"
    return ""


def _is_quoted(support: str, given: str) -> bool:
    """Allows the joins and trims a model makes when it copies: most of the
    words must be there, not an exact run of them."""
    words = re.findall(r"\w+", support.lower())
    known = set(re.findall(r"\w+", given.lower()))
    return bool(words) and sum(w in known for w in words) >= 0.8 * len(words)
