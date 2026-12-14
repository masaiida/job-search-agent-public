"""Deterministic discovery: read company ATS boards directly.

Web search was the only discovery mechanism, and it is unreliable in exactly
the ways observed run after run: the web_search tool rate-limits (3-5 of 9
angles lost per run), individual calls time out, and the model sometimes
returns plausibly-shaped but non-existent job URLs that later 404.

Greenhouse, Lever and Ashby all publish FREE PUBLIC APIs listing every open
job on a company's board. Reading those directly is strictly better for the
companies we know about:

  * no web search, so no rate limits and no per-angle timeouts
  * no LLM, so no cost and no fabricated URLs
  * titles, locations and apply URLs come from the ATS itself, so they are
    authoritative and already verified-open by construction

This does not replace the web-search angles — those still find companies not
in the registry. It guarantees a floor of coverage for the ones that are.

The registry lives in config/boards.yaml so it can be edited without code
changes. A wrong board token simply 404s and is skipped; every board that
fails to resolve is logged so bad tokens are visible and fixable.
"""

from __future__ import annotations

import html as _html
import queue
import re
import threading
from pathlib import Path

try:
    import httpx
except Exception:  # pragma: no cover - httpx ships with anthropic
    httpx = None  # type: ignore

import yaml

from .models import Role

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Test hook: an httpx transport routes all clients through it (see verify.py).
_TRANSPORT = None  # type: ignore

# Director-and-above signals. "manager" is deliberately absent so "Senior
# Product Manager" / "Group Product Manager" do not qualify. "partner" is also
# absent: in job titles it nearly always means partnerships, not seniority —
# including it let "Senior Manager - Product Partner Operations" and "Senior
# Partner Consultant, SI Programs" through as Director+.
_SENIOR = re.compile(
    r"\b(svp|evp|vp|vice\s+president|head\s+of|chief|cpo|general\s+manager|gm|"
    r"president|director)\b",
    re.I,
)
# Fractional / interim engagements. Treated as IN SCOPE, and they need their
# own signal for two reasons. "Fractional Product Leader" and "Fractional CPO / Advisor" carry no
# conventional exec noun for _SENIOR to match, and "fractional" or "interim" in
# a title is itself an executive marker: nobody advertises a fractional
# associate PM. Deliberately NOT including "part-time", which carries no
# seniority at all — "Part-Time Executive Assistant" would sail through. A
# part-time senior role still qualifies the normal way, via _SENIOR ("Head of
# Product (Part-Time)" matches "head of").
_FRACTIONAL = re.compile(r"\b(fractional|interim)\b", re.I)
# Below Director even though they contain a senior-looking word.
_NOT_SENIOR = re.compile(
    r"\b(associate|assistant|deputy|apprentice|intern|consultant)\b", re.I)
# Functions outside product / GM ownership. The LLM scoring stage still makes
# the fine judgement; this only keeps the obvious mismatches out of the funnel.
# The trailing block was added after a run surfaced 15 non-product roles that
# all scored 8-38: enterprise risk, servicing operations, corporate
# development, CPG partnerships, solutions consulting, technical program
# management, accounts management, chief of staff.
_OFF_FUNCTION = re.compile(
    r"\b(engineer|engineering|software|devops|sre|infrastructure|security|"
    r"sales|account\s+executive|marketing|brand|content|seo|recruit\w*|talent|"
    r"people|human\s+resources|\bhr\b|legal|counsel|paralegal|tax|audit|"
    r"controller|accounting|accountant|payroll|design|designer|creative|"
    r"\bart\b|ux|ui|"
    r"research\s+scientist|"
    r"data\s+scien(?:ce|tist)|analytics|machine\s+learning|customer\s+support|support|"
    r"success|nurse|clinical|facilities|workplace|communications|"
    r"public\s+relations|investor\s+relations|underwriter|collections|"
    # --- observed false positives ---
    r"risk|operations|program\s+management|corporate\s+development|"
    r"partnerships?|consulting|accounts?\s+management|servicing|architecture|"
    r"chief\s+of\s+staff|procurement|vendor|business\s+development)\b",
    re.I,
)


# How much job-description text to carry per role into scoring. The scorer
# previously received description="" for every board-sourced role — it was
# grading a lowercase board slug, a title and a location, with no idea what
# the job actually involved. Enough text to judge scope and domain, capped so
# a 30-role scoring call stays a sane size.
_DESC_CHARS = 1500
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")

