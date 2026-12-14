"""Discover open roles via a two-phase web search.

Phase 1 – harvest: fan out across sector angles with a relaxed prompt that
returns any URL the model finds (board or ATS). The model is never forced to
omit a role because it couldn't locate the company's ATS link in one pass —
that was the root cause of zero-yield runs.

Phase 2 – resolve: for every lead that still has only a job-board or careers-
index URL, run a short, targeted follow-up search to find the direct ATS
posting URL.  Roles that can't be resolved are dropped after this phase.
"""

from __future__ import annotations

import copy
import datetime
import queue
import re
import threading
import time
from urllib.parse import urlparse

import anthropic as _anthropic

from . import boards
from . import targeting
from .llm import LLM
from .models import Role

# Job-board / aggregator domains that are NOT acceptable as the final apply link.
# Greenhouse, Lever, Ashby, Workday are ATSes — intentionally NOT listed here.
_BOARD_DOMAINS = (
    "linkedin.", "indeed.", "ziprecruiter.", "glassdoor.", "builtin",
    "wellfound.", "angel.co", "monster.", "dice.", "simplyhired.",
    "talent.com", "lensa.", "jobright", "getro.", "jobs.gem.com",
)

# A real posting carries a unique requisition id: a UUID (Lever/Ashby), a
# Workday R-id, a greenhouse gh_jid, or a long numeric id.
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_REQ_ID = re.compile(rf"{_UUID}|gh_jid=\d+|R-?\d{{3,}}|\d{{4,}}", re.IGNORECASE)
# Search / results / listing URLs — never a specific role.
_SEARCH_URL = re.compile(r"[?&](q|query|keyword|keywords|search)=|/search\b|/results\b", re.IGNORECASE)

# Retained-search / confidential-listing platforms where the hiring company is
# often not disclosed ("for our client…"), so there is frequently no public
# company ATS link to resolve a lead to. NOT in _BOARD_DOMAINS: those are
# generic aggregators that (almost) always name the employer and should
# always resolve to that employer's own ATS link; these platforms are a
# deliberate, narrow fallback for the case where that's genuinely impossible.
# Excluded from _is_specific_posting below too — a Ladders slug can contain a
# 4+ digit number that would otherwise accidentally match _REQ_ID and skip
# both resolution and employer inference.
_CONFIDENTIAL_SEARCH_DOMAINS = ("theladders.com", "ladders.com")

_GENERIC_INDEX_SLUGS = {"jobs", "job-search", "browse-jobs", "search", "careers", ""}


def _is_board_url(url: str) -> bool:
    """True if the URL points at a job-board aggregator rather than a company site."""
    host = urlparse(url).netloc.lower()
    return any(b in host for b in _BOARD_DOMAINS)


def _is_specific_posting(url: str) -> bool:
    """True only if the URL is ONE real posting on the company/ATS site, carrying
    a unique requisition id.  Rejects aggregators, careers/jobs index pages,
    search/results links, and confidential-listing platforms (those are
    handled separately via _is_confidential_platform_posting, since a Ladders
    URL can accidentally contain a digit sequence that looks like a req id)."""
    if not url:
        return False
    p = urlparse(url)
    host = p.netloc.lower()
    if any(b in host for b in _BOARD_DOMAINS):
        return False
    if any(d in host for d in _CONFIDENTIAL_SEARCH_DOMAINS):
        return False
    if _SEARCH_URL.search(url):
        return False
    return bool(_REQ_ID.search(p.path) or _REQ_ID.search(p.query))


def _is_confidential_platform_posting(url: str) -> bool:
    """True if url is a single job page on a known confidential-listing
    platform (e.g. Ladders) rather than a search/listing page.

    Used only as a fallback terminal apply_url — after phase 2 has already
    tried and failed to resolve a lead to a company ATS link — for roles
    whose employer isn't named, so a real, currently-open, senior lead isn't
    silently dropped just because the platform doesn't expose a req id the
    way an ATS does.
    """
    if not url:
        return False
    p = urlparse(url)
    if not any(d in p.netloc.lower() for d in _CONFIDENTIAL_SEARCH_DOMAINS):
        return False
    if _SEARCH_URL.search(url):
        return False
    segments = [s for s in p.path.split("/") if s]
    if not segments:
        return False
    last = segments[-1].lower()
    if last in _GENERIC_INDEX_SLUGS:
        return False
    return len(last) >= 6  # a real job slug/id, not a bare category page


