"""Orchestrates a full run: discover -> dedup -> score -> approve -> apply -> outreach."""

from __future__ import annotations

from . import apply as apply_mod
from . import approval, discovery, feedback, linkedin, matching, notify, targeting, verify
from .config import Settings
from .llm import LLM
from .models import Role
from .store import Store

import re

# Locations the user will consider. Hard constraint (relocate=False): a role is
# acceptable only if it is remote in an allowed country, or in a preferred place.
#
# This is deliberately an ALLOWLIST. It used to be a blocklist of ~16 non-US
# regions, which meant any country not on the list silently passed: "Remote -
# Malaysia", "Remote - Japan", "Remote - Nigeria" all returned True. Against a
# strict preferred-location constraint the safe default for an unrecognized
# geography is REJECT, not accept — so a role now has to positively look like
# a preferred place, an allowed country, or an unqualified remote posting.
# Preferred-metro tokens. EMPTY by default: the preferred places come from
# `targeting.preferred_locations` in the profile, lowercased, and are passed in
# per call. With none set, only a remote role inside an allowed country counts
# as "preferred" — nothing is dropped either way, this only labels and scores.
_DEFAULT_PREFERRED: tuple[str, ...] = ()
# NOTE: a below-threshold fallback used to live here — when nothing cleared
# min_relevance_score the top 3 were surfaced anyway, so a run was never
# silently empty. It was removed. It existed because zero-result weeks were
# common, but those were caused by broken plumbing (most ATS boards
# unreadable, an expired scheduler token, a dependency missing from
# requirements), not by a bar set too high. With the plumbing fixed, real
# roles came through on their own, while the fallback's one notable
# contribution was a batch of junk issues. An honest zero is better than
# three roles the user will reject.
# A location naming the US and nothing more specific. Real case: a Head of
# Product posting whose location was literally "USA". Too ambiguous to
# place in or out of scope, so treat it like the unknown-location case and
# don't auto-drop it.
_BARE_COUNTRY_TOKENS = {"usa", "us", "united", "states", "america"}
# Phrases that positively mean "the US is one of the eligible locations".
# "latin america" / "south america" are stripped before matching so they can't
# false-positive on the substring "america".
_US_PHRASES = ("united states", "u.s.", "usa", "north america", "americas")
# Full state names only — NOT 2-letter abbreviations. "OR"/"IN"/"ME"/"OK" etc.
# collide with ordinary English words ("Canada or United States" contains
# "or"), which would wrongly mark non-US postings as US.
_US_STATES = (
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming",
)
# Words carrying no geographic meaning. A remote posting whose only remaining
# tokens are these names no place at all ("Remote", "Fully Remote",
# "Remote - Anywhere"), so it stays eligible rather than being over-dropped.
_LOCATION_FILLER = {
    "remote", "fully", "anywhere", "flexible", "wfh", "work", "from", "home",
    "hybrid", "optional", "or", "and", "based", "within", "global",
    "worldwide", "distributed", "first", "friendly", "location", "locations",
    "any", "all", "n", "a", "office", "onsite", "in", "the",
}


def _mentions_us(s: str) -> bool:
    """True if the location string positively names the US or a US state."""
    stripped = s.replace("latin america", "").replace("south america", "")
    if any(p in stripped for p in _US_PHRASES):
        return True
    if any(st in stripped for st in _US_STATES):
        return True
    return "us" in set(re.findall(r"[a-z]+", stripped))


# ── US-only filter ──────────────────────────────────────────────────────────
#
# A country filter ("surface only roles in country X") is NOT the same thing
# as the older location filter that was removed. That one required a
# preferred metro or remote-in-country, so it dropped every ONSITE role
# elsewhere in the allowed country —
# location_ok("New York, NY") and location_ok("San Francisco, CA") are both
# False. "US based" plainly includes those, so this needs its own predicate.
#
# "City, XX" is the one safe way to use two-letter state codes: bare "OR",
# "IN" and "ME" collide with ordinary words, which is why _US_STATES holds
# full names only. Anchored to a comma, "San Francisco, CA" is unambiguous.
_US_STATE_CODE_RE = re.compile(
    r",\s*(a[klrz]|c[aot]|d[ce]|fl|ga|hi|i[adln]|k[sy]|la|m[adeinost]|"
    r"n[cdehjmvy]|o[hkr]|pa|ri|s[cd]|t[nx]|ut|v[at]|w[aivy])\b")
