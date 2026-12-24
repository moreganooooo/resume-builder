"""
story_picker.py — Chooses which approved lines go on a resume.

The model only ranks lines for the job. Code decides everything that has a
right answer: one use per story, how many bullets each role gets, and which
bullet goes first when the page overflows. No bullet is written or reworded.
"""

from collections import Counter
from dataclasses import dataclass, field

import gemini_client
import situational_roles
import validate_resume
from story_library import Line, Story

MODEL = "gemini-3.5-flash-lite"

_SYSTEM = """You choose resume bullets for one job. Every bullet below is already \
written, true and approved. For each employer, rank its bullet ids from most to \
least useful for THIS job.

- Rank by what the job's daily work needs, not by which bullet sounds most \
impressive. A sales number belongs near the top only when the job is about selling.
- Read each bullet for the skill it proves, not for shared words.
- Prefer a spread: the first few should each prove something different that the \
job asks for.
- Ids that share the part before the slash tell the same story in different \
words. Put the wording that suits this job first.
- Rank every id once. Use only ids from the list."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "roles": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "employer": {"type": "string"},
                    "ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["employer", "ids"],
            },
        }
    },
    "required": ["roles"],
}


class PickError(Exception):
    """No safe pick exists; the message says why."""


@dataclass
class Pick:
    story: Story
    line: Line


@dataclass
class Role:
    name: str
    count: int
    floor: int
    trim_order: int  # higher gives up a bullet sooner
    picks: list[Pick] = field(default_factory=list)


def line_ids(stories: list[Story]) -> dict[str, Pick]:
    """{"story-id/1": Pick} for every line a build may use."""
    return {
        f"{s.id}/{n}": Pick(s, ln)
        for s in stories
        for n, ln in enumerate(s.lines, 1)
        if not ln.hold
    }


def roles_for(job: dict, profile: dict) -> list[Role]:
    """The roles this resume lists, in profile order, with bullet counts."""
    title = str(job.get("job_title") or "")
    swap = situational_roles.detect_clerical_swap(title)
    if swap:
        profile = situational_roles.apply_clerical_swap(profile, swap)
    optional = set(situational_roles.load_situational_roles()["roles"])
    roles = []
    for role in profile.get("roles") or []:
        name = str(role.get("name", "")).strip()
        if name in optional and not role.get("swap_active"):
            continue
        count = role.get("target_bullets") or role.get("min_bullets") or 3
        roles.append(
            Role(
                name,
                count,
                role.get("min_bullets") or count,
                role.get("flex_priority") or 0,
            )
        )
    return roles


def rank(job: dict, roles: list[Role], stories: list[Story]) -> dict[str, list[str]]:
    """{employer: line ids, best first}, as the model sees this job."""
    menu = []
    ids = line_ids(stories)
    for role in roles:
        menu.append(f"\n## {role.name}")
        menu += [
            f"{i}: {p.line.text}"
            for i, p in ids.items()
            if p.story.employer == role.name
        ]
    contents = (
        f"JOB: {job.get('job_title')} at {job.get('company_name')}\n\n"
        f"{job.get('description') or ''}\n\nBULLETS\n" + "\n".join(menu)
    )
    text, _usage = gemini_client.GeminiClient.generate(
        MODEL, _SYSTEM, contents, response_schema=_SCHEMA
    )
    answer = gemini_client.GeminiClient.parse_json(text)
    ranked = {
        str(r.get("employer")): [str(i) for i in r.get("ids") or []]
        for r in answer.get("roles") or []
        if isinstance(r, dict)
    }
    if not any(ranked.values()):
        raise PickError("the model returned no ranking")
    return ranked


def choose(
    ranked: dict[str, list[str]], roles: list[Role], stories: list[Story]
) -> list[Role]:
    """Fills each role from its ranking. Ids the model made up or put under the
    wrong employer are ignored; lines it left out follow in library order. A
    line that would repeat a number, or open like another in its role, gives
    way to the next one."""
    ids = line_ids(stories)
    numbers: set[str] = set()
    verbs: Counter[str | None] = Counter()
    for role in roles:
        own = [i for i, p in ids.items() if p.story.employer == role.name]
        order = [i for i in dict.fromkeys(ranked.get(role.name, [])) if i in own]
        order += [i for i in own if i not in order]
        # sorted() is stable, so the model's order holds within each group.
        order.sort(key=lambda i: not ids[i].story.always)
        role.picks = _fill([ids[i] for i in order], role.count, numbers, verbs)
        if len(role.picks) < role.floor:
            raise PickError(
                f"{role.name} needs {role.floor} bullets; "
                f"the library can only fill {len(role.picks)}"
            )
    return roles


def _fill(order: list[Pick], count: int, numbers: set, verbs: Counter) -> list[Pick]:
    """The best `count` picks. `numbers` and `verbs` carry what earlier roles
    used, and are added to."""
    picks: list[Pick] = []
    spent: set[str] = set()
    opened: set[str | None] = set()
    waiting = list(order)
    while len(picks) < count:
        for pick in waiting:
            tells = {pick.story.id, *pick.line.also}
            if tells & spent:
                continue
            if pick.story.needs and not spent & set(pick.story.needs):
                continue
            stated, verb = validate_resume.uniqueness_keys(pick.line.text)
            if stated & numbers or (verb and verb in opened):
                continue
            if verb and verbs[verb] >= validate_resume.MAX_OPENING_VERB_USES:
                continue
            picks.append(pick)
            spent |= tells
            numbers |= stated
            opened.add(verb)
            verbs[verb] += 1
            waiting.remove(pick)
            break
        else:
            break
    return picks


def drop_one(roles: list[Role], among: set[str] | None = None) -> str | None:
    """Removes the least useful bullet from the role that can best spare one,
    and returns its text; None when every role is at its floor."""
    able = [
        r
        for r in roles
        if len(r.picks) > r.floor and (among is None or r.name in among)
    ]
    for role in sorted(able, key=lambda r: (-r.trim_order, r.floor - len(r.picks))):
        for pick in reversed(role.picks):
            left = [p for p in role.picks if p is not pick]
            told = {i for p in left for i in (p.story.id, *p.line.also)}
            orphan = any(p.story.needs and not told & set(p.story.needs) for p in left)
            if pick.story.always or orphan:
                continue
            role.picks = left
            return pick.line.text
    return None


def experience(roles: list[Role]) -> list[dict]:
    """The picks in the resume JSON's EXPERIENCE shape."""
    return [
        {"company": r.name, "achievements": [p.line.text for p in r.picks]}
        for r in roles
    ]