# ── Angle definitions ─────────────────────────────────────────────────────────

TITLE_FIRST_ANGLE = "title-first across all industries (no sector limit)"

DEFAULT_ANGLES = [
    # Fallback only. Real angles belong in `search.angles` in your profile —
    # see _build_angles(). These defaults are deliberately sector-free so a
    # fresh clone searches by TITLE and by whatever your profile says it
    # wants, rather than by someone else's industry.
    "companies matching the industries and product areas named in the profile",
    "high-growth companies in those areas that are hiring product leadership",
    TITLE_FIRST_ANGLE,
]

# ── Phase 1 prompts ───────────────────────────────────────────────────────────
# The critical change vs. earlier versions: the model is told to INCLUDE a role
# even if it can only find a job-board link — phase 2 will resolve it.  Forcing
# the model to find the ATS URL during the broad harvest was the root cause of
# zero-yield runs (effort=low + 2 iterations is not enough to navigate from
# "company X is hiring" to "specific Greenhouse URL").

_HARVEST_PROMPT = """\
Find CURRENTLY OPEN Director-and-above product / GM leadership roles at companies
in this sector:
  >>> {angle} <<<

Cast a WIDE net — it is far better to include a borderline role than to miss a
real one. Later stages verify liveness, location, and fit, so over-include here.
Run SEVERAL searches before answering.

CRUCIAL: search ATS boards DIRECTLY first — these queries surface the most useful
results and should be your first moves:
  site:job-boards.greenhouse.io ("Head of" OR VP OR Director OR "Senior Director" OR GM OR Chief) product {angle}
  site:boards.greenhouse.io ("Head of" OR VP OR Director OR "Senior Director") product {angle}
  site:jobs.lever.co ("Head of" OR VP OR Director OR "Senior Director" OR GM) product {angle}
  site:jobs.ashbyhq.com ("Head of" OR VP OR Director OR "Senior Director") product {angle}
  site:*.myworkdayjobs.com (VP OR Director OR "Senior Director" OR "Head of") product {angle}
Also search LinkedIn/Indeed/BuiltIn/Ladders (theladders.com)/company career
pages to find who is hiring. Ladders in particular carries senior/executive
roles, including confidential searches ("for our client…") that don't name
the employer — include those too, they are real open roles.

Titles in range: SVP / VP / Director / Senior Director / Head of Product / GM /
President / Chief Product Officer / CPO. Do not limit to one title — plain
"Director" titles (not just "Senior Director") are IN SCOPE; don't skip them.

THE EMPLOYER'S INDUSTRY DOES NOT HAVE TO MATCH. A role owning one of the
target product areas inside a company from a different industry — vertical
software for a trade, healthcare, construction, retail, logistics — is exactly
in scope, and it is the easiest kind of role to miss when you search by
industry. Search for the PRODUCT AREA as well as the sector: combine the
target areas with product-leadership titles and run those queries against
software companies generally, not only companies classified in the target
industry.

EMPLOYMENT TYPE IS NOT A FILTER. Fractional, interim, contract, part-time and
advisory engagements are all IN SCOPE and worth searching for explicitly —
e.g. "Fractional CPO", "Fractional Head of Product", "Interim VP Product",
"contract product leader". Include them on equal footing with permanent
full-time roles; do not skip a role because it is not full-time or not
permanent.

Hard constraints: seniority Director+ (this INCLUDES plain Director, not just
Senior Director and above); the product areas are {domains} (construed
broadly); respect excluded companies. {location_rule} Note that seniority is about the SCOPE of the mandate,
not its hours or duration — a fractional CPO is Director+.

For apply_url: use the direct ATS posting URL with a requisition id whenever
you find one (e.g. job-boards.greenhouse.io/company/jobs/4567890, a Lever UUID,
a Workday R-id). If you can ONLY find a job-board listing (LinkedIn, Indeed,
Ladders) or a careers page, use that — a follow-up step will try to resolve
it to the employer's own ATS link. If the listing is confidential and doesn't
name the employer, that follow-up will not be able to resolve it — that's
expected, keep the listing's own specific job-page URL in that case rather
than omitting the role. Do NOT use a search or results URL
(e.g. ".../jobs/search?query=...").
{learnings}
Use any feedback above ONLY to skip exact repeats and clearly-rejected roles — \
do NOT let it narrow your sector search. Keep casting wide.

Return up to {k} roles for THIS sector as a JSON array and NOTHING else (no prose).
Keys per object: company, title, apply_url, location, source_url, description, \
posted_date, notes. Return [] only if nothing in this sector genuinely fits.
"""

