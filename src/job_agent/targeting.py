"""What this agent is hunting for — supplied by the user, not baked into code.

The machinery in this repo is generic: read ATS boards, score against a rubric,
verify each posting is open, file an issue, learn from the decision. WHAT counts
as a match is not generic, and it does not belong in source.

Everything here resolves from `targeting:` in config/profile.yaml. All of it is
optional, and the empty case is a real supported mode rather than a broken one:

  * no `domains` -> the scorer judges a role's product area against the
    `aspirations` you wrote in your profile, which the model already has in its
    system prompt. Less sharp than naming sectors, but correct.
  * no `countries` -> no country filter at all; every location is eligible.
  * no `preferred_locations` -> location scores against whatever your profile
    says about location instead of a hardcoded city.
  * no `titles` -> web search looks for the roles your aspirations describe.

So a fresh clone with an unedited profile hunts nothing in particular and
filters nothing out. Fill `targeting` in to point it somewhere.
"""

from __future__ import annotations

from typing import Any


def _list(profile: dict[str, Any], key: str) -> list[str]:
    raw = (profile.get("targeting") or {}).get(key) or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(x).strip() for x in raw if str(x).strip()]


def _text(profile: dict[str, Any], key: str, default: str = "") -> str:
    raw = (profile.get("targeting") or {}).get(key)
    return str(raw).strip() if raw else default


def domains(profile: dict[str, Any]) -> list[str]:
    """Product areas / sectors that count as a domain match. May be empty."""
    return _list(profile, "domains")


def domains_phrase(profile: dict[str, Any]) -> str:
    """Human phrase for the target domains, for use inside a prompt."""
    d = domains(profile)
    if not d:
        return ("the product areas and industries this person's own profile "
                "says they are targeting (see their aspirations above)")
    if len(d) == 1:
        return d[0]
    return ", ".join(d[:-1]) + " and " + d[-1]


def countries(profile: dict[str, Any]) -> list[str]:
    """Allowed countries, uppercased. Empty means no country filter."""
    return [c.upper() for c in _list(profile, "countries")]


def preferred_locations(profile: dict[str, Any]) -> list[str]:
    """Places that score full marks on location_fit. May be empty."""
    return _list(profile, "preferred_locations")


def _upper_first(s: str) -> str:
    """Capitalise only the first character. str.capitalize() lowercases the
    rest, which turns "San Francisco" into "San francisco"."""
    return s[:1].upper() + s[1:]


def preferred_phrase(profile: dict[str, Any]) -> str:
    p = preferred_locations(profile)
    if not p:
        return "the locations this person's own profile says they prefer"
    if len(p) == 1:
        return p[0]
    return ", ".join(p[:-1]) + " or " + p[-1]


def location_rule(profile: dict[str, Any]) -> str:
    """The location instruction injected into the discovery search prompts."""
    cs, pref = countries(profile), preferred_phrase(profile)
    if not cs:
        return ("LOCATION IS NOT A CONSTRAINT — return strong roles anywhere, "
                f"including onsite and non-local. {_upper_first(pref)} are "
                "preferred and score higher. Report the location accurately.")
    allowed = " or ".join(cs)
    return (f"LOCATION: {allowed} ONLY. The role must be based in {allowed} — "
            f"remote, or onsite/hybrid in ANY city there. {_upper_first(pref)} "
            "are preferred and score higher, but an onsite role elsewhere in "
            f"{allowed} is fully in scope. Do NOT return roles based outside "
            f"{allowed}. Report the location accurately — it is filtered on.")


def domain_full_marks(profile: dict[str, Any]) -> str:
    return _text(profile, "domain_full_marks",
                 "a role that owns one of those product areas end to end")


def domain_adjacent(profile: dict[str, Any]) -> str:
    return _text(profile, "domain_adjacent",
                 "infrastructure or tooling adjacent to those product areas")


def titles(profile: dict[str, Any]) -> list[str]:
    """The job titles this person is searching for. May be empty.

    `targeting.titles`, or `constraints.titles` from older profiles.
    """
    t = _list(profile, "titles")
    if t:
        return t
    raw = (profile.get("constraints") or {}).get("titles") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(x).strip() for x in raw if str(x).strip()]


def titles_phrase(profile: dict[str, Any]) -> str:
    t = titles(profile)
    if not t:
        return ("the roles this person's own profile says they want (their "
                "aspirations, background and any titles or seniority listed)")
    return ", ".join(f'"{x}"' for x in t)


def title_query(profile: dict[str, Any]) -> str:
    """A search-engine OR-group of the person's titles, for site: queries."""
    t = titles(profile)
    if not t:
        return "<the titles this person is looking for>"
    return "(" + " OR ".join(f'"{x}"' for x in t) + ")"
