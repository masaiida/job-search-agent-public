"""Liveness checks for job postings — confirm a role is *actually* still open.

The hard lesson behind this module: a closed posting rarely returns a clean
404 on its public HTML URL. The big ATSes instead **redirect a dead job to the
company's listing page**, which returns HTTP 200. A naive "GET the page, look
for 404 or a 'closed' phrase" check is fooled every time and reports dead jobs
as open. That is exactly what happened on an earlier run (4 Greenhouse roles,
all closed, all passed).

So we verify against each ATS's authoritative public JSON API, keyed by the job
id embedded in the apply URL:

  - Greenhouse: boards-api.greenhouse.io/v1/boards/{board}/jobs/{id}  → 404 = dead
  - Lever:      api.lever.co/v0/postings/{company}/{id}               → 404 = dead
  - Ashby:      api.ashbyhq.com/posting-api/job-board/{company}       → id absent = dead

For anything else (company /careers, Workday, unknown hosts) we fall back to a
plain GET that ALSO treats "redirected away from the specific posting" as dead —
the signal the old code missed.

Verdicts are True (open) / False (dead) / None (couldn't tell). filter_open is
asymmetric: True is kept, False is dropped, and None triggers a model
web_fetch that reads the page directly (reaching sites the CI runner IP
can't). Only a positive dead signal drops a role. One that still cannot be
checked either way is KEPT, because it is a real deep link to a specific
posting, and surfacing one that might be filled beats surfacing nothing.

Cost note: the model JD-read (web_search + web_fetch on a real agentic turn)
is the expensive step in this module. The ATS JSON APIs already authoritative
for open/closed ALSO carry the posting's own location field (Greenhouse
`location.name`, Lever `categories.location`, Ashby `location`) — the same
source of truth a page read would land on, for free. So a role confirmed open
via an ATS API is grounded straight from that API response and never gets a
model read; the read only runs for roles an ATS API couldn't resolve (generic
hosts, Workday, bot-blocked pages, etc.) or where the API gave no location.
"""

from __future__ import annotations

import queue
import re
import threading
import time
from urllib.parse import urlparse as _urlparse

try:
    import httpx
except Exception:  # pragma: no cover - httpx ships with anthropic
    httpx = None  # type: ignore

from .models import Role

_DEAD_STATUS = {404, 410}
_CLOSED_PHRASES = (
    "no longer accepting",
    "no longer available",
    "no longer open",
    "this position is closed",
    "position has been filled",
    "this role is closed",
    "job not found",
    "posting is closed",
    "applications are closed",
    "this job is no longer",
    "position is no longer",
    "this posting has expired",
    "this job has expired",
    "not currently accepting",
    "job posting not found",
    "the job you are looking for",
)
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Test hook: when set to an httpx transport, all clients route through it. None
# in production (real network). Lets the unit tests exercise every branch
# offline, with no paid run and no real HTTP.
_TRANSPORT = None  # type: ignore

_WARNED_NO_HTTPX = False

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


def _client(timeout: float, follow: bool):
    kwargs = dict(follow_redirects=follow, timeout=timeout, headers={"User-Agent": _UA})
    if _TRANSPORT is not None:
        kwargs["transport"] = _TRANSPORT
    return httpx.Client(**kwargs)


# ── Authoritative ATS API checks ──────────────────────────────────────────────
# Each returns (verdict, location): verdict is True (open) / False (dead) /
# None (not this ATS, or inconclusive); location is the posting's own location
# field when the API provided one (only meaningful when verdict is True).

_GH_BOARD_URL = re.compile(r"greenhouse\.io/(?:[^/?#]+/)*?([^/?#]+)/jobs/(\d+)", re.I)
# Company-hosted boards EMBED Greenhouse and carry the job id in the query
# instead: e.g. umbrella.example/careers/...?gh_jid=1000000001. These are very
# common and were previously invisible to the Greenhouse check — they fell
# through to the generic HTTP path, which can never confirm "open", spends a
# paid model read, and frequently gets 403'd on company sites from CI.
_GH_EMBED = re.compile(r"[?&]gh_jid=(\d+)", re.I)
_GH_SOURCE = re.compile(r"[?&]source=([A-Za-z0-9_-]+)", re.I)


