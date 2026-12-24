"""
story_library.py — The approved resume lines, grouped by the true story each
one tells (knowledge_base/story_library.yml).

A story holds its facts, where they came from, what must not be said about it,
and a few finished lines. Builds choose from these lines; they never write new
ones. That is the point: the old bank held ~1,400 model-written rewrites of the
same ~100 stories, and checks on the output caught only 15 of 51 false lines.

basis, strongest first:
  document  a file, spreadsheet, screenshot or recording backs it
  morgan    the candidate confirmed it first-hand
  resume    only the candidate's own resumes or notes say so
A line with `hold:` (the reason) is kept but never offered to a build.
"""

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field

import claims_ledger
import profile_paths
import yaml

FILENAME = "story_library.yml"
MEASURED = "story_library_measured.json"
BASES = ("document", "morgan", "resume")
MAX_PRINTED = 2
MIN_LAST_WORDS = 5

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STORY_KEYS = {
    "id",
    "employer",
    "facts",
    "sources",
    "basis",
    "limits",
    "always",
    "needs",
    "lines",
}
_LINE_KEYS = {"text", "used_in", "also", "hold"}
_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
# "one" is left out: it is usually a pronoun.
_WORDS = "two three four five six seven eight nine ten eleven twelve".split()
_PLAIN = str.maketrans("“”‘’–—", "\"\"''--")
_WORD_RE = re.compile(r"\b(" + "|".join(_WORDS) + r")\b", re.I)


class LibraryError(Exception):
    """The file can't be trusted as written; the message says where."""


@dataclass
class Line:
    text: str
    used_in: list[str] = field(default_factory=list)
    also: list[str] = field(default_factory=list)  # other stories it spends
    hold: str = ""


@dataclass
class Story:
    id: str
    employer: str
    facts: str
    sources: list[str]
    basis: str
    limits: str = ""
    always: bool = False  # on every resume that lists this employer
    needs: list[str] = field(default_factory=list)  # makes no sense unless one is there
    lines: list[Line] = field(default_factory=list)

    def usable(self) -> list[Line]:
        return [ln for ln in self.lines if not ln.hold]


@dataclass
class FrameLine:
    """One approved Summary sentence, able to stand without its neighbors."""

    text: str
    sources: list[str]  # ids of stories and `about` entries
    opens: bool = False  # says who the candidate is, so it can only come first
    hold: str = ""


@dataclass
class Frame:
    """The approved text around the bullets, for one kind of job."""

    id: str
    tagline: str
    summary: list[FrameLine]
    skills: list[str]
    office: bool = False
    titles: list[str] = field(default_factory=list)  # words in the titles it suits
    fields: dict = field(default_factory=dict)  # education choices


def path(profile: str | None = None) -> str:
    return os.path.join(profile_paths.kb_dir(profile), FILENAME)


def _measured_path(profile: str | None = None) -> str:
    return os.path.join(profile_paths.kb_dir(profile), MEASURED)


def parse(raw) -> list[Story]:
    """Stories from the loaded YAML. Raises rather than skipping: a typo that
    silently dropped a `hold` or a `limits` would put a bad line on a resume."""
    if not isinstance(raw, dict) or not isinstance(raw.get("stories"), list):
        raise LibraryError("expected a top-level 'stories:' list")
    stories = []
    for n, item in enumerate(raw["stories"], 1):
        name = item.get("id") if isinstance(item, dict) else None
        where = f"story {name or n}"
        if not isinstance(item, dict):
            raise LibraryError(f"{where}: not a mapping")
        if extra := set(item) - _STORY_KEYS:
            raise LibraryError(f"{where}: unknown key {sorted(extra)}")
        for key in ("id", "employer", "facts", "sources", "basis"):
            if not item.get(key):
                raise LibraryError(f"{where}: missing {key}")
        if item["basis"] not in BASES:
            raise LibraryError(f"{where}: basis must be one of {', '.join(BASES)}")
        lines = []
        for entry in item.get("lines") or []:
            if not isinstance(entry, dict) or not entry.get("text"):
                raise LibraryError(f"{where}: a line has no text")
            if extra := set(entry) - _LINE_KEYS:
                raise LibraryError(f"{where}: unknown line key {sorted(extra)}")
            if "hold" in entry and not entry["hold"]:
                raise LibraryError(f"{where}: hold needs a reason")
            lines.append(Line(**{**entry, "text": " ".join(entry["text"].split())}))
        stories.append(Story(**{**item, "lines": lines}))
    ids = [s.id for s in stories]
    if repeated := sorted({i for i in ids if ids.count(i) > 1}):
        raise LibraryError(f"story id used twice: {', '.join(repeated)}")
    return stories