# Sentences that state where the job actually is. These nearly always sit in
# the logistics/comp block at the END of a JD, past the _DESC_CHARS cut, so
# the scorer never saw them: it graded location from the ATS header field
# alone. A real example: a posting listed itself as "Remote, US" in the
# Greenhouse header and scored location_fit 15/15, while the JD body said
# the role is based in a specific metro. A wrong full score there can decide
# the whole call, so these sentences are pulled from the full text and carried
# alongside the excerpt no matter where in the posting they appear.
_LOCATION_SENTENCE = re.compile(
    # The leading/trailing context is length-bounded on purpose: a JD with a
    # long run of text and no sentence terminator would otherwise match
    # hundreds of irrelevant words and crowd out the clause itself.
    r"[^.!?]{0,160}\b(?:based\s+(?:in|out\s+of)|located\s+in|onsite|on-site|"
    r"in-office|in\s+the\s+office|hybrid|relocat\w*|"
    r"must\s+(?:live|reside|be)\b[^.!?]{0,40}?(?:in|near|within)|"
    r"commut\w*|days?\s+(?:a|per)\s+week|"
    r"this\s+(?:role|position)\s+is\s+(?:based|located))\b[^.!?]{0,200}[.!?]",
    re.I,
)
_LOCATION_NOTE_CHARS = 600


def _clean_text(raw: str) -> str:
    """HTML/entity-encoded JD body -> plain text, whitespace-collapsed."""
    if not raw:
        return ""
    text = _html.unescape(str(raw))
    text = _TAG.sub(" ", text)
    text = _html.unescape(text)          # entities can survive one pass
    full = _WS.sub(" ", text).strip()
    head = full[:_DESC_CHARS]
    tail = _location_note(full, head)
    return head + tail


def _location_note(full: str, head: str) -> str:
    """Location-stating sentences from `full` that `head` does not already carry."""
    if len(full) <= len(head):
        return ""
    found: list[str] = []
    for m in _LOCATION_SENTENCE.finditer(full):
        s = m.group(0).strip()
        if not s or s in head or s in found:
            continue
        found.append(s)
        if len(" ".join(found)) >= _LOCATION_NOTE_CHARS:
            break
    if not found:
        return ""
    return " … [location per JD] " + " ".join(found)[:_LOCATION_NOTE_CHARS]


def _first_text(job: dict, *keys: str) -> str:
    """First non-empty description-ish field, tolerant of ATS schema drift."""
    for k in keys:
        v = job.get(k)
        if isinstance(v, str) and v.strip():
            return _clean_text(v)
    return ""


def _client(timeout: float):
    kwargs = dict(follow_redirects=True, timeout=timeout,
                  headers={"User-Agent": _UA})
    if _TRANSPORT is not None:
        kwargs["transport"] = _TRANSPORT
    return httpx.Client(**kwargs)


def is_target_title(title: str) -> bool:
    """True for Director-and-above product / GM style titles.

    Fractional, interim and part-time engagements are in scope. They get two
    allowances over a permanent title: "fractional"/"interim" counts as a
    seniority signal by itself, and it overrides the `consultant` veto in
    _NOT_SENIOR — that veto exists to block "Senior Partner Consultant, SI
    Programs", but "Fractional Product Consultant" is a different animal and
    was being dropped with it. The off-function filter still applies to both.
    """
    t = (title or "").strip()
    if not t:
        return False
    fractional = bool(_FRACTIONAL.search(t))
    if _NOT_SENIOR.search(t) and not fractional:
        return False
    if not (fractional or _SENIOR.search(t)):
        return False
    return not _OFF_FUNCTION.search(t)


# ── Per-ATS board readers. Each returns [] on any failure, never raises. ─────

def _greenhouse_board(token: str, timeout: float) -> list[dict]:
    # content=true returns each posting's full JD in the SAME listing call —
    # no extra request per job, and it is what makes real scoring possible.
    url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
    with _client(timeout) as c:
        r = c.get(url)
    if r.status_code != 200:
        return []
    out = []
    for j in r.json().get("jobs") or []:
        out.append({
            "title": j.get("title") or "",
            "location": ((j.get("location") or {}).get("name") or ""),
            "url": j.get("absolute_url")
                   or f"https://job-boards.greenhouse.io/{token}/jobs/{j.get('id')}",
            "description": _first_text(j, "content", "description"),
        })
    return out


