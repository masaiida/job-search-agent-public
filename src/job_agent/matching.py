"""Score discovered roles for relevance against the user's profile.

The scoring used to be a single instruction ("70+ means a genuinely strong
fit, penalize mismatches") with no rubric and no weights. The model invented
its own scale on every run, so a 44 and a 12 were not comparable to each
other, let alone across runs, and a fixed cutoff calibrated on one run did
not transfer to the next.

Worse, the model was nearly blind: it received company, title, location and
description, and `description` was EMPTY for every role that came from a
direct board read (which is now the large majority). It was grading a
lowercase board slug and a title string.

Both are fixed. boards.py now carries the real job description, and the
prompt below is an explicit weighted rubric whose components must be
returned individually, so any score can be decomposed and audited.

WHAT the rubric measures is the user's call, not ours: `scoring.rubric` in
the profile lists the components, their points, which of them are must-haves,
and the guidance the scorer follows. The rubric in this file is only the
fallback for a profile that leaves `scoring:` out, and it is written to defer
to the profile rather than to encode any one person's search.
"""

from __future__ import annotations

import json
import re

from . import targeting
from .llm import LLM
from .models import Role

# The fallback rubric, used only when the profile has no `scoring.rubric`.
# (key, points, guidance, must_have). Every judgement in it points back at the
# profile; none of it says which level, function or industry is "right".
_DEFAULT_RUBRIC: tuple[tuple[str, int, str, bool], ...] = (
    ("seniority_fit", 25,
     "Is this the level and kind of job this person is looking for? Judge "
     "against the target titles and seniority in their profile and the "
     "aspirations they wrote. Full marks when level and function both line "
     "up; 0 when the role is clearly below the level they target, or a "
     "senior title in a function they are not looking for. Judge the SCOPE "
     "of the mandate, not its hours or duration: fractional, interim, "
     "contract and part-time engagements are in scope and must not be marked "
     "down for being non-permanent unless the profile says the person wants "
     "permanent full-time work only.",
     True),
    ("domain_fit", 30,
     "Score the ROLE'S PRODUCT AREA FIRST, and the company's industry only as "
     "context. The target areas are {domains}. Full marks when the role owns "
     "one of those, WHEREVER it sits: a role owning a target area inside a "
     "company from a completely different industry is still a FULL MARKS "
     "match, so do not mark it down for the employer not being classified "
     "in the target industry. Conversely a role at a well-known company in "
     "the right industry that owns something else entirely scores low. Full "
     "marks go to {domain_full_marks}. Partial for {domain_adjacent}. Near 0 "
     "only when the role's own area is unrelated to the target areas.",
     True),
    ("scope_ownership", 20,
     "Does the role carry the kind of ownership and decision rights this "
     "person is looking for, judged against their aspirations and what their "
     "background shows they have owned? Full marks when the remit matches "
     "what they want; partial for a narrower slice of it; low for a "
     "supporting or advisory remit. A fractional or interim leader who owns "
     "the function outright owns it: part-time hours are not reduced scope.",
     True),
    ("location_fit", 15,
     "A PREFERENCE, not a gate. {preferred} earns full marks; somewhere else "
     "within an allowed country earns partial credit (around a third); "
     "somewhere that fails the location preference entirely earns little or "
     "none. Score it and move on: do not refuse to score a role, or zero its "
     "other components, because of where it is. The description wins over the "
     "location field: ATS headers often say 'Remote' for roles whose posting "
     "then requires a named office, hybrid days or residence in a specific "
     "metro. If the description names a place requirement, score that and say "
     "so in the rationale.",
     False),
    ("company_fit", 10,
     "Is this a company this person would want to join, judged against "
     "anything their profile says about company stage, size, mission or "
     "industries to avoid? Where the profile says nothing, score the middle "
     "of the range unless the posting shows obvious org-health red flags.",
     False),
)

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_RUBRIC_TOTAL = 100


class RubricError(ValueError):
    """`scoring.rubric` in the profile is malformed. Raised before any paid
    call, so a typo costs nothing."""