# Places that positively mean "not the US". Only used AFTER the US checks, so
# a collision resolves in favour of the US: "Dublin, OH" matches the state
# code first, "Georgia" matches the US state first.
_NON_US = (
    # regions
    "emea", "apac", "latam", "latin america", "south america", "europe",
    "european", "middle east", "africa", "oceania", "southeast asia",
    # countries
    "united kingdom", "england", "scotland", "wales", "ireland", "canada",
    "mexico", "brazil", "argentina", "chile", "colombia", "peru", "uruguay",
    "germany", "france", "spain", "portugal", "netherlands", "belgium",
    "switzerland", "austria", "italy", "poland", "sweden", "norway",
    "denmark", "finland", "czech", "romania", "bulgaria", "greece", "turkey",
    "ukraine", "lithuania", "latvia", "estonia", "hungary", "serbia",
    "croatia", "israel", "india", "china", "hong kong", "singapore",
    "japan", "korea", "australia", "new zealand", "philippines", "indonesia",
    "malaysia", "thailand", "vietnam", "taiwan", "pakistan", "nigeria",
    "kenya", "south africa", "egypt", "united arab emirates", "saudi",
    # unambiguous non-US cities (ones that collide with a US place — Dublin,
    # Birmingham, Manchester, Ontario, San Jose — are deliberately absent)
    "london", "berlin", "munich", "paris", "madrid", "barcelona",
    "amsterdam", "lisbon", "warsaw", "stockholm", "copenhagen", "helsinki",
    "milan", "zurich", "geneva", "vienna", "brussels", "prague", "bucharest",
    "istanbul", "tel aviv", "bangalore", "bengaluru", "mumbai", "hyderabad",
    "gurgaon", "beijing", "shanghai", "shenzhen", "tokyo", "osaka", "seoul",
    "sydney", "melbourne", "brisbane", "auckland", "manila", "cebu",
    "taguig", "makati", "jakarta", "kuala lumpur", "bangkok", "taipei",
    "toronto", "vancouver", "montreal", "mexico city", "guadalajara",
    "monterrey", "sao paulo", "bogota", "buenos aires", "montevideo",
    "lagos", "nairobi", "cape town", "johannesburg", "cairo", "dubai",
    "abu dhabi", "riyadh",
)
# Two-letter codes for the non-US countries that actually show up in this
# funnel, anchored to a comma the same way the state codes are.
_NON_US_CODE_RE = re.compile(
    r",\s*(uk|ca?n|mx|br|de|fr|es|pt|nl|be|ch|at|it|pl|se|no|dk|fi|ie|il|"
    r"in|cn|hk|sg|jp|kr|au|nz|ph|id|my|th|vn|tw|ae|za|ng|ke|eg)\b")


def is_in_allowed_countries(loc: str, allowed: list[str] | None = None) -> bool:
    """True unless `loc` positively says the role is outside `allowed`.

    `allowed` comes from `targeting.countries` in the profile. An EMPTY list
    means no country filter at all — every location passes — which is the
    default for a fresh clone.

    Only "US" has a built-in vocabulary (state names, state codes, and the
    non-US places that collide with them). Any other country code is treated
    as unknown and nothing is filtered, rather than guessing and silently
    deleting real roles. Add a vocabulary here if you need another country.
    """
    allowed = [c.upper() for c in (allowed or [])]
    if not allowed:
        return True
    if allowed != ["US"]:
        return True        # no vocabulary for it; filter nothing
    return is_us_based(loc)


def is_us_based(loc: str) -> bool:
    """True unless the location positively says the role is outside the US.

    Asymmetric on purpose. A positive US signal keeps the role; positive
    non-US evidence drops it; anything else — an empty location, a bare
    "Remote", an unrecognised string — is KEPT. Silently hiding real US roles
    has been this pipeline's most expensive recurring failure, and verify.py
    re-grounds the location from the posting itself before this runs a second
    time, so an ambiguous role gets judged again on better data.

    Unlike location_ok this accepts US onsite anywhere: "New York, NY" and
    "San Francisco, CA" are US-based roles.

    Evidence is weighed strongest-first, because two-letter codes are
    ambiguous across countries: "DE" is both Delaware and Germany, so
    "Berlin, DE" must not read as Delaware. A spelled-out place name outranks
    any code; only then do the codes break the tie.
    """
    s = (loc or "").strip().lower()
    if not s:
        return True
    # 1. Spelled-out US evidence.
    if _mentions_us(s):
        return True
    # 2. Spelled-out non-US evidence. Beats a state code, so "Berlin, DE" is
    #    Germany while "Wilmington, DE" still falls through to Delaware.
    if any(p in s for p in _NON_US):
        return False
    # 3. Two-letter codes, anchored to a comma.
    if _US_STATE_CODE_RE.search(s):
        return True
    if _NON_US_CODE_RE.search(s):
        return False
    # 4. Nothing conclusive — keep it and let verify.py reground the location.
    return True


