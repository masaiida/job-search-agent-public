"""Score discovered roles for relevance against the user's profile.

The scoring used to be a single instruction — "70+ means a genuinely strong
fit, penalize mismatches" — with no rubric and no weights. The model invented
its own scale on every run, so a 44 and a 12 were not comparable to each
other, let alone across runs, and a fixed cutoff calibrated on one run did
not transfer to the next.

Worse, the model was nearly blind: it received company, title, location and
description, and `description` was EMPTY for every role that came from a
direct board read (which is now the large majority). It was grading a
lowercase board slug and a title string.

Both are fixed. boards.py now carries the real job description, and the
prompt below is an explicit weighted rubric whose components must be
returned individually, so any score can be decomposed and audited:

    seniority_fit    0-25
    domain_fit       0-30
    scope_ownership  0-20
    location_fit     0-15
    trajectory       0-10
                     -----
                     0-100
"""

from __future__ import annotations

import json
import re

from . import targeting
from .llm import LLM
from .models import Role

# The component weights, and the only place they are defined. Rendered into
# the prompt and used to validate what comes back.
_RUBRIC_TEMPLATE: tuple[tuple[str, int, str], ...] = (
    ("seniority_fit", 25,
     "Is the level right? Director / Senior Director / VP / SVP / Head of / "
     "GM / President / CPO all qualify. Award full marks for a genuine "
     "Director-and-above product or GM role; award 0 for anything below "
     "Director (Senior/Group/Principal PM), and 0 for a senior title that is "
     "not a product or GM role (risk, ops, program management, partnerships, "
     "consulting, account management). Judge the SCOPE of the mandate, not "
     "its hours or duration: fractional, interim, contract and part-time "
     "engagements are explicitly in scope and must never be marked down for "
     "being non-permanent or non-full-time. A fractional CPO or an interim "
     "Head of Product is Director+."),
    ("domain_fit", 30,
     "Score the ROLE'S PRODUCT AREA FIRST, and the company's industry only as "
     "context. The target areas are {domains}. Full marks when the role owns "
     "one of those, WHEREVER it sits: a role owning a target product area "
     "inside a company from a completely different industry is still a FULL "
     "MARKS match, because a vertical-software company can run a large org in "
     "that area — do not mark it down for the employer not being classified "
     "in the target industry. Conversely a role at a famous company in the "
     "right industry that owns something else entirely (design systems, "
     "internal tooling, media, trust & safety) is NOT a domain match and "
     "scores low. Full marks go to {domain_full_marks}. Partial for "
     "{domain_adjacent}. Near 0 only when the product area itself is "
     "unrelated to the target areas."),
    ("scope_ownership", 20,
     "Does the role own a product line or a P&L, with real decision rights? "
     "Full marks for owning a product line, a business, or a P&L end to end. "
     "Partial for owning one product surface within a larger org. Low for "
     "narrow feature ownership or a supporting/advisory remit. Score the "
     "mandate the engagement actually carries: a fractional or interim leader "
     "who owns the product function outright owns it and scores as such — "
     "part-time hours are not reduced scope. Score low only when the remit "
     "itself is advisory or narrow."),
    ("location_fit", 15,
     "A PREFERENCE, not a gate. {preferred} earns full marks; somewhere else "
     "within an allowed country earns partial credit (around a third); "
     "somewhere that fails the location preference entirely earns little or "
     "none. Score it and move on — do not refuse to score a role, or zero its "
     "other components, because of where it is. The description wins over the "
     "location field: ATS headers often say 'Remote' for roles whose posting "
     "then requires a named office, hybrid days or residence in a specific "
     "metro. If the description names a place requirement, score that and say "
     "so in the rationale."),
    ("trajectory", 10,
     "Is the company on a real growth path with a credible product function? "
     "Higher for funded, growing, product-led companies. Lower for "
     "turnarounds, maintenance-mode businesses, or obvious org-health red "
     "flags."),
)



def rubric(profile: dict | None = None) -> tuple[tuple[str, int, str], ...]:
    """The rubric with the user's targeting substituted in.

    The STRUCTURE — five components and their weights — is the engineering and
    stays in code. WHAT counts as a domain or a good location comes from
    `targeting:` in the profile, because that is the user's call, not ours.
    """
    p = profile or {}
    subs = {
        "domains": targeting.domains_phrase(p),
        "domain_full_marks": targeting.domain_full_marks(p),
        "domain_adjacent": targeting.domain_adjacent(p),
        "preferred": targeting._upper_first(targeting.preferred_phrase(p)),
    }
    out = []
    for key, weight, desc in _RUBRIC_TEMPLATE:
        for name, val in subs.items():
            desc = desc.replace("{" + name + "}", val)
        out.append((key, weight, desc))
    return tuple(out)


# Resolved with an empty profile: the generic, un-targeted rubric. Callers that
# have a profile should use rubric(profile) instead.
RUBRIC: tuple[tuple[str, int, str], ...] = rubric()

_MAX_TOTAL = sum(w for _, w, _ in RUBRIC)


def _rubric_block(profile: dict | None = None) -> str:
    lines = []
    for key, weight, guidance in rubric(profile):
        lines.append(f"  {key} (0-{weight}): {guidance}")
    return "\n".join(lines)


_PROMPT = """\
Score how well each role below matches this person (their full profile,
resume, constraints and already-applied list are in your system prompt).

Score each role against THIS RUBRIC and nothing else. Award each component
independently, then sum them — the total must equal the sum of the parts.

{rubric}

A 0 on seniority_fit, domain_fit or scope_ownership DISQUALIFIES the role
whatever its total. Give a 0 there only when you are sure; if a role is partly
relevant, give partial credit and say why.

Total = sum of the components, 0-{max_total}. For reference: 70+ is a
genuinely strong fit worth applying to; 45-69 is worth a look; below 45 is
a weak match. Do not compress everything into the middle — if a role is a
poor fit, score it low and say why.

Judge from the description text where it is present. Where a role has little
or no description, say so plainly in the rationale and score conservatively
on what the title and location actually support, rather than assuming.
{learnings}
Roles (JSON):
{roles}

Return ONLY a JSON array, one object per role IN THE SAME ORDER, each with:
  - seniority_fit    (integer 0-25)
  - domain_fit       (integer 0-30)
  - scope_ownership  (integer 0-20)
  - location_fit     (integer 0-15)
  - trajectory       (integer 0-10)
  - relevance_score  (integer, the sum of the five components)
  - rationale        (one or two sentences naming the components that drove
                      the score, and citing the specific evidence used)
"""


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


def _score_batch(llm: LLM, roles: list[Role], learnings_block: str) -> list[Role]:
    """Score one batch. Never raises — a failed batch scores neutral and the
    rest of the run continues."""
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
            _PROMPT.format(
                rubric=_rubric_block(getattr(llm, 'settings', None) and llm.settings.profile or {}),
                max_total=_MAX_TOTAL,
                roles=payload,
                learnings=learnings_block,
            ),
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
            for key, weight, _ in RUBRIC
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


def format_breakdown(role: Role) -> str:
    """One-line, human-readable decomposition of a role's score."""
    if not role.score_breakdown:
        return ""
    parts = [
        f"{key} {role.score_breakdown.get(key, 0)}/{weight}"
        for key, weight, _ in RUBRIC
    ]
    return " · ".join(parts)