def _user_rubric(profile: dict) -> list | None:
    scoring = (profile or {}).get("scoring") or {}
    if not isinstance(scoring, dict):
        raise RubricError("`scoring:` in the profile must be a mapping.")
    raw = scoring.get("rubric")
    if raw in (None, [], ""):
        return None
    if not isinstance(raw, list):
        raise RubricError("`scoring.rubric` must be a list of components.")
    out, seen = [], set()
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise RubricError(f"scoring.rubric item {i} must be a mapping "
                              "with key, points and guidance.")
        key = str(item.get("key", "")).strip()
        if not _KEY_RE.match(key):
            raise RubricError(
                f"scoring.rubric item {i}: key {key!r} must be lowercase "
                "letters, digits and underscores, starting with a letter.")
        if key in seen:
            raise RubricError(f"scoring.rubric: key {key!r} appears twice.")
        seen.add(key)
        points = item.get("points")
        if isinstance(points, bool) or not isinstance(points, int) or points <= 0:
            raise RubricError(
                f"scoring.rubric {key}: points must be a whole number above 0.")
        guidance = str(item.get("guidance") or "").strip()
        if not guidance:
            raise RubricError(
                f"scoring.rubric {key}: guidance is empty. Tell the scorer "
                "what full marks and zero look like.")
        out.append((key, points, " ".join(guidance.split()),
                    bool(item.get("must_have", False))))
    total = sum(p for _, p, _, _ in out)
    if total != _RUBRIC_TOTAL:
        raise RubricError(
            f"scoring.rubric points add up to {total}; they must add up to "
            f"{_RUBRIC_TOTAL} so that search.min_relevance_score means the "
            "same thing whatever the rubric.")
    return out


def rubric(profile: dict | None = None) -> tuple[tuple[str, int, str], ...]:
    """The rubric this profile scores against, as (key, points, guidance).

    The user's `scoring.rubric` when there is one, else the fallback above.
    Either way, `{domains}`, `{domain_full_marks}`, `{domain_adjacent}` and
    `{preferred}` in the guidance are filled from `targeting:`, so a custom
    rubric can reuse them. Raises RubricError on a malformed rubric.
    """
    p = profile or {}
    components = _user_rubric(p) or list(_DEFAULT_RUBRIC)
    subs = {
        "domains": targeting.domains_phrase(p),
        "domain_full_marks": targeting.domain_full_marks(p),
        "domain_adjacent": targeting.domain_adjacent(p),
        "preferred": targeting._upper_first(targeting.preferred_phrase(p)),
    }
    out = []
    for key, weight, desc, _ in components:
        for name, val in subs.items():
            desc = desc.replace("{" + name + "}", val)
        out.append((key, weight, desc))
    return tuple(out)


def must_haves(profile: dict | None = None) -> tuple[str, ...]:
    """Components where a 0 disqualifies a role whatever its total."""
    components = _user_rubric(profile or {}) or list(_DEFAULT_RUBRIC)
    return tuple(k for k, _, _, must in components if must)


# The fallback rubric resolved with an empty profile. Callers that have a
# profile should use rubric(profile) instead.
RUBRIC: tuple[tuple[str, int, str], ...] = rubric()

_MAX_TOTAL = _RUBRIC_TOTAL


def _rubric_block(profile: dict | None = None) -> str:
    lines = []
    for key, weight, guidance in rubric(profile):
        lines.append(f"  {key} (0-{weight}): {guidance}")
    return "\n".join(lines)


def _or_list(keys) -> str:
    keys = list(keys)
    return keys[0] if len(keys) == 1 else ", ".join(keys[:-1]) + " or " + keys[-1]