def location_ok(loc: str, preferred: "list[str] | tuple[str, ...] | None" = None) -> bool:
    """True if a location matches the PREFERRED shape: remote-US, or the
    preferred metro. This only LABELS — it drops nothing. The
    preferred places are passed in from targeting.preferred_locations; with
    none configured, only a remote in-country role counts as preferred.
    """
    s = (loc or "").strip().lower()
    if not s:
        return True  # unknown location -> don't over-drop; discovery sets this
    tokens = set(re.findall(r"[a-z]+", s))
    pref = tuple(t.lower() for t in (preferred or _DEFAULT_PREFERRED))

    # A preferred place in any form is always in scope.
    if pref and any(t in s for t in pref):
        return True

    # "USA" / "United States" with nothing else — ambiguous, keep it.
    if tokens and tokens <= _BARE_COUNTRY_TOKENS:
        return True

    # Everything else must be REMOTE to qualify; an onsite role outside a
    # preferred place
    # is out of scope regardless of which city it names.
    if "remote" not in s and "anywhere" not in s and "work from home" not in s:
        return False

    # A remote posting naming several regions is fine as long as the US is one
    # of them — "Remote within Canada or United States" is eligible
    # even though it also names Canada.
    if _mentions_us(s):
        return True

    # Remote with no geography at all ("Remote", "Fully Remote — Anywhere").
    # Ambiguous rather than a confirmed non-match, so keep it; verify.py
    # grounds the real location from the ATS API before this runs again.
    if not (tokens - _LOCATION_FILLER):
        return True

    # Remote, but the only geography named is somewhere other than the US.
    return False



def suppress_already_applied(roles, index) -> tuple[list, int]:
    """Drop roles the user has already applied to; flag the ambiguous ones.

    An exact company+title hit is removed outright. A partial hit — the
    profile entry is a prefix of the role's title or vice versa — is KEPT and
    annotated, because one free-text profile line can sit between two real
    roles at the same company, and silently hiding a role the user never
    applied to is the worse failure of the two.
    """
    kept, dropped = [], 0
    for r in roles:
        hit = feedback.applied_match(r.company, r.title, index)
        if hit and hit[0] == "exact":
            dropped += 1
            continue
        if hit:
            r.notes = (r.notes + " " if r.notes else "") + (
                f"⚠️ You may have already applied to this — your profile lists "
                f"\"{hit[1]}\". Check before applying again.")
        kept.append(r)
    return kept, dropped


# Which components are must-haves is the user's call: `must_have: true` on a
# component of `scoring.rubric`. Why it exists: a role once scored 50 with 0
# on product area and still cleared the bar on the rest: right level, right
# shape, entirely the wrong area. The scoring prompt tells the model a 0 on a
# must-have disqualifies, so it gives partial credit when unsure.


# The one drop reason definitive enough to blacklist a posting on. It is two
# independent signals — the ATS API says no such job AND the company's own
# board listing has no role with that title — and no model judgement is
# involved. Model-read "looks closed" verdicts are deliberately NOT recorded:
# a misread would bury a live role for six months.
_DEAD_FOR_GOOD = "ATS API 404 and no title match on the board"


_OUT_OF_SCOPE_NOTE = ("📍 Outside your preferred locations — surfaced anyway "
                      "because only the country is filtered; your call.")


def label_out_of_scope(roles, preferred: "list[str] | None" = None) -> int:
    """Mark roles outside the profile's preferred locations. Drops nothing.

    Location stopped being a filter (beyond the optional country list). The
    label replaces it: when most of a run's candidates were being dropped on
    geography, a shortlist without this marker would mean opening every issue
    to find out where the role is.
    """
    n = 0
    for r in roles:
        if location_ok(r.location, preferred):
            continue
        if _OUT_OF_SCOPE_NOTE not in (r.notes or ""):
            r.notes = f"{r.notes} {_OUT_OF_SCOPE_NOTE}".strip() if r.notes \
                else _OUT_OF_SCOPE_NOTE
        n += 1
    return n