def _gh_board_candidates(url: str) -> tuple[list[str], str, bool]:
    """(board tokens to try, job id, board_is_certain) for a Greenhouse URL.

    board_is_certain is False when the token had to be inferred from the host
    of a company-hosted embed — a 404 there may just mean we guessed the token
    wrong, so it must NOT be reported as "role closed".
    """
    m = _GH_BOARD_URL.search(url)
    if m:
        return [m.group(1)], m.group(2), True
    m = _GH_EMBED.search(url)
    if not m:
        return [], "", False
    jid = m.group(1)
    cands: list[str] = []
    src = _GH_SOURCE.search(url)
    if src:
        cands.append(src.group(1).lower())
    host = _urlparse(url).netloc.lower()
    host = re.sub(r"^(www|jobs|careers|boards|job-boards)\.", "", host)
    token = re.sub(r"\.[a-z.]+$", "", host).replace(".", "").replace("-", "")
    if token:
        cands.append(token)
    seen, ordered = set(), []
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            ordered.append(c)
    return ordered, jid, False


def _greenhouse_status(url: str, timeout: float):
    boards, jid, certain = _gh_board_candidates(url)
    if not boards or not jid:
        return None, None
    for board in boards:
        api = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{jid}"
        try:
            with _client(timeout, follow=False) as c:
                r = c.get(api)
        except Exception:
            return None, None
        if r.status_code == 200:
            loc = None
            try:
                loc = (r.json().get("location") or {}).get("name")
            except Exception:
                pass
            return True, (str(loc).strip() if loc else None)
        if r.status_code in _DEAD_STATUS and certain:
            return False, None
        # Inferred board token + 404 -> we may simply have guessed the token
        # wrong, which is NOT evidence the role closed. Try the next candidate.
    return None, None


def _lever_status(url: str, timeout: float):
    m = re.search(rf"lever\.co/([^/?#]+)/({_UUID})", url, re.I)
    if not m:
        return None, None
    company, jid = m.group(1), m.group(2)
    api = f"https://api.lever.co/v0/postings/{company}/{jid}"
    try:
        with _client(timeout, follow=False) as c:
            r = c.get(api)
    except Exception:
        return None, None
    if r.status_code in _DEAD_STATUS:
        return False, None
    if r.status_code == 200:
        loc = None
        try:
            loc = (r.json().get("categories") or {}).get("location")
        except Exception:
            pass
        return True, (str(loc).strip() if loc else None)
    return None, None


def _ashby_status(url: str, timeout: float):
    m = re.search(rf"ashbyhq\.com/([^/?#]+)/({_UUID})", url, re.I)
    if not m:
        return None, None
    company, jid = m.group(1), m.group(2)
    api = f"https://api.ashbyhq.com/posting-api/job-board/{company}"
    try:
        with _client(timeout, follow=True) as c:
            r = c.get(api)
    except Exception:
        return None, None
    if r.status_code in _DEAD_STATUS:
        return False, None
    if r.status_code != 200:
        return None, None
    try:
        jobs = r.json().get("jobs") or []
    except Exception:
        return None, None
    match = next((j for j in jobs if str(j.get("id")).lower() == jid.lower()), None)
    if match is None:
        return False, None
    loc = match.get("location")
    return True, (str(loc).strip() if loc else None)


_ATS_CHECKS = (_greenhouse_status, _lever_status, _ashby_status)


# ── Recovery: a 404 on a job id is NOT proof the role closed ─────────────────
# An ATS API 404 for /boards/{board}/jobs/{id} means "this id isn't on this
# board" — which happens both when a job genuinely closed AND when the URL is
# simply wrong. Discovery only validates URL *shape* (`_is_specific_posting`
# checks for a req-id-looking number, never that the URL resolves), so a
# fabricated or mis-transcribed job id looks identical to a closed posting.
# Before dropping a role as "closed", look for the same title on the company's
# real board listing: if it's there, the role is open and we simply had the
# wrong id, so recover the correct URL instead of discarding a live lead.