_PROMPT = """\
Score how well each role below matches this person (their full profile,
resume, constraints and already-applied list are in your system prompt).

Score each role against THIS RUBRIC and nothing else. Award each component
independently, then sum them. The total must equal the sum of the parts.

{rubric}
{disqualify}
Total = sum of the components, 0-{max_total}.{reference} Do not compress
everything into the middle: if a role is a poor fit, score it low and say why.

Judge from the description text where it is present. Where a role has little
or no description, say so plainly in the rationale and score conservatively
on what the title and location actually support, rather than assuming.
{learnings}
Roles (JSON):
{roles}

Return ONLY a JSON array, one object per role IN THE SAME ORDER, each with:
{fields}
  - relevance_score  (integer, the sum of the components)
  - rationale        (one or two sentences naming the components that drove
                      the score, and citing the specific evidence used)
"""


def build_prompt(profile: dict | None, roles_json: str,
                 learnings_block: str = "") -> str:
    p = profile or {}
    comps = rubric(p)
    musts = must_haves(p)
    disqualify = ""
    if musts:
        disqualify = (
            f"\nA 0 on {_or_list(musts)} DISQUALIFIES the role whatever its "
            "total. Give a 0 there only when you are sure; if a role is partly "
            "relevant, give partial credit and say why.\n")
    threshold = int((p.get("search") or {}).get("min_relevance_score", 70) or 0)
    reference = (f" For reference: this person treats {threshold}+ as worth "
                 "applying to." if threshold > 0 else "")
    fields = "\n".join(f"  - {key}  (integer 0-{weight})"
                       for key, weight, _ in comps)
    return _PROMPT.format(
        rubric=_rubric_block(p), disqualify=disqualify, max_total=_MAX_TOTAL,
        reference=reference, learnings=learnings_block, roles=roles_json,
        fields=fields)


def _coerce_component(value: object, weight: int) -> int:
    try:
        return max(0, min(int(value), weight))
    except (TypeError, ValueError):
        return 0


# How many roles to score per model call. Scoring used to send every role in
# ONE call, which was fine while the location filter cut the field to ~10 and
# fatal the moment it did not: once location stopped being a filter, 87
# roles went into a single request and the model returned an EMPTY
# response — 87 objects at ~100 output tokens each cannot fit in max_tokens
# 8000. The run died at extract_json with "No JSON found in model output".
# 20 keeps each response to roughly a quarter of the budget.
_SCORE_BATCH = 20
# Scoring output is the binding constraint, not input: each role's object
# carries a rationale sentence. Raised from 8000 after two batches of 20 came
# back unparseable in one run, costing 40 of ~140 roles their scores.
_SCORE_MAX_TOKENS = 16000