_TITLE_FIRST_PROMPT = """\
Find CURRENTLY OPEN Director-and-above product / GM leadership roles, searching
by TITLE FIRST rather than by sector. This catches companies that do not sit
neatly in one industry — adjacent analytics, infrastructure or compliance
software that still owns a target product area.

Cast a WIDE net. Run SEVERAL searches before answering.

Search ATS boards DIRECTLY by title first — these queries are your first moves:
  site:job-boards.greenhouse.io ("Head of Product" OR "VP, Product" OR "Director, Product" OR "Senior Director, Product" OR GM OR "Chief Product Officer") ({domains})
  site:boards.greenhouse.io ("Head of Product" OR "VP Product" OR Director OR "Senior Director") ({domains})
  site:jobs.lever.co ("Head of Product" OR "VP, Product" OR Director OR "Senior Director") ({domains})
  site:jobs.ashbyhq.com ("Head of Product" OR "VP, Product" OR Director OR "Senior Director") ({domains})
  site:*.myworkdayjobs.com ("VP" OR Director OR "Senior Director" OR "Head of Product") ({domains})
Also search LinkedIn/Indeed/BuiltIn/Ladders (theladders.com) for these titles
at companies adjacent to {domains}: the analytics, infrastructure, data and
compliance vendors that serve those areas. Ladders in particular carries
senior/executive roles, including confidential searches ("for our client…") that
don't name the employer — include those too, they are real open roles.

Titles in range: SVP / VP / Director / Senior Director / Head of Product / GM /
President / Chief Product Officer / CPO. Do not limit to one — plain "Director"
titles (not just "Senior Director") are IN SCOPE; don't skip them.

THE EMPLOYER'S INDUSTRY DOES NOT HAVE TO MATCH. A role owning one of the
target product areas inside a company from a different industry — vertical
software for a trade, healthcare, construction, retail, logistics — is exactly
in scope, and it is the easiest kind of role to miss when you search by
industry. Search for the PRODUCT AREA as well as the sector: combine the
target areas with product-leadership titles and run those queries against
software companies generally, not only companies classified in the target
industry.

EMPLOYMENT TYPE IS NOT A FILTER. Fractional, interim, contract, part-time and
advisory engagements are IN SCOPE. Run these searches too:
  ("fractional CPO" OR "fractional Chief Product Officer" OR "fractional head of product" OR "interim VP product" OR "interim head of product") ({domains})
  site:jobs.lever.co OR site:jobs.ashbyhq.com (fractional OR interim) product ({domains})
Seniority is about the SCOPE of the mandate, not its hours or duration.

Hard constraints: seniority Director+ (this INCLUDES plain Director, not just
Senior Director and above); the product areas are {domains} (construed
broadly); respect excluded companies. {location_rule}

For apply_url: use the direct ATS posting URL with a requisition id whenever
you find one (e.g. job-boards.greenhouse.io/company/jobs/4567890, a Lever UUID,
a Workday R-id). If you can ONLY find a job-board listing or a careers page,
use that — a follow-up step will try to resolve it. If the listing is
confidential and doesn't name the employer, that follow-up will not be able
to resolve it — that's expected, keep the listing's own specific job-page URL
in that case rather than omitting the role. Do NOT use a search or results URL.
{learnings}
Use any feedback above ONLY to skip exact repeats and clearly-rejected roles — \
do NOT let it narrow your search. Keep casting wide.

Return up to {k} roles as a JSON array and NOTHING else (no prose).
Keys per object: company, title, apply_url, location, source_url, description, \
posted_date, notes. Return [] only if nothing genuinely fits.
"""