def remember_dead_postings(store, dropped) -> int:
    """Record definitively-dead postings so they stop coming back every week.

    verify.filter_open printed its drops and threw them away, so nothing in
    the pipeline ever learned that a posting does not exist. The cost of that
    was not theoretical: two dead Greenhouse postings were rediscovered,
    re-scored and re-dropped on three separate runs. On the last of those they
    were the #1 and #2 scored roles of the entire run, in the 90s, and the week
    ended with nothing surfaced.

    Recording them is safe precisely because Role.ats_key is the ATS's own
    posting id and those ids are never reused: a 404 means that posting is
    gone, not that it moved. A genuine repost arrives with a new id and is
    still found.
    """
    n = 0
    for role, why in dropped or []:
        if why != _DEAD_FOR_GOOD:
            continue
        store.record_role(role, "closed", notes=why)
        n += 1
    if n:
        print(f"  remembered {n} dead posting(s) so they are not rediscovered")
    return n


def gate_hard_requirements(roles, profile: dict | None = None):
    """Split roles into (kept, [(role, why), …]) on the rubric's must-haves.

    Scoring is a weighted sum, so a role can bank points in the categories
    that do not matter and arrive at a respectable total while failing one
    that does. A "Creative Director" scored 24 with seniority_fit
    0/25 and scope_ownership 0/20 — the 24 came from location (15/15) and
    company (7/10). Eight such roles were scored in a single run, none of them
    the job being searched for, and no total should be able to rescue one.

    A 0 on a must-have means the scorer positively judged the role to fail it,
    not that it was unsure. Every gated role is printed with its breakdown, so
    a wrong 0 is visible in the log rather than disappearing silently.
    """
    musts = matching.must_haves(profile)
    kept, gated = [], []
    for r in roles:
        failed = [k for k in musts
                  if (r.score_breakdown or {}).get(k) == 0]
        if failed:
            gated.append((r, " and ".join(f"{k} 0" for k in failed)))
        else:
            kept.append(r)
    return kept, gated


def _role_issue(role: Role, profile: dict | None = None) -> tuple[str, str]:
    """Build the (title, body) for a per-role GitHub issue."""
    title = f"[{role.relevance_score}] {role.title} @ {role.company}"
    body = (
        f"**Fit score: {role.relevance_score} / 100**\n\n"
        + (f"**How that score was reached:** {matching.format_breakdown(role, profile)}\n\n"
           if role.score_breakdown else "")
        + f"**Why:** {role.rationale}\n\n"
        f"- **Location:** {role.location or 'n/a'}\n"
        f"- **Apply:** {role.apply_url}\n"
        + (f"- **Found via:** {role.source_url}\n" if role.source_url else "")
        + (f"- **Note:** {role.notes}\n" if role.notes else "")
        + (f"\n{role.description}\n" if role.description else "")
        + "\n---\n"
        "When you're done, **comment your decision and close this issue** so the "
        "agent learns from it:\n"
        "- `Applied`\n"
        "- `Rejected — reason: <why, in your own words>`\n"
        f"\n<!-- job-agent fp:{role.fingerprint} -->\n"
    )
    return title, body


def _write_issue_files(settings: Settings, roles: list[Role]) -> None:
    """Write one issue file per role for the workflow to post as GitHub issues.

    Each file's first line is the issue title; the rest is the body. Controlled
    by JOB_AGENT_ISSUE_DIR so it's a no-op for local laptop runs.
    """
    import os

    out_dir = os.environ.get("JOB_AGENT_ISSUE_DIR")
    if not out_dir or not roles:
        return
    os.makedirs(out_dir, exist_ok=True)
    for i, role in enumerate(roles, 1):
        title, body = _role_issue(role, settings.profile)
        with open(os.path.join(out_dir, f"issue_{i:03d}.md"), "w", encoding="utf-8") as f:
            f.write(title + "\n" + body)
    print(f"  wrote {len(roles)} issue file(s) to {out_dir}/")


def _maybe_write_digest(settings: Settings, roles) -> None:
    """Write the surfaced-roles digest to JOB_AGENT_DIGEST_FILE if set.

    Used by the GitHub Actions workflow to turn results into a GitHub Issue.
    Writes nothing when there are no roles (so the workflow skips the issue).
    """
    import os

    path = os.environ.get("JOB_AGENT_DIGEST_FILE")
    if not path or not roles:
        return
    body = notify.format_digest(roles, settings.dedup_months)
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)
    print(f"  wrote digest to {path}")


