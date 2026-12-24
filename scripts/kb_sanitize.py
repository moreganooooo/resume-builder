"""Strips internal notes from knowledge-base files before they reach a
resume-writing prompt.

bullet-bank.md and user-background-guide.md mix resume facts with notes
written for the candidate and for Claude: verification tags, "PREFERRED"
hints, career commentary ("one of the strongest validation signals in
my career arc") and whole interview-coaching sections marked "never
surface in resumes". A model handed those notes copies them onto the page
(run 1, Oct 12: "strongest validation signals in the career arc"). The
notes stay in the files, where they're useful to people; they're removed
only from the prompt copy.
"""

import re

# *(verified: DF-0124)*, *(PREFERRED -- ...)*, *(still in use post-departure)*
_ITALIC_NOTE_RE = re.compile(r"\s*\*\([^)\n]*\)\*")
# A trailing " -- clause" that is commentary about the candidate's career
# rather than a fact ("one of the strongest validation signals in my career
# arc"). Kept narrow on purpose: most dash clauses in the bank carry facts.
_COMMENTARY_ASIDE_RE = re.compile(
    r"\s+—\s+[^—\n]*\b(?:validation signals?|career arc)\b[^—\n]*$",
    re.MULTILINE | re.IGNORECASE,
)
# Markdown sections written for interview prep, never for a resume.
_PRIVATE_HEADING_RE = re.compile(r"interview (?:coaching|prep)", re.IGNORECASE)


def _drop_private_sections(text: str) -> str:
    """Removes each "## " section whose heading, or first body line, marks
    it as interview prep."""
    parts = re.split(r"(?m)^(?=## )", text)
    kept = []
    for part in parts:
        lines = part.strip("\n").splitlines()
        heading = lines[0] if lines else ""
        first_body = next((ln for ln in lines[1:] if ln.strip()), "")
        if heading.startswith("## ") and (
            _PRIVATE_HEADING_RE.search(heading)
            or _PRIVATE_HEADING_RE.search(first_body)
        ):
            continue
        kept.append(part)
    return "".join(kept)


def sanitize(filename: str, content: str) -> str:
    """The prompt copy of one KB file, with its internal notes removed."""
    if filename == "bullet-bank.md":
        content = _ITALIC_NOTE_RE.sub("", content)
        content = _COMMENTARY_ASIDE_RE.sub(".", content)
        content = re.sub(r"\.\.$", ".", content, flags=re.MULTILINE)
    elif filename == "user-background-guide.md":
        content = _drop_private_sections(content)
    return content
