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

# The title filter applied to direct board reads. A board returns every
# posting the company has, most of them nothing like the job being searched
# for, so this keeps the funnel (and the scoring bill) to plausible titles.
# WHICH titles is the user's call: `targeting.title_filter` in the profile.
# Blank means no filter: every posting goes on to scoring. The LLM scoring
# stage makes the fine judgement either way; this only keeps the obvious
# mismatches out.
#
# Matching is on whole words and phrases, case-insensitive, so "ux" does not
# match inside "luxury" and "art" does not match inside "partner".


def _word_pattern(words) -> "re.Pattern | None":
    terms = [str(w).strip() for w in (words or []) if str(w).strip()]
    if not terms:
        return None
    alts = sorted((r"\s+".join(map(re.escape, t.split())) for t in terms),
                  key=len, reverse=True)
    return re.compile(r"(?<!\w)(?:" + "|".join(alts) + r")(?!\w)", re.I)


def title_filter(profile: dict | None) -> dict:
    """`targeting.title_filter` from the profile, compiled. Missing lists
    compile to None, which means "no constraint"."""
    tf = (((profile or {}).get("targeting") or {}).get("title_filter") or {})
    if not isinstance(tf, dict):
        tf = {}
    return {
        "levels": _word_pattern(tf.get("levels")),
        "functions": _word_pattern(tf.get("functions")),
        "exclude": _word_pattern(tf.get("exclude")),
    }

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


def is_target_title(title: str, profile: dict | None = None) -> bool:
    """True when a title passes the profile's `targeting.title_filter`.

    A title must contain one of `levels` (if any are listed), one of
    `functions` (if any are listed), and none of `exclude`. With no filter
    configured, every non-empty title passes.
    """
    t = (title or "").strip()
    if not t:
        return False
    f = title_filter(profile)
    if f["exclude"] is not None and f["exclude"].search(t):
        return False
    if f["levels"] is not None and not f["levels"].search(t):
        return False
    if f["functions"] is not None and not f["functions"].search(t):
        return False
    return True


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
    profile: dict | None = None,
) -> list[Role]:
    """Read every registered board and return roles passing the title filter.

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
            if not is_target_title(j["title"], profile):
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
          f"{len(roles)} role(s) passing your title filter")
    if unreadable:
        print(f"  boards: {len(unreadable)} board(s) returned nothing "
              f"(wrong/stale token or no open roles): {', '.join(sorted(unreadable)[:12])}"
              + (" …" if len(unreadable) > 12 else ""))
    return roles