def _lever_board(token: str, timeout: float) -> list[dict]:
    url = f"https://api.lever.co/v0/postings/{token}?mode=json"
    with _client(timeout) as c:
        r = c.get(url)
    if r.status_code != 200:
        return []
    data = r.json()
    if not isinstance(data, list):
        return []
    out = []
    for j in data:
        out.append({
            "title": j.get("text") or "",
            "location": ((j.get("categories") or {}).get("location") or ""),
            "url": j.get("hostedUrl")
                   or f"https://jobs.lever.co/{token}/{j.get('id')}",
            "description": _first_text(j, "descriptionPlain", "description"),
        })
    return out


def _ashby_board(token: str, timeout: float) -> list[dict]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{token}"
    with _client(timeout) as c:
        r = c.get(url)
    if r.status_code != 200:
        return []
    out = []
    for j in r.json().get("jobs") or []:
        out.append({
            "title": j.get("title") or "",
            "location": j.get("location") or "",
            "url": j.get("jobUrl")
                   or f"https://jobs.ashbyhq.com/{token}/{j.get('id')}",
            "description": _first_text(j, "descriptionPlain", "descriptionHtml",
                                       "description"),
        })
    return out


_READERS = {
    "greenhouse": _greenhouse_board,
    "lever": _lever_board,
    "ashby": _ashby_board,
}


def load_registry(path: str | Path | None = None) -> dict[str, list[str]]:
    """Load config/boards.yaml -> {"greenhouse": [tokens], ...}."""
    if path is None:
        path = Path(__file__).resolve().parents[2] / "config" / "boards.yaml"
    path = Path(path)
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out: dict[str, list[str]] = {}
    for ats, tokens in data.items():
        if ats in _READERS and isinstance(tokens, list):
            out[ats] = [str(t).strip() for t in tokens if str(t).strip()]
    return out


def crawl(
    registry: dict[str, list[str]] | None = None,
    *,
    timeout: float = 15.0,
    workers: int = 8,
) -> list[Role]:
    """Read every registered board and return Director+ product/GM roles.

    Pure HTTP against public ATS APIs — no web search, no LLM, no cost. A
    board that cannot be read is skipped and reported, so a stale or wrong
    token is visible rather than silently reducing coverage.
    """
    if httpx is None:
        # Never fail silently here: this exact path returned [] with no log
        # output, and the run reported "0 from direct board reads" as if the
        # boards were simply empty. httpx is a DIRECT dependency (see
        # requirements.txt) — if it is missing, say so loudly.
        print("  boards: SKIPPED — httpx is not installed, so no ATS board "
              "could be read. This silently disables deterministic discovery; "
              "install requirements.txt.")
        return []
    if registry is None:
        registry = load_registry()
    targets = [(ats, tok) for ats, toks in registry.items() for tok in toks]
    if not targets:
        return []

    print(f"  boards: reading {len(targets)} ATS board(s) directly (no web search)…")

    gate = threading.Semaphore(max(1, workers))
    q: "queue.Queue[tuple[str, str, list[dict], bool]]" = queue.Queue()

    def worker(ats: str, token: str) -> None:
        with gate:
            try:
                jobs = _READERS[ats](token, timeout)
                ok = True
            except Exception:
                jobs, ok = [], False
            q.put((ats, token, jobs, ok))

    for ats, token in targets:
        threading.Thread(target=worker, args=(ats, token), daemon=True).start()

    roles: list[Role] = []
    seen: set[str] = set()
    unreadable: list[str] = []
    total_jobs = 0

    for _ in range(len(targets)):
        ats, token, jobs, ok = q.get()
        if not jobs:
            unreadable.append(f"{ats}:{token}")
            continue
        total_jobs += len(jobs)
        for j in jobs:
            if not is_target_title(j["title"]):
                continue
            url = (j.get("url") or "").strip()
            if not url:
                continue
            role = Role(
                company=token,
                title=j["title"].strip(),
                apply_url=url,
                location=(j.get("location") or "").strip(),
                description=(j.get("description") or "").strip(),
                source_url=url,
                notes="Found by direct ATS board read (authoritative listing).",
            )
            if role.fingerprint in seen:
                continue
            seen.add(role.fingerprint)
            roles.append(role)

    print(f"  boards: {total_jobs} posting(s) across "
          f"{len(targets) - len(unreadable)}/{len(targets)} readable board(s) -> "
          f"{len(roles)} Director+ product/GM role(s)")
    if unreadable:
        print(f"  boards: {len(unreadable)} board(s) returned nothing "
              f"(wrong/stale token or no open roles): {', '.join(sorted(unreadable)[:12])}"
              + (" …" if len(unreadable) > 12 else ""))
    return roles