def salvage_json_array(text: str) -> list:
    """Decode as many leading objects of a JSON array as are intact.

    json.JSONDecoder.raw_decode is all-or-nothing: one truncated object at the
    end throws away the nineteen good ones before it. In one run that cost 40
    roles their scores.

    Recovering a PREFIX is safe here precisely because scoring is positional —
    _score_batch zips results onto roles in order — so objects 0..k-1 still
    land on the right roles, and only the tail falls back to neutral.
    """
    if not text:
        return []
    fenced = re.search(r"```(?:json)?\s*(.*?)(?:```|$)", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text
    start = candidate.find("[")
    if start == -1:
        return []
    decoder = json.JSONDecoder()
    i, out = start + 1, []
    while i < len(candidate):
        while i < len(candidate) and candidate[i] in " \t\r\n,":
            i += 1
        if i >= len(candidate) or candidate[i] == "]":
            break
        try:
            obj, end = decoder.raw_decode(candidate, i)
        except ValueError:
            break          # truncated or malformed from here on
        out.append(obj)
        i = end
    return out


def _neutral(roles: list[Role], why: str) -> list[Role]:
    for r in roles:
        r.relevance_score = 0
        r.rationale = f"Could not score ({why})."
        # Left EMPTY on purpose: gate_hard_requirements never disqualifies a
        # role with no breakdown, so a scoring failure cannot masquerade as a
        # positive judgement that the role fails a hard requirement.
        r.score_breakdown = {}
    return roles


def _profile_of(llm: LLM) -> dict:
    settings = getattr(llm, "settings", None)
    return (getattr(settings, "profile", None) or {}) if settings else {}


def _score_batch(llm: LLM, roles: list[Role], learnings_block: str) -> list[Role]:
    """Score one batch. Never raises on a model failure: a failed batch scores
    neutral and the rest of the run continues."""
    profile = _profile_of(llm)
    components = rubric(profile)
    payload = json.dumps(
        [
            {
                "company": r.company,
                "title": r.title,
                "location": r.location,
                "description": r.description,
            }
            for r in roles
        ],
        indent=2,
    )
    try:
        raw = llm.complete(
            build_prompt(profile, payload, learnings_block),
            max_tokens=_SCORE_MAX_TOKENS,
        )
    except Exception as e:
        print(f"    scoring batch of {len(roles)} failed: {type(e).__name__}")
        return _neutral(roles, f"{type(e).__name__}")

    try:
        scores = llm.extract_json(raw)
    except ValueError:
        scores = None

    if not isinstance(scores, list):
        # Salvage whatever prefix of the array is intact rather than writing
        # off the batch. In one run two batches came back unparseable and
        # all 40 roles scored 0; the good objects in them were thrown away
        # with the bad ones.
        scores = salvage_json_array(raw)
        if scores:
            print(f"    scoring batch of {len(roles)}: recovered "
                  f"{len(scores)} score(s) from a malformed response")
        else:
            # Log the CONTENT, not just the length. The previous version
            # printed "(9041 chars)" and nothing else, which made the cause
            # impossible to work out after the fact.
            head = (raw or "")[:180].replace("\n", " ")
            tail = (raw or "")[-180:].replace("\n", " ")
            print(f"    scoring batch of {len(roles)} returned unparseable "
                  f"output ({len(raw or '')} chars)\n"
                  f"      starts: {head!r}\n      ends: {tail!r}")
            return _neutral(roles, "unparseable model output")

    if len(scores) > len(roles):
        print(f"    scoring batch of {len(roles)} returned {len(scores)} "
              f"score(s) — ignoring the surplus")
        scores = scores[:len(roles)]
    elif len(scores) < len(roles):
        # Positional alignment means the prefix is still trustworthy; only the
        # unmatched tail is neutral.
        missing = len(roles) - len(scores)
        print(f"    scoring batch of {len(roles)}: {missing} role(s) had no "
              f"score in the response — neutral for those only")
        _neutral(roles[len(scores):], "no score returned for this role")

    for role, s in zip(roles, scores):
        if not isinstance(s, dict):
            s = {}
        breakdown = {
            key: _coerce_component(s.get(key), weight)
            for key, weight, _ in components
        }
        role.score_breakdown = breakdown
        # Trust the components over the model's own total: the sum is what the
        # rubric actually justifies, and it keeps the score reproducible from
        # the parts shown to the user.
        role.relevance_score = sum(breakdown.values())
        role.rationale = str(s.get("rationale", ""))
    return roles


def score_roles(llm: LLM, roles: list[Role], learnings: str = "") -> list[Role]:
    if not roles:
        return []
    learnings_block = f"\n{learnings}\n" if learnings else ""
    batches = [roles[i:i + _SCORE_BATCH] for i in range(0, len(roles), _SCORE_BATCH)]
    if len(batches) > 1:
        print(f"  scoring {len(roles)} role(s) in {len(batches)} batches "
              f"of up to {_SCORE_BATCH}")
    out: list[Role] = []
    for batch in batches:
        out.extend(_score_batch(llm, batch, learnings_block))
    unscored = sum(1 for r in out if not r.score_breakdown)
    if unscored:
        print(f"  WARNING: {unscored} role(s) could not be scored and will not "
              f"clear the threshold — see the batch error(s) above")
    out.sort(key=lambda r: r.relevance_score, reverse=True)
    return out


def format_breakdown(role: Role, profile: dict | None = None) -> str:
    """One-line, human-readable decomposition of a role's score."""
    if not role.score_breakdown:
        return ""
    weights = {k: w for k, w, _ in rubric(profile)}
    parts = [
        f"{key} {score}/{weights[key]}" if key in weights else f"{key} {score}"
        for key, score in role.score_breakdown.items()
    ]
    return " · ".join(parts)