def _norm_title(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _greenhouse_listing(url: str, timeout: float):
    boards, _jid, _certain = _gh_board_candidates(url)
    for board in boards:
        try:
            with _client(timeout, follow=True) as c:
                r = c.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs")
            if r.status_code != 200:
                continue
            jobs = r.json().get("jobs") or []
        except Exception:
            return None
        return [
            {
                "title": j.get("title") or "",
                "location": ((j.get("location") or {}).get("name") or ""),
                "url": j.get("absolute_url")
                or f"https://job-boards.greenhouse.io/{board}/jobs/{j.get('id')}",
            }
            for j in jobs
        ]
    return None


def _lever_listing(url: str, timeout: float):
    m = re.search(rf"lever\.co/([^/?#]+)/({_UUID})", url, re.I)
    if not m:
        return None
    company = m.group(1)
    try:
        with _client(timeout, follow=True) as c:
            r = c.get(f"https://api.lever.co/v0/postings/{company}?mode=json")
        if r.status_code != 200:
            return None
        jobs = r.json()
    except Exception:
        return None
    if not isinstance(jobs, list):
        return None
    return [
        {
            "title": j.get("text") or "",
            "location": ((j.get("categories") or {}).get("location") or ""),
            "url": j.get("hostedUrl")
            or f"https://jobs.lever.co/{company}/{j.get('id')}",
        }
        for j in jobs
    ]


def _ashby_listing(url: str, timeout: float):
    m = re.search(rf"ashbyhq\.com/([^/?#]+)/({_UUID})", url, re.I)
    if not m:
        return None
    company = m.group(1)
    try:
        with _client(timeout, follow=True) as c:
            r = c.get(f"https://api.ashbyhq.com/posting-api/job-board/{company}")
        if r.status_code != 200:
            return None
        jobs = r.json().get("jobs") or []
    except Exception:
        return None
    return [
        {
            "title": j.get("title") or "",
            "location": j.get("location") or "",
            "url": j.get("jobUrl")
            or f"https://jobs.ashbyhq.com/{company}/{j.get('id')}",
        }
        for j in jobs
    ]


_ATS_LISTINGS = (_greenhouse_listing, _lever_listing, _ashby_listing)


RECOVERED = "recovered"      # same title is live on the board: only the id was wrong
ABSENT = "absent"            # board read fine and the title is not on it
UNREADABLE = "unreadable"    # board could not be read at all: proves nothing


def check_board_for_title(url: str, title: str, timeout: float = 12.0):
    """Look for `title` on the board that `url` points at.

    Returns (state, (corrected_url, location) | None). Three states, and they
    must stay three:

      RECOVERED   the role is on the live board under another id. It is open.
      ABSENT      the board was read and the role is not on it. Together with
                  the ATS 404 on its id, that is two independent signals, and
                  the only state that may record a posting as dead for good.
      UNREADABLE  the board could not be read (wrong inferred token, timeout,
                  rate limit, no httpx). This is NOT evidence of anything.
                  Collapsing it into ABSENT once meant a network blip could
                  bury a live role for six months.
    """
    if httpx is None or not url or not title:
        return UNREADABLE, None
    listing = None
    for fn in _ATS_LISTINGS:
        try:
            listing = fn(url, timeout)
        except Exception:
            listing = None
        if listing is not None:
            break
    if listing is None:
        return UNREADABLE, None
    want = _norm_title(title)
    if not want:
        return UNREADABLE, None
    for job in listing:                     # exact title match first
        if _norm_title(job["title"]) == want:
            return RECOVERED, (job["url"], job["location"])
    for job in listing:                     # then a containment match
        got = _norm_title(job["title"])
        if got and (want in got or got in want):
            return RECOVERED, (job["url"], job["location"])
    return ABSENT, None


def recover_posting(url: str, title: str, timeout: float = 12.0):
    """(corrected_url, location) if `title` is live on the board, else None.

    None here means "not recovered" and does NOT distinguish an absent title
    from an unreadable board. Anything deciding whether a posting is dead must
    use check_board_for_title instead.
    """
    state, found = check_board_for_title(url, title, timeout)
    return found if state == RECOVERED else None


def _job_id(url: str) -> str:
    """Extract the posting id from a URL (numeric, UUID, or Workday R-id)."""
    for pat in (rf"({_UUID})", r"gh_jid=(\d+)", r"/jobs?/(\d+)",
                r"(R-?\d{4,})", r"/(\d{5,})"):
        m = re.search(pat, url, re.I)
        if m:
            return m.group(1)
    return ""


def _generic_status(url: str, timeout: float) -> bool | None:
    """Fallback for non-API hosts. Returns True/False/None (None = couldn't tell)."""
    try:
        with _client(timeout, follow=True) as c:
            r = c.get(url)
    except Exception:
        return None  # network hiccup — genuinely unknown
    if r.status_code in _DEAD_STATUS:
        return False
    if r.status_code >= 400:
        # 403 (bot block), 429 (rate limit), 5xx → couldn't tell.
        # Workday and many company career pages block CI runner IPs with 403.
        return None
    jid = _job_id(url)
    if jid and jid not in str(r.url):
        # The original job id is gone from the final URL after redirects.
        # If the final URL has NO job id at all (redirect to careers index,
        # homepage, etc.) → definitively dead.
        # If the final URL has a DIFFERENT job id the ATS may have re-encoded
        # the original id (e.g. Workday path-to-query rewrites) — defer to the
        # model JD read rather than false-dropping a live posting.
        if not _job_id(str(r.url)):
            return False
    body = (r.text or "").lower()
    if any(phrase in body for phrase in _CLOSED_PHRASES):
        return False
    # A 200 alone is NOT proof the role is open — a search/listing/careers page
    # also returns 200 (that once rubber-stamped a company's job-search link as "open").
    # Defer to the model actually reading the posting (filter_open's JD read).
    return None


def check_url_with_location(url: str, timeout: float = 12.0) -> tuple[bool | None, str | None]:
    """Check a single URL, returning (verdict, location).

    verdict: True (open) / False (dead) / None (unknown — bot block, timeout,
    or other ambiguity; never silently treated as "confirmed open").
    location: the posting's own location field from the ATS API, present only
    when an ATS API authoritatively confirmed the role open.
    """
    if httpx is None or not url:
        return None, None
    for ats_check in _ATS_CHECKS:
        try:
            verdict, loc = ats_check(url, timeout)
        except Exception:
            verdict, loc = None, None
        if verdict is not None:
            return verdict, loc  # authoritative ATS API answer
    return _generic_status(url, timeout), None


def check_url(url: str, timeout: float = 12.0) -> bool | None:
    """Check a single URL. Returns True (open) / False (dead) / None (unknown).

    None means the check was inconclusive — bot block, timeout, or other
    ambiguity. The caller decides how to handle unknowns; they must never
    be silently treated as "confirmed open."
    """
    verdict, _ = check_url_with_location(url, timeout)
    return verdict


_CONFIRM_PROMPT = """\
Fetch this URL and report what the posting ACTUALLY says — do not guess from the
title or company, read the page itself.

  Company: {company}
  Title:   {title}
  URL:     {url}

Determine:
  - open: true ONLY if the page shows THIS specific role and it is accepting
    applications right now. false if it is a careers index / search page, a
    closed / expired / filled posting, a 404 or error, a different role, or you
    cannot retrieve the page.
  - location: the work location EXACTLY as the posting states it (e.g.
    "Remote - US", "Springfield, IL", "Singapore", "London, UK", "Remote (EMEA)").
    Use the posting's own words. Empty string if the page truly doesn't say.

Return ONLY JSON: {{"open": true/false, "location": "<as stated>"}}.
"""


def _read_posting(llm, role) -> dict | None:
    """Fetch the posting and read its real open-state + location off the page.

    Anthropic's web_fetch runs from Anthropic infrastructure, so it reaches
    company/Workday pages that block GitHub-runner IPs (403). Returns
    {"open": bool, "location": str} or None if the read failed.
    """
    from .llm import LLM
    try:
        raw = llm.complete(
            _CONFIRM_PROMPT.format(
                company=role.company, title=role.title, url=role.apply_url
            ),
            use_web=True,
            use_fetch=True,
            max_tokens=600,
            effort="low",
        )
        data = LLM.extract_json(raw)
        if not isinstance(data, dict):
            return None
        return {
            "open": data.get("open") is True,
            "location": str(data.get("location") or "").strip(),
        }
    except Exception:
        return None


def _warn_no_httpx() -> None:
    """Announce the degraded path once per run.

    With httpx missing, every ATS/HTTP check returns "unknown" and each role
    falls through to the paid model JD read — which is both expensive and far
    weaker evidence than the ATS API. A run did exactly this and reported
    "0 confirmed (ATS/HTTP), 3 confirmed (JD read)" with no hint why.
    """
    global _WARNED_NO_HTTPX
    if not _WARNED_NO_HTTPX:
        _WARNED_NO_HTTPX = True
        print("  liveness: WARNING — httpx is not installed, so no ATS API or "
              "HTTP check can run. Every role falls back to the model JD read "
              "(slower, costlier, weaker). Install requirements.txt.")


_UNVERIFIED_NOTE = ("⚠️ Could not confirm this posting is still open. "
                    "Check the link before applying.")


def _flag_unverified(role: Role) -> None:
    """Kept without confirmation: say so on the issue, once."""
    if _UNVERIFIED_NOTE not in (role.notes or ""):
        role.notes = f"{role.notes} {_UNVERIFIED_NOTE}".strip() if role.notes \
            else _UNVERIFIED_NOTE


def filter_open(
    roles: list[Role], workers: int = 8, deadline: float = 120.0, llm=None,
    dropped_out: list | None = None,
) -> list[Role]:
    """Keep ONLY roles confirmed open, with location grounded in the real JD.

    Per role:
      - A confirmed-dead ATS/HTTP verdict (False) → dropped immediately.
      - A confirmed-open ATS verdict (True) that also returned the posting's
        own location field is grounded straight from that API response — no
        model call spent on it.
      - Otherwise, if an `llm` is given, the model fetches the posting and reads
        its true open-state AND location off the page. The role is kept only if
        the page confirms it open, and `role.location` is overwritten with what
        the posting actually says (so the caller's location filter judges the
        real location, not discovery's guess).
      - A role that still cannot be checked either way is KEPT and flagged in
        its notes. Only a positive dead signal drops a role.

    A role's location is never trusted from discovery alone when the page can
    be read.
    """
    if not roles:
        return roles
    if httpx is None:
        _warn_no_httpx()
    verdict: dict[int, bool | None] = {}
    ats_location: dict[int, str | None] = {}
    gate = threading.Semaphore(max(1, workers))
    done: "queue.Queue[int]" = queue.Queue()

    def work(role: Role) -> None:
        with gate:
            try:
                v, loc = check_url_with_location(role.apply_url)
                verdict[id(role)] = v
                ats_location[id(role)] = loc
            except Exception:
                verdict[id(role)] = None
                ats_location[id(role)] = None
            finally:
                done.put(1)

    for role in roles:
        threading.Thread(target=work, args=(role,), daemon=True).start()

    end = time.monotonic() + deadline
    for _ in range(len(roles)):
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        try:
            done.get(timeout=remaining)
        except queue.Empty:
            break

    confirmed = 0      # open per ATS API / HTTP (no JD read needed)
    api_grounded = 0   # of those, location came straight from the ATS API (no LLM spend)
    read_open = 0      # open per model JD read
    kept_unconf = 0    # couldn't verify either way — kept (it's a real deep link)
    regrounded = 0     # location corrected from the real posting
    recovered = 0      # dead job id, but the same title WAS live on the board
    dead = 0           # POSITIVELY confirmed closed — dropped
    kept: list[Role] = []
    dropped: list[tuple[Role, str]] = []   # (role, why) — printed below

    def _reground(role: Role, info: dict | None) -> None:
        nonlocal regrounded
        if info and info.get("location"):
            if info["location"].strip().lower() != (role.location or "").strip().lower():
                regrounded += 1
            role.location = info["location"]

    # Parallel JD reads — but ONLY for roles an ATS API couldn't fully resolve
    # (verdict True with no API location, or verdict None/inconclusive). Roles
    # an ATS API already confirmed open WITH a location are grounded for free
    # below and never reach this loop — that's the whole cost saving. Running
    # the remaining reads concurrently means the phase is bounded by the
    # SLOWEST single read, not the SUM. A 120-second cap prevents the verify
    # phase from hanging forever if any single _read_posting call times out.
    to_read = [
        role for role in roles
        if verdict.get(id(role)) is not False
        and not (verdict.get(id(role)) is True and ats_location.get(id(role)))
    ]
    jd_info: dict[int, dict | None] = {}
    if llm is not None and to_read:
        jd_q: "queue.Queue[int]" = queue.Queue()

        def _fetch_jd(r: Role) -> None:
            try:
                jd_info[id(r)] = _read_posting(llm, r)
            except Exception:
                jd_info[id(r)] = None
            finally:
                jd_q.put(1)

        for role in to_read:
            threading.Thread(target=_fetch_jd, args=(role,), daemon=True).start()

        jd_end = time.monotonic() + 120.0
        for _ in range(len(to_read)):
            rem = jd_end - time.monotonic()
            if rem <= 0:
                break
            try:
                jd_q.get(timeout=rem)
            except queue.Empty:
                break

    # Policy: drop ONLY on a positive "dead" signal. Every role here already has
    # a specific posting deep link (the discovery gate guarantees it), so when
    # verification genuinely can't tell — a bot-blocked page the model also can't
    # fetch — keep it rather than silently zeroing out the whole run. Returning a
    # real, in-scope, deep-linked posting that *might* be filled beats returning
    # nothing for weeks.
    for role in roles:
        v = verdict.get(id(role))
        if v is False:
            # An ATS 404 proves the JOB ID isn't on that board — NOT that the
            # role closed. Discovery only validates URL shape, so a fabricated
            # or mis-transcribed id is indistinguishable from a closed posting
            # at this point. Check the company's real board listing for the
            # same title before discarding what may be a live role.
            state, rec = check_board_for_title(role.apply_url, role.title)
            if state == RECOVERED:
                fixed_url, fixed_loc = rec
                print(f"    recovered {role.company} — {role.title}: id in the "
                      f"discovered URL was wrong, found it live on the board")
                role.apply_url = fixed_url
                if fixed_loc:
                    if fixed_loc.strip().lower() != (role.location or "").strip().lower():
                        regrounded += 1
                    role.location = fixed_loc
                recovered += 1
                kept.append(role)
                continue
            if state == UNREADABLE:
                # 404 on the id, but the board itself could not be read. One
                # signal, not two: keep the role and say so.
                kept_unconf += 1
                _flag_unverified(role)
                kept.append(role)
                continue
            dead += 1
            dropped.append((role, "ATS API 404 and no title match on the board"))
            continue

        aloc = ats_location.get(id(role))
        if v is True and aloc:
            # ATS API confirmed open AND gave us the posting's own location —
            # ground it for free, no model call spent.
            confirmed += 1
            api_grounded += 1
            if aloc.strip().lower() != (role.location or "").strip().lower():
                regrounded += 1
            role.location = aloc
            kept.append(role)
            continue

        info = jd_info.get(id(role)) if llm is not None else None

        if v is True:
            # Authoritative ATS/HTTP confirmed open but no API location — a
            # flaky model fetch must never drop it; the read only regrounds
            # location.
            confirmed += 1
            _reground(role, info)
            kept.append(role)
        elif info is not None and info["open"] is False:
            # The model actually read the page and it is closed/expired/404.
            dead += 1
            dropped.append((role, "model read the posting and it is closed/expired"))
        elif info is not None and info["open"] is True:
            read_open += 1
            _reground(role, info)
            kept.append(role)
        else:
            # Couldn't confirm either way (CI blocked AND model couldn't read).
            # Keep the real deep link rather than drop it.
            kept_unconf += 1
            _flag_unverified(role)
            kept.append(role)

    print(
        f"  liveness: {confirmed} confirmed (ATS/HTTP) [{api_grounded} free — "
        f"location from API, no LLM call], {read_open} confirmed (JD read), "
        f"{recovered} recovered (bad job id, role live on board), "
        f"{kept_unconf} kept-unverified, {regrounded} location-corrected, "
        f"{dead} dropped (confirmed closed)"
    )
    # Name every dropped role and the exact reason. Without this the log says
    # only "N dropped (confirmed closed)", which cannot be checked by hand —
    # the whole reason a run of all-closed verdicts went undiagnosed.
    for role, why in dropped:
        print(f"    dropped: {role.company} — {role.title} [{why}] {role.apply_url}")
    # Hand the drops back so the caller can remember them. Without this the
    # same dead postings are rediscovered, re-scored and re-dropped every
    # single week: the two highest-scoring roles of one run were both dead
    # postings that 404'd, for the third run running, having topped the list
    # on each of the earlier two as well.
    if dropped_out is not None:
        dropped_out.extend(dropped)
    return kept