def load(profile: str | None = None) -> list[Story]:
    try:
        with open(path(profile), encoding="utf-8") as f:
            return parse(yaml.safe_load(f))
    except FileNotFoundError as e:
        raise LibraryError(f"no library at {path(profile)}") from e
    except yaml.YAMLError as e:
        raise LibraryError(f"{FILENAME} isn't valid YAML: {e}") from e


def load_titles(profile: str | None = None) -> dict[str, list[str]]:
    """{employer: approved job titles}. A role with one title never varies."""
    try:
        with open(path(profile), encoding="utf-8") as f:
            raw = (yaml.safe_load(f) or {}).get("titles") or {}
    except (OSError, yaml.YAMLError) as e:
        raise LibraryError(f"can't read titles: {e}") from e
    for employer, titles in raw.items():
        if not isinstance(titles, list) or not all(isinstance(t, str) for t in titles):
            raise LibraryError(f"titles: {employer} must be a list")
    return dict(raw)


def load_about(profile: str | None = None) -> list[Story]:
    """True things about the candidate that belong to no one job. They have no
    lines: only the Summary and the Why draw on them."""
    try:
        with open(path(profile), encoding="utf-8") as f:
            raw = (yaml.safe_load(f) or {}).get("about") or []
    except (OSError, yaml.YAMLError) as e:
        raise LibraryError(f"can't read about: {e}") from e
    found = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or set(item) - {"id", "facts", "limits"}
            or not (item.get("id") and item.get("facts"))
        ):
            raise LibraryError(f"about: each entry needs an id and facts: {item!r}")
        found.append(Story(**item, employer="", sources=[], basis="morgan"))
    return found


def load_skills(profile: str | None = None) -> list[str]:
    """Approved skills that aren't on the main verified list."""
    try:
        with open(path(profile), encoding="utf-8") as f:
            raw = (yaml.safe_load(f) or {}).get("skills") or []
    except (OSError, yaml.YAMLError) as e:
        raise LibraryError(f"can't read skills: {e}") from e
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise LibraryError("skills: must be a list of names")
    return raw


def load_frames(profile: str | None = None) -> list[Frame]:
    """Approved taglines, Summary sentences and Skills rows, by kind of job."""
    try:
        with open(path(profile), encoding="utf-8") as f:
            raw = (yaml.safe_load(f) or {}).get("frames") or []
    except (OSError, yaml.YAMLError) as e:
        raise LibraryError(f"can't read frames: {e}") from e
    found = []
    for n, item in enumerate(raw, 1):
        try:
            lines = [
                FrameLine(**{**ln, "text": " ".join(ln["text"].split())})
                for ln in item["summary"]
            ]
            found.append(Frame(**{**item, "summary": lines}))
        except (KeyError, TypeError) as e:
            raise LibraryError(f"frames: entry {n} isn't complete: {e}") from e
    return found


def numbers(text: str) -> set[str]:
    text = _WORD_RE.sub(lambda m: str(_WORDS.index(m.group(1).lower()) + 2), text)
    return {n.replace(",", "") for n in _NUMBER_RE.findall(text)}