# ── Phase 2 prompt ────────────────────────────────────────────────────────────

_RESOLVE_PROMPT = """\
Find the direct ATS application URL for this specific open role.

  Company: {company}
  Title: {title}
{hint}
Search the company's ATS DIRECTLY with targeted queries — one or two is enough:
  site:job-boards.greenhouse.io {company} {title_short}
  site:jobs.lever.co {company} {title_short}
  site:jobs.ashbyhq.com {company} {title_short}
  site:*.myworkdayjobs.com {company} {title_short}

The URL must be for THIS SINGLE posting and carry a unique requisition id
(a Greenhouse numeric id, a Lever/Ashby UUID, or a Workday R-id). It must NOT be
a careers index, a board listing, or a search/results page.

Return JSON only, nothing else:
  {{"apply_url": "https://..."}}   — if you found the specific posting URL
  {{"apply_url": null}}             — if you could not locate it
"""

# For a lead phase 2 couldn't resolve because the employer isn't named
# (a confidential/blind listing — "for our client…"). Rather than surface it
# with zero context, try to infer the likely employer from the JD's own
# distinctive details and verify a matching posting on THAT company's ATS.
_INFER_EMPLOYER_PROMPT = """\
This is a CONFIDENTIAL job listing — the employer's name was not disclosed.

  Title: {title}
  Stated location: {location}
  Platform where found: {source_url}
  Posting description (as captured):
  {description}

Based on distinctive details in the description — product area, specific
initiatives, industry vertical, scope of responsibility, compensation band —
infer the SINGLE most likely actual employer. Then try to VERIFY: search that
company's own careers page or ATS board for a CURRENTLY OPEN posting matching
this same role (same or very similar title, same seniority, same function).

If you find a specific matching posting on the company's own ATS
(Greenhouse/Lever/Ashby/Workday) with a requisition id, return its URL — that
lets us verify it directly, which is the best outcome.

If you cannot find a matching open posting on that company's own site, still
return your best single guess at the employer with your reasoning and a
confidence level. Do not fabricate certainty you don't have — say "low"
confidence if the clues are thin, and leave likely_company empty if you
genuinely have no reasonable guess.

Return ONLY JSON:
  {{"resolved_apply_url": "https://..." or null,
    "likely_company": "<company name>" or "",
    "confidence": "high" | "medium" | "low",
    "reasoning": "<one or two sentences citing the specific clues used>"}}
"""


def _infer_confidential_employer(llm: LLM, role: Role) -> Role:
    """For a confidential listing phase 2 couldn't resolve by name, try to
    infer the likely employer from the JD's own distinctive details and
    verify a matching posting on that employer's ATS.

    Returns a copy of the role with apply_url replaced by a verified ATS link
    on success, or with a best-guess employer + confidence + reasoning
    appended to notes when verification isn't possible — so a real hypothesis
    reaches the final surfaced role instead of a bare, unlabeled listing link.
    Returns the role unchanged if the model gives nothing usable either way.
    """
    prompt = _INFER_EMPLOYER_PROMPT.format(
        title=role.title,
        location=role.location or "not stated",
        source_url=role.source_url or role.apply_url,
        description=role.description or "(no description captured)",
    )
    raw = _complete_with_retry(llm, prompt, max_tokens=600, max_iterations=2,
                               label=f"infer {role.company!r}")
    if raw is None:
        return role
    try:
        data = LLM.extract_json(raw)
        if not isinstance(data, dict):
            return role
        url = (data.get("resolved_apply_url") or "").strip()
        if url and _is_specific_posting(url):
            resolved = copy.copy(role)
            resolved.apply_url = url
            note = "Confidential listing — resolved to the inferred employer's own posting."
            resolved.notes = f"{role.notes} {note}".strip() if role.notes else note
            return resolved
        guess = (data.get("likely_company") or "").strip()
        if guess:
            confidence = (data.get("confidence") or "low").strip()
            reasoning = (data.get("reasoning") or "").strip()
            note = f"Confidential listing — likely employer: {guess} (confidence: {confidence}). {reasoning}".strip()
            updated = copy.copy(role)
            updated.notes = f"{role.notes} {note}".strip() if role.notes else note
            return updated
    except Exception:
        pass
    return role


