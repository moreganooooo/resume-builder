"""
approved_frame.py — Finishes a resume from approved text alone.

The writer (library_build.py) needs a model, and free models run out, slow down
and get withdrawn. This fills what it leaves with sentences the candidate has
already approved, so a build always ends in a true, complete resume. Such a
resume is marked "basic": it says less about the one job it is for.
"""

import math
import re
from collections import Counter

import cited_text
import claims_ledger
import story_picker
from story_library import Frame, Story

# Too common in postings and bullets to say anything about fit.
_COMMON = set(
    "the and for with our you your are will that this from have has who can all "
    "their they was were not but its into more than what when how where which "
    "about able per any other also such each".split()
)
_ENDINGS = "ations ation ments ment ings ing ers er ies ed es s y e".split()
TITLE_WEIGHT = 3  # the job's title says more than any one line of its posting
# The seniority of a posting is a claim about the candidate, so a tagline that
# would repeat it keeps the approved wording.
_RANK_RE = re.compile(
    r"\b(senior|sr|lead(?!s? gen)|principal|manager|director|head|chief|vp|president)\b",
    re.I,
)


def _stem(word: str) -> str:
    for end in _ENDINGS:
        if word.endswith(end) and len(word) - len(end) >= 4:
            return word[: -len(end)]
    return word


def _words(text: str) -> list[str]:
    found = re.findall(r"[a-z][a-z0-9+-]+", text.lower())
    return [_stem(w) for w in found if w not in _COMMON and len(w) > 2]


def closeness(job: dict, texts: list[str]) -> list[float]:
    """How much each text shares with the job, by weighted words (0 to 1)."""
    docs = [Counter(_words(t)) for t in texts]
    seen = Counter(w for d in docs for w in d)

    def weigh(counts: Counter) -> dict[str, float]:
        return {
            w: (1 + math.log(n)) * math.log((len(docs) + 1) / (seen[w] + 1) + 1)
            for w, n in counts.items()
            if w in seen
        }

    title = f"{job.get('job_title') or ''} "
    want = weigh(Counter(_words(title * TITLE_WEIGHT + str(job.get("description")))))
    size = math.sqrt(sum(v * v for v in want.values())) or 1.0
    out = []
    for have in map(weigh, docs):
        shared = sum(v * want.get(w, 0.0) for w, v in have.items())
        out.append(
            shared / (size * (math.sqrt(sum(v * v for v in have.values())) or 1.0))
        )
    return out


def rank_lines(
    job: dict, roles: list[story_picker.Role], stories: list[Story]
) -> dict[str, list[str]]:
    """What story_picker.rank() returns, without a model."""
    ids = story_picker.line_ids(stories)
    scores = closeness(job, [f"{p.line.text} {p.story.facts}" for p in ids.values()])
    # sorted() is stable, so lines that tie stay in library order.
    order = [i for _, i in sorted(zip(scores, ids), key=lambda pair: -pair[0])]
    return {
        role.name: [i for i in order if ids[i].story.employer == role.name]
        for role in roles
    }


def nearest(job: dict, frames: list[Frame], office: bool) -> list[Frame]:
    """Every frame, closest first. The job's title decides before the posting's
    wording does, and an office job never opens on a marketing frame, or the
    other way round, while one of its own kind is left."""
    title = set(_words(str(job.get("job_title") or "")))
    texts = [
        " ".join([f.tagline, *(s.text for s in f.summary), *f.skills]) for f in frames
    ]
    scored = sorted(
        zip(closeness(job, texts), frames),
        key=lambda pair: (
            pair[1].office != office,
            -len(title & set(_words(" ".join(pair[1].titles)))),
            -pair[0],
        ),
    )
    return [f for _, f in scored]


def own_title(job: dict) -> str:
    """The posting's job title without its extras, or "" when it claims a rank."""
    title = re.split(r"\s*[(|,/]|\s+[-–—]\s+", str(job.get("job_title") or ""))[0]
    return "" if _RANK_RE.search(title) else title.strip()


def summary(kept, frames: list[Frame], want: int, fits, title: str = "") -> dict:
    """`kept` ({place: sentences}) topped up to `want` sentences, and given an
    opening if it has none. `fits(sentence)` says whether one may follow the
    bullets and the Why already chosen. An opening calls the candidate `title`,
    as approved resumes do, or keeps its own wording when there is none."""
    out = dict(kept)
    count = sum(map(len, out.values()))
    told = {i for slot in out.values() for s in slot for i in s.sources}
    for opening in (True, False):
        # The first place opens the resume, so only an opening line can fill it.
        if opening and 0 in out:
            continue
        # An opening from another kind of job is worse than none.
        near = frames[:1] if opening else frames
        for line in (s for f in near for s in f.summary):
            if count >= want and not opening:
                return out
            text = line.text
            if opening and title:
                text = re.sub(r"^.*?(?= who )", lambda _: title, text, count=1)
            sentence = cited_text.Sentence(text, list(line.sources))
            if line.opens != opening or line.hold or told & set(line.sources):
                continue
            if not fits(sentence):
                continue
            out[0 if opening else max(out, default=0) + 1] = [sentence]
            told |= set(line.sources)
            count += 1
            if opening:
                break
    return out


def problems(
    frames: list[Frame], sources: dict[str, str], spans: dict[str, int]
) -> list[str]:
    """What should stop a sentence from being used, in plain words."""
    ledger = claims_ledger.load()
    found = []
    for frame in frames:
        for line in (s for s in frame.summary if not s.hold):
            where = f"frame {frame.id}: {line.text!r}"
            sentence = cited_text.Sentence(line.text, list(line.sources))
            if problem := cited_text.code_problem(sentence, sources, spans):
                found.append(f"{where} {problem}")
            for hit, _instead in claims_ledger.find_in_text(line.text, ledger):
                found.append(f"{where} says {hit!r}, which is on the never-claim list")
    return found


def written(job: dict, frame: Frame, limit: int) -> dict:
    """The writer's answer, as approved text: no Why, because that has to be
    about the one company. `limit` is the most characters a tagline may have."""
    own, _, focus = frame.tagline.partition(" | ")
    names = [own]
    if title := own_title(job):
        names.insert(0, title.upper())
    ways = [f"{n} | {focus}" for n in names if focus] + names
    tagline = next((w for w in ways if len(w) <= limit), min(ways, key=len))
    return {
        "TAGLINE": tagline,
        "SKILLS": list(frame.skills),
        **frame.fields,
    }


def keywords(job: dict, verified: list[str]) -> dict:
    """The verified skills the posting names, standing in for the model's list."""
    text = str(job.get("description") or "")
    named = [
        name
        for name in dict.fromkeys(verified)
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.I)
    ]
    return {"tools": [], "hard_skills": named, "core_functions": []}