def profile_problem(profile: dict) -> str:
    """Why this profile cannot drive a run, or "" if it can.

    Checked before anything paid runs. The template holds no search logic of
    its own, so a profile that is still the shipped example, or that has no
    rubric, would be searching on someone else's terms or on none.
    """
    email = str((profile.get("identity") or {}).get("email") or "")
    if email.lower().endswith("@example.com"):
        return ("config/profile.yaml is still the fictional example (its email "
                "is an @example.com address). Replace it with your own details, "
                "targeting and scoring rubric before running.")
    try:
        matching.rubric(profile)
    except matching.RubricError as e:
        return str(e)
    return ""


def run(settings: Settings, *, do_outreach: bool = True, dry_run: bool = False) -> None:
    # A typo in `scoring.rubric` should cost nothing, not a week's searches.
    problem = profile_problem(settings.profile)
    if problem:
        print(f"✗ Not running: {problem}")
        raise SystemExit(2)

    llm = LLM(settings)
    store = Store(settings.db_path)

    # Learn from the user's decisions on previously surfaced roles (their issue
    # comments/closures). Best-effort: returns "" if unavailable.
    print("→ Reading your feedback on past roles…")
    already_applied = settings.profile.get("already_applied") or []
    learnings = feedback.sync(store, already_applied_yaml=already_applied)
    if learnings:
        print("  applying your feedback to this run's search and scoring")

    print("→ Discovering open roles via a wide web search…")
    angles_per_run = int(settings.profile.get("search", {}).get("angles_per_run", 3))
    total_angles = len(discovery._build_angles(settings.profile))
    n_groups = -(-total_angles // angles_per_run) if 0 < angles_per_run < total_angles else 1
    rotation_index = store.next_rotation_index("angle_rotation", n_groups)
    roles = discovery.discover_roles(llm, settings.max_results_per_run, learnings,
                                      rotation_index=rotation_index)
    print(f"  found {len(roles)} candidate roles")

    # Country filter comes from `targeting.countries` in the profile. Empty =
    # no geography filter at all, which is the default for a fresh clone.
    # Inside an allowed country nothing is dropped: location_ok only LABELS,
    # and location_fit keeps its 15 points so a preferred location still
    # outranks an equivalent role elsewhere on the capped shortlist.
    allowed_countries = targeting.countries(settings.profile)
    preferred_places = targeting.preferred_locations(settings.profile)
    # (Historical note, kept because it explains the shape of the code.)
    # A country filter is narrower than "no location filter" but much wider
    # than the preferred-place filter it replaced: that filter wanted a preferred metro or
    # remote-in-country and so
    # dropped in-country onsite roles everywhere else, while the country
    # filter keeps any in-country location. Inside the country, location_ok
    # still LABELS anything that is not preferred, and location_fit still
    # carries 15 points, so a preferred or remote role outranks an onsite one
    # elsewhere on the capped shortlist.
    before_loc = len(roles)
    roles = [r for r in roles if is_in_allowed_countries(r.location, allowed_countries)]
    dropped_non_us = before_loc - len(roles)
    out_of_scope = sum(1 for r in roles if not location_ok(r.location, preferred_places))
    print(f"  {dropped_non_us} dropped as outside your countries ({len(roles)} remain; "
          f"{out_of_scope} outside your preferred locations — labelled, not dropped)")

    # Already-applied suppression, in code rather than in the prompt. The
    # scoring prompt has always asked the model not to re-surface these; on
    # in one observed run it surfaced a role at 99/100 that was the FIRST line
    # of that list. An exact company+title hit is dropped outright; a partial
    # hit is kept but flagged, because one profile entry can sit ambiguously
    # between two real roles at the same company.
    applied_idx = feedback.applied_index(already_applied)
    if applied_idx:
        roles, dropped = suppress_already_applied(roles, applied_idx)
        if dropped:
            print(f"  {dropped} dropped — already applied (exact company + title match)")

    roles = store.filter_new_roles(roles, settings.dedup_months)
    print(f"  {len(roles)} remain after dropping roles seen in the last "
          f"{settings.dedup_months} months")
    if not roles:
        print("Nothing new to surface. Done.")
        print(f"→ Cost: {llm.usage_summary()}")
        return

    print("→ Scoring relevance…")
    roles = matching.score_roles(llm, roles, learnings)  # sorted high→low by score
    # Always show what was scored and what it scored. Printing only the
    # surviving count made a threshold-driven zero indistinguishable from
    # "found nothing" — a run reported "0 role(s) at/above score 45" with no
    # way to tell whether the candidates scored 44 or 12.
    for r in roles[:15]:
        print(f"    scored [{r.relevance_score:>3}] {r.title} @ {r.company}")
        detail = matching.format_breakdown(r, settings.profile)
        if detail:
            print(f"           {detail}")
    if len(roles) > 15:
        print(f"    … and {len(roles) - 15} more")

    roles, gated = gate_hard_requirements(roles, settings.profile)
    for r, why in gated:
        print(f"    gated [{r.relevance_score:>3}] {r.title} @ {r.company} — {why}")
    if gated:
        print(f"  {len(gated)} role(s) disqualified on a hard requirement")

    threshold = settings.min_relevance_score
    if threshold > 0:
        keep = [r for r in roles if r.relevance_score >= threshold]
        print(f"  {len(keep)} role(s) at/above score {threshold}")
    else:
        # No threshold set: surface every scored role so the scores can be
        # calibrated. (Set search.min_relevance_score > 0 later to filter.)
        keep = roles
        print(f"  surfacing all {len(keep)} scored role(s) (no minimum set)")
    keep = keep[: settings.max_results_per_run]

    print("→ Confirming each role is open and reading its real location…")
    verified_dead: list = []
    keep = verify.filter_open(keep, llm=llm, dropped_out=verified_dead)
    remember_dead_postings(store, verified_dead)
    # Re-apply the country filter to the JD-grounded location. This second
    # pass is the one that matters: an ATS header saying "Remote, US" for a
    # role the posting itself puts in London is exactly the error that once
    # surfaced an out-of-country role, and discovery's guess is not good enough to filter on.
    before_jd = len(keep)
    keep = [r for r in keep if is_in_allowed_countries(r.location, allowed_countries)]
    if before_jd - len(keep):
        print(f"  {before_jd - len(keep)} dropped as outside your countries after reading the "
              f"posting's real location")
    labelled = label_out_of_scope(keep, preferred_places)
    if labelled:
        print(f"  {labelled} in-country role(s) labelled outside your "
              f"preferred locations "
              f"(kept — only the country list filters)")
    if not keep:
        print("No roles could be confirmed open. Surfacing nothing. Done.")
        print(f"→ Cost: {llm.usage_summary()}")
        return

    # For the cloud/GitHub-Actions flow: write one issue file per role (the
    # workflow posts each as its own GitHub Issue) plus a digest for optional
    # email. Both are no-ops for local laptop runs (env vars unset).
    _write_issue_files(settings, keep)
    _maybe_write_digest(settings, keep)

    if dry_run:
        for r in keep:
            print(f"    [{r.relevance_score}] {r.title} @ {r.company} — {r.apply_url}")
        print("(dry-run: no applications or messages)")
        # Record as surfaced so dedup works on the next real run.
        for r in keep:
            store.record_role(r, "surfaced")
        print(f"→ Cost: {llm.usage_summary()}")
        # Scheduled runs are unattended — email the digest so you know to act.
        notify.notify_digest(settings, keep)
        return

    # Interactive run: still send the digest up front so you have the list
    # in your inbox while you work through approvals.
    notify.notify_digest(settings, keep)

    for role in keep:
        store.record_role(role, "surfaced")
        if not approval.confirm_apply(role):
            store.record_role(role, "skipped")
            continue

        store.record_role(role, "approved")
        print("  Opening application page…")
        result = apply_mod.prepare_application(settings, role)
        store.record_role(role, result.status, result.notes)
        print(f"  → marked '{result.status}'")

        if result.status == "applied" and do_outreach:
            _run_outreach(llm, store, role)

    print(f"→ Cost: {llm.usage_summary()}")
    _summary(store)


def _run_outreach(llm: LLM, store: Store, role) -> None:
    print("  Looking for networking contacts…")
    contacts = linkedin.find_contacts(llm, role)
    if not contacts:
        print("  No verifiable contacts found.")
        return
    for contact in contacts:
        linkedin.draft_message(llm, role, contact)
        if approval.confirm_send_message(role, contact):
            store.record_contact(contact, "ready_to_send", role.fingerprint)
            print("  → Copy the message above and send it from your LinkedIn account.")
        else:
            store.record_contact(contact, "skipped", role.fingerprint)


def _summary(store: Store) -> None:
    applied = store.list_applications("applied")
    print("\n" + "=" * 70)
    print(f"Run complete. {len(applied)} application(s) submitted to date.")