def _phase2b_infer_confidential(
    llm: LLM, leads: list[Role], deadline: float = 180.0
) -> list[Role]:
    """Run employer inference on leads that phase 2 left as a confidential-
    platform posting (no company ATS link could be found because the JD
    doesn't name the employer). Cheap in aggregate — this subset is normally
    small — and only touches leads that would otherwise surface with zero
    company context.
    """
    targets = [
        r for r in leads
        if _is_confidential_platform_posting(r.apply_url) and not _is_specific_posting(r.apply_url)
    ]
    if not targets:
        return leads

    print(f"  phase 2b: inferring likely employer for {len(targets)} "
          f"confidential listing(s)…")

    q: queue.Queue[tuple[int, Role]] = queue.Queue()

    def worker(role: Role) -> None:
        q.put((id(role), _infer_confidential_employer(llm, role)))

    for role in targets:
        threading.Thread(target=worker, args=(role,), daemon=True).start()

    updates: dict[int, Role] = {}
    end = time.monotonic() + deadline
    for _ in range(len(targets)):
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        try:
            rid, updated = q.get(timeout=remaining)
            updates[rid] = updated
        except queue.Empty:
            break

    resolved_count = sum(1 for r in updates.values() if _is_specific_posting(r.apply_url))
    print(f"  phase 2b: {resolved_count}/{len(targets)} resolved to the inferred "
          f"employer's own ATS link; {len(updates) - resolved_count} kept with a "
          f"best-guess employer note")
    return [updates.get(id(r), r) for r in leads]


def _coerce_to_list(data: object) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                return value
    return []


def _build_angles(profile: dict) -> list[str]:
    angles = profile.get("search", {}).get("angles")
    if isinstance(angles, list) and angles:
        return [str(a) for a in angles]
    return DEFAULT_ANGLES