def problems(
    stories: list[Story], ledger: dict | None = None, measured: dict | None = None
) -> list[str]:
    """Everything that should stop a line from being used, in plain words.
    Held lines are only checked for things that would be wrong in any case."""
    ledger = ledger if ledger is not None else claims_ledger.load()
    by_id = {s.id: s for s in stories}
    found: list[str] = []
    seen: dict[str, str] = {}
    for story in stories:
        for other in story.needs:
            if other not in by_id or by_id[other].employer != story.employer:
                found.append(f"{story.id} needs an unknown story {other!r}")
        for line in story.lines:
            where = f"{story.id}: {line.text!r}"
            if line.text in seen:
                found.append(f"{where} is also under {seen[line.text]}")
            seen[line.text] = story.id
            facts = [story.facts]
            for other in line.also:
                if other not in by_id or other == story.id:
                    found.append(f"{where} names an unknown story {other!r}")
                    continue
                if by_id[other].employer != story.employer:
                    found.append(f"{where} borrows from another employer ({other})")
                facts.append(by_id[other].facts)
            if line.hold:
                continue
            if missing := numbers(line.text) - numbers(" ".join(facts)):
                found.append(
                    f"{where} has {', '.join(sorted(missing))}, "
                    "which the story's facts don't"
                )
            for hit, _instead in claims_ledger.find_in_text(line.text, ledger):
                found.append(f"{where} says {hit!r}, which is on the never-claim list")
            if measured is not None:
                found += _fit_problems(where, measured.get(line.text))
    return found


def _fit_problems(where: str, shape) -> list[str]:
    if shape is None:
        return [f"{where} hasn't been measured"]
    printed, last_words = shape
    if printed > MAX_PRINTED:
        return [f"{where} prints on {printed} lines"]
    if printed > 1 and last_words < MIN_LAST_WORDS:
        return [f"{where} ends with a {last_words}-word line"]
    return []


def plain(text: str) -> str:
    """The PDF step swaps curly quotes and long dashes for plain ones."""
    return " ".join(text.translate(_PLAIN).split())


def shapes(printed: list[str], texts: list[str]) -> dict[str, list[int]]:
    """{text: [printed lines, words on the last one]}. Walks the PDF in the
    order the texts were laid out, because many lines share an opening and
    could not be told apart by their first words."""
    out, at = {}, 0
    printed = [plain(row) for row in printed]
    for text in texts:
        want = plain(text)
        for start in range(at, len(printed)):
            end = _match_end(printed, start, want)
            if end is not None:
                out[text] = [end - start + 1, len(printed[end].split())]
                at = end + 1
                break
    return out


def _match_end(printed: list[str], start: int, want: str) -> int | None:
    """Index of the row where `want` finishes if it begins at `start`."""
    covered = ""
    for i in range(start, len(printed)):
        row = printed[i]
        # A row can also break after a hyphen, with no space to put back.
        for joined in (f"{covered} {row}".strip(), covered + row):
            if row and want.startswith(joined):
                covered = joined
                break
        else:
            return None
        if covered == want:
            return i
    return None


def measure(stories: list[Story]) -> dict[str, list[int]]:
    """Lays every line out with the real template and reads the PDF back, so a
    line's length is what the reader sees rather than a character count."""
    import benchmark
    import render_html

    texts = [ln.text for s in stories for ln in s.lines]
    data = {
        "SUMMARY_TEXT": "",
        "WHY_TEXT": "",
        "SKILLS": [],
        "EXPERIENCE": [
            {"title": "", "company": "", "period": "", "achievements": texts}
        ],
    }
    with tempfile.TemporaryDirectory() as tmp:
        page, pdf = os.path.join(tmp, "lines.html"), os.path.join(tmp, "lines.pdf")
        render_html.render_html(data, page)
        subprocess.run(
            [
                "node",
                os.path.join(_ROOT, "scripts", "generate-pdf.mjs"),
                page,
                pdf,
                "--format=letter",
            ],
            check=True,
            capture_output=True,
            cwd=_ROOT,
        )
        return shapes(benchmark._pdf_lines(pdf), texts)


def load_measured(profile: str | None = None) -> dict[str, list[int]]:
    """Keyed by the line's own text, so an edited line reads as unmeasured
    instead of keeping its old length."""
    try:
        with open(_measured_path(profile), encoding="utf-8") as f:
            shapes_by_text: dict[str, list[int]] = json.load(f)
            return shapes_by_text
    except (FileNotFoundError, ValueError):
        return {}


def save_measured(shape_by_text: dict, profile: str | None = None) -> None:
    target = _measured_path(profile)
    with open(target + ".tmp", "w", encoding="utf-8") as f:
        json.dump(shape_by_text, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(target + ".tmp", target)