def _rotate_angles(angles: list[str], cfg: dict, rotation_index: int | None = None) -> list[str]:
    """Pick a subset of angles for this run instead of searching all of them
    every time.  `rotation_index` should come from Store.next_rotation_index so
    coverage advances exactly once per actual run regardless of cadence.  Falls
    back to calendar day when no index is supplied (tests, ad-hoc callers).
    Set search.angles_per_run to 0 or >= len(angles) to disable rotation.
    """
    per_run = int(cfg.get("angles_per_run", 3))
    if per_run <= 0 or per_run >= len(angles):
        return angles
    n_groups = -(-len(angles) // per_run)  # ceil
    if rotation_index is None:
        rotation_index = datetime.date.today().toordinal()
    group = rotation_index % n_groups
    start = group * per_run
    selected = angles[start:start + per_run]
    print(f"  phase 1: rotating angles — run's slice {group + 1}/{n_groups} "
          f"({len(selected)}/{len(angles)} angles; full set covered every "
          f"{n_groups} run(s))")
    return selected


def _harvest_from_raw(raw: str) -> list[Role]:
    """Parse phase-1 output.  Board URLs are kept — resolution happens in phase 2."""
    try:
        data = LLM.extract_json(raw)
    except ValueError:
        return []
    roles: list[Role] = []
    for item in _coerce_to_list(data):
        if not isinstance(item, dict):
            continue
        company = (item.get("company") or "").strip()
        title = (item.get("title") or "").strip()
        apply_url = (item.get("apply_url") or "").strip()
        if not (company and title and apply_url):
            continue
        roles.append(Role.from_dict(item))
    return roles


_RETRY_BACKOFF_SECONDS = 20.0


def _complete_with_retry(
    llm: LLM, prompt: str, *, max_tokens: int, max_iterations: int,
    effort: str = "low", label: str = "",
) -> str | None:
    """Shared retry/backoff wrapper for every web-search agentic call in
    discovery (phase 1 harvest, phase 2 resolve, phase 2b infer).

    Retries once on any non-timeout failure, with a backoff before the retry.
    Timeouts are NOT retried — a timed-out call already burned its full time
    budget, so retrying doubles the waste for nothing. Everything else
    (BadRequestError in particular) has repeatedly turned out to be the
    web_search tool's own quota/rate limit — the model's own response text
    has said so directly ("I've exhausted my web-search quota for this
    session", "Server tool use limit exceeded"). Retrying instantly just
    re-hits the same saturated quota, which is why both attempts failed
    together on every affected call in past runs.

    This exists as ONE shared function specifically because the same
    unprotected-retry bug was independently found in three separate call
    sites (phase 1, 2, and 2b) that each rolled their own error handling —
    fixing it once here means a future fix can't be missed in a sibling
    function the way it was before. Returns None if both attempts fail.
    """
    for attempt in (1, 2):
        try:
            return llm.complete(prompt, use_web=True, max_tokens=max_tokens,
                                effort=effort, max_iterations=max_iterations)
        except Exception as e:
            err = type(e).__name__
            if label:
                print(f"    ({label} attempt {attempt} failed: {err})")
            if isinstance(e, _anthropic.APITimeoutError):
                break
            if attempt == 1:
                time.sleep(_RETRY_BACKOFF_SECONDS)
    return None


def _search_angle(llm: LLM, angle: str, k: int, learnings_block: str) -> list[Role]:
    # Targeting comes from the profile, never from this module: `domains` and
    # `location_rule` are what make the search this user's search.
    profile = getattr(llm, "settings", None) and llm.settings.profile or {}
    aim = {
        "domains": targeting.domains_phrase(profile),
        "location_rule": targeting.location_rule(profile),
    }
    if angle == TITLE_FIRST_ANGLE:
        prompt = _TITLE_FIRST_PROMPT.format(k=k, learnings=learnings_block, **aim)
    else:
        prompt = _HARVEST_PROMPT.format(angle=angle, k=k,
                                        learnings=learnings_block, **aim)
    raw = _complete_with_retry(llm, prompt, max_tokens=8000, max_iterations=3,
                               label=f"angle {angle[:38]!r}")
    if raw is None:
        return []
    roles = _harvest_from_raw(raw)
    if not roles:
        # A "0 leads" print alone can't tell you WHY: the model may have
        # genuinely found nothing, or its JSON may have been truncated/
        # malformed and silently discarded by _harvest_from_raw's
        # try/except. Distinguish them so a future zero-yield run is
        # diagnosable from the log instead of guessed at.
        try:
            LLM.extract_json(raw)
            reason = "model returned valid JSON with no matching roles"
        except ValueError:
            reason = "response was NOT valid/parseable JSON"
        snippet = raw.strip().replace("\n", " ")[:200]
        print(f"    (angle {angle[:38]!r}: 0 roles — {reason}; "
              f"{len(raw)} chars, starts: {snippet!r})")
    return roles


def _phase1_harvest(
    llm: LLM, learnings_block: str, cfg: dict, deadline: float,
    rotation_index: int | None = None,
) -> list[Role]:
    """Fan out across angles in parallel, dedup by fingerprint."""
    angles = _rotate_angles(_build_angles(llm.settings.profile), cfg, rotation_index)
    per_angle = int(cfg.get("per_angle", 6))
    workers = max(1, int(cfg.get("concurrency", 5)))

    print(f"  phase 1: crawling {len(angles)} angles, {workers} at a time "
          f"(cap {deadline/60:.0f} min)…")

    q: queue.Queue[tuple[str, list[Role]]] = queue.Queue()
    gate = threading.Semaphore(workers)

    def worker(angle: str) -> None:
        with gate:
            try:
                batch = _search_angle(llm, angle, per_angle, learnings_block)
            except Exception:
                batch = []
            q.put((angle, batch))

    for angle in angles:
        threading.Thread(target=worker, args=(angle,), daemon=True).start()

    seen: set[str] = set()
    leads: list[Role] = []
    done = 0
    end = time.monotonic() + deadline

    for _ in range(len(angles)):
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        try:
            angle, batch = q.get(timeout=remaining)
        except queue.Empty:
            break
        done += 1
        added = 0
        for r in batch:
            if r.fingerprint in seen:
                continue
            seen.add(r.fingerprint)
            leads.append(r)
            added += 1
        print(f"    {angle[:55]!r}: +{added} (total {len(leads)})")

    # Drain any sectors that finished right at or just after the deadline.
    while True:
        try:
            angle, batch = q.get_nowait()
        except queue.Empty:
            break
        done += 1
        added = 0
        for r in batch:
            if r.fingerprint in seen:
                continue
            seen.add(r.fingerprint)
            leads.append(r)
            added += 1
        print(f"    {angle[:55]!r} (straggler): +{added} (total {len(leads)})")

    if done < len(angles):
        print(f"  phase 1: stopped at {done}/{len(angles)} angles "
              f"(slower angles abandoned)")

    specific = sum(1 for r in leads if _is_specific_posting(r.apply_url))
    print(f"  phase 1: {len(leads)} unique lead(s) — "
          f"{specific} already have a specific posting URL, "
          f"{len(leads) - specific} need phase-2 resolution")
    return leads


def _resolve_one_lead(llm: LLM, role: Role) -> Role | None:
    """Try to resolve a board/careers URL to a direct ATS posting URL.

    Returns a copy of the Role with an updated apply_url on success, None if
    the specific posting URL can't be located.
    """
    hint = f"  Source: {role.source_url}\n" if role.source_url else ""
    title_short = role.title.split("(")[0].strip()[:40]
    prompt = _RESOLVE_PROMPT.format(
        company=role.company,
        title=role.title,
        title_short=title_short,
        hint=hint,
    )
    raw = _complete_with_retry(llm, prompt, max_tokens=500, max_iterations=2,
                               label=f"resolve {role.company!r}")
    if raw is None:
        return None
    try:
        data = LLM.extract_json(raw)
        if not isinstance(data, dict):
            return None
        url = (data.get("apply_url") or "").strip()
        if url and _is_specific_posting(url):
            resolved = copy.copy(role)
            resolved.apply_url = url
            return resolved
    except Exception:
        pass
    return None


def _phase2_resolve(llm: LLM, leads: list[Role], deadline: float) -> list[Role]:
    """Resolve board-URL leads to direct ATS posting URLs in parallel.

    Leads that already have a specific posting URL pass through unchanged.
    Leads with board/careers URLs get a targeted follow-up search. A lead
    whose resolution FAILS is kept with its ORIGINAL URL, not dropped —
    dropping it here was a real bug: it meant a confidential/blind listing
    (no company named, so nothing to resolve to) silently vanished before
    ever reaching the final gate, which is the only place equipped to decide
    whether that original URL is still acceptable (see
    _is_confidential_platform_posting). A lead that never returns before the
    deadline (still mid-resolution) is genuinely unknown and IS dropped.
    """
    already = [r for r in leads if _is_specific_posting(r.apply_url)]
    to_resolve = [r for r in leads if not _is_specific_posting(r.apply_url)]

    if not to_resolve:
        return already

    print(f"  phase 2: resolving {len(to_resolve)} board/careers URL(s) to ATS links…")

    q: queue.Queue[Role] = queue.Queue()

    def worker(role: Role) -> None:
        resolved_role = _resolve_one_lead(llm, role)
        q.put(resolved_role if resolved_role is not None else role)

    for role in to_resolve:
        threading.Thread(target=worker, args=(role,), daemon=True).start()

    outcomes: list[Role] = []
    resolved_count = 0
    end = time.monotonic() + deadline
    for _ in range(len(to_resolve)):
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = q.get(timeout=remaining)
            outcomes.append(result)
            if _is_specific_posting(result.apply_url):
                resolved_count += 1
        except queue.Empty:
            break

    print(f"  phase 2: {resolved_count}/{len(to_resolve)} lead(s) resolved to a "
          f"direct ATS posting URL ({len(outcomes) - resolved_count} kept with "
          f"their original URL, pending the final gate)")
    return already + outcomes


def discover_roles(
    llm: LLM, count: int, learnings: str = "", rotation_index: int | None = None,
) -> list[Role]:
    """Board crawl + broad web harvest → resolve → infer → keep real postings.

    Phase 0 reads every registered company ATS board directly (boards.py). It
    is free, cannot be rate-limited, and returns authoritative titles/
    locations/URLs, so it guarantees a floor of coverage independent of what
    web search manages that day.

    Phase 1 accepts any URL so the model is never forced to omit a role it
    found but couldn't fully resolve in one pass.  Phase 2 runs targeted
    per-role searches to convert board/careers URLs to direct ATS posting URLs.
    Phase 2b takes any lead phase 2 couldn't resolve because the employer
    isn't named (a confidential/blind listing) and tries to infer the likely
    employer from the JD's own details, verifying against that employer's ATS
    when possible.  The final gate keeps a role if EITHER its apply_url
    carries a unique ATS req id, OR it's a single job page on a confidential-
    listing platform (Ladders) that still couldn't be resolved further.
    """
    cfg = llm.settings.profile.get("search", {})
    deadline_p1 = float(cfg.get("max_minutes", 20)) * 60.0
    deadline_p2 = float(cfg.get("max_minutes_resolve", 8)) * 60.0
    deadline_p2b = float(cfg.get("max_minutes_infer", 3)) * 60.0
    learnings_block = f"\n{learnings}\n" if learnings else ""

    # Phase 0 — deterministic, free, unaffected by search rate limits.
    try:
        board_roles = boards.crawl()
    except Exception as e:
        print(f"  boards: crawl failed ({type(e).__name__}) — continuing with web search")
        board_roles = []

    leads = _phase1_harvest(llm, learnings_block, cfg, deadline_p1, rotation_index)

    if not leads and not board_roles:
        print("  harvest returned 0 roles — nothing found in these sectors this run")
        return []

    if leads:
        leads = _phase2_resolve(llm, leads, deadline_p2)
        leads = _phase2b_infer_confidential(llm, leads, deadline_p2b)

    before = len(leads)
    roles = [
        r for r in leads
        if _is_specific_posting(r.apply_url)
        or _is_confidential_platform_posting(r.apply_url)
    ]
    confidential = sum(1 for r in roles if _is_confidential_platform_posting(r.apply_url)
                        and not _is_specific_posting(r.apply_url))
    dropped = before - len(roles)
    if dropped:
        print(f"  {dropped} lead(s) dropped — no ATS link and not a specific "
              f"confidential-platform posting either")
    if confidential:
        print(f"  {confidential} role(s) kept via a confidential-listing platform "
              f"(employer not named — e.g. Ladders) rather than a company ATS link")

    # Merge: board-crawl roles first (authoritative), then any web-search role
    # not already covered. Dedup on fingerprint (company+title), so the same
    # role found both ways is kept once.
    merged: list[Role] = []
    seen: set[str] = set()
    for r in board_roles + roles:
        if r.fingerprint in seen:
            continue
        seen.add(r.fingerprint)
        merged.append(r)

    from_web = len(merged) - len(board_roles)
    print(f"  discovery: {len(merged)} role(s) with a real posting link "
          f"({len(board_roles)} from direct board reads, {from_web} new from web search)")
    return merged
