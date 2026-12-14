"""Read the user's decisions from GitHub issues and feed them back in.

Each role is posted as its own GitHub issue carrying a hidden marker
``<!-- job-agent fp:FINGERPRINT -->``. The user records a decision by
commenting on the issue (e.g. "Applied" or "Rejected — reason: role scope")
and closing it. On each run we read those comments, update the local DB, and
build a short "learnings" note that is injected into discovery and scoring so
search quality and scoring fidelity keep improving.

Networking is best-effort: any failure here must never break a run.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

try:
    import httpx  # bundled with the anthropic SDK
except Exception:  # pragma: no cover - httpx is always present in practice
    httpx = None  # type: ignore

GITHUB_API = "https://api.github.com"
_MARKER_RE = re.compile(r"job-agent fp:([0-9a-fA-F]+)")
_REASON_RE = re.compile(r"reason\s*[:\-]?\s*(.+)", re.IGNORECASE)


@dataclass
class Decision:
    fingerprint: str
    decision: str   # applied | rejected | dismissed
    reason: str
    title: str


def parse_decision(comments: list[str], state: str) -> tuple[str | None, str]:
    """Decide an issue's outcome from its comments + state. Pure / testable.

    Each comment is evaluated individually in chronological order; the LAST
    explicit decision wins. This lets a user correct an earlier comment
    (e.g., "Applied" followed by "Rejected — reason: …" → recorded as rejected).
    """
    decision: str | None = None
    reason = ""
    for comment in comments:
        text = comment or ""
        low = text.lower()
        if "applied" in low:
            decision, reason = "applied", ""
        elif "reject" in low:
            m = _REASON_RE.search(text)
            reason = m.group(1).strip().rstrip(".")[:200] if m else ""
            decision = "rejected"
    if decision:
        return decision, reason
    if state == "closed":
        return "dismissed", ""
    return None, ""


def extract_fingerprint(body: str) -> str | None:
    m = _MARKER_RE.search(body or "")
    return m.group(1) if m else None


def fetch_decisions(token: str, repo: str) -> list[Decision]:
    """Pull every agent-created issue and resolve the user's decision on it."""
    if httpx is None:
        return []
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    decisions: list[Decision] = []
    with httpx.Client(timeout=30, headers=headers) as client:
        page = 1
        while True:
            r = client.get(
                f"{GITHUB_API}/repos/{repo}/issues",
                params={"state": "all", "per_page": 100, "page": page},
            )
            r.raise_for_status()
            issues = r.json()
            if not issues:
                break
            for issue in issues:
                if "pull_request" in issue:
                    continue
                fp = extract_fingerprint(issue.get("body") or "")
                if not fp:
                    continue
                comments: list[str] = []
                if issue.get("comments", 0):
                    cr = client.get(
                        f"{GITHUB_API}/repos/{repo}/issues/{issue['number']}/comments",
                        params={"per_page": 100},
                    )
                    if cr.status_code == 200:
                        comments = [c.get("body", "") for c in cr.json()]
                decision, reason = parse_decision(comments, issue.get("state", "open"))
                if decision:
                    decisions.append(
                        Decision(fp, decision, reason, issue.get("title", ""))
                    )
            if len(issues) < 100:
                break
            page += 1
    return decisions


def build_learnings(applied: list[str], rejected: list[tuple[str, str]]) -> str:
    """A compact note injected into discovery/scoring prompts."""
    if not applied and not rejected:
        return ""
    lines = ["The user has reviewed past suggestions — calibrate to this feedback:"]
    if applied:
        lines.append(
            "ALREADY APPLIED — do NOT surface these roles again, nor any repost or "
            "duplicate (same company + same or near-identical title). They are listed "
            "ONLY so you recognize and EXCLUDE them. You may infer the KINDS of "
            "companies and role themes the user likes, but never re-list these roles:"
        )
        for title in applied[:20]:
            lines.append(f"  - {title}")
    if rejected:
        lines.append("REJECTED (avoid similar; respect the stated reasons):")
        for title, reason in rejected[:15]:
            lines.append(f"  - {title}" + (f" — reason: {reason}" if reason else ""))
    return "\n".join(lines)


def sync(store, already_applied_yaml: list[str] | None = None) -> str:
    """Read decisions from GitHub, persist them, and return a learnings note.

    `already_applied_yaml` seeds the applied list from profile.yaml so those
    companies/titles are excluded from discovery even if they've never been
    surfaced by this agent (manual applications, prior runs, etc.).

    Returns "" (and logs) on any problem so the run continues normally.
    """
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")

    # Seed from profile YAML — these are always excluded regardless of DB state.
    applied: list[str] = list(already_applied_yaml or [])
    rejected: list[tuple[str, str]] = []

    if token and repo:
        try:
            decisions = fetch_decisions(token, repo)
        except Exception as e:  # network, auth, rate limit, etc.
            print(f"  feedback: skipped ({type(e).__name__}: {e})")
            decisions = []

        for d in decisions:
            store.record_decision(d.fingerprint, d.decision, d.reason)
            if d.decision == "applied":
                applied.append(d.title)
            elif d.decision == "rejected":
                rejected.append((d.title, d.reason))

        gh_applied = sum(1 for d in decisions if d.decision == "applied")
        gh_rejected = sum(1 for d in decisions if d.decision == "rejected")
        if decisions:
            print(
                f"  feedback: {gh_applied} applied, {gh_rejected} rejected, "
                f"{len(decisions)} decisions total"
            )

    yaml_count = len(already_applied_yaml or [])
    if yaml_count:
        print(f"  feedback: +{yaml_count} already-applied entries from profile.yaml")

    return build_learnings(applied, rejected)


# ── already-applied suppression ──────────────────────────────────────────────
#
# build_learnings() asks the model, in capital letters, not to re-surface a
# role the user has already applied to. Observed in practice: it surfaced a
# role at 99/100 whose own already-applied entry was the FIRST line of that
# very list. A prompt instruction is not an enforcement mechanism, so the
# check below runs in code.
#
# profile.yaml entries are free text written by a human, in the shape
# "Company — Title (Location)". The company is everything before the first
# em/en dash or hyphen separator; the trailing parenthetical is location, not
# title.

_ENTRY_RE = re.compile(r"^\s*(?P<company>.+?)\s*[—–-]\s*(?P<title>.+?)\s*$")
_PAREN_TAIL_RE = re.compile(r"\s*\([^()]*\)\s*$")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def parse_applied_entry(entry: str) -> tuple[str, str] | None:
    """"Company — Title (Location)" -> (normalized company, normalized title)."""
    m = _ENTRY_RE.match(entry or "")
    if not m:
        return None
    company = _norm(m.group("company"))
    title = _norm(_PAREN_TAIL_RE.sub("", m.group("title")))
    if not company or not title:
        return None
    return company, title


def applied_index(entries: list[str]) -> list[tuple[str, str, str]]:
    """(company, title, original entry) for every parseable already-applied line."""
    out = []
    for e in entries or []:
        parsed = parse_applied_entry(e)
        if parsed:
            out.append((parsed[0], parsed[1], e))
    return out


def applied_match(company: str, title: str,
                  index: list[tuple[str, str, str]]) -> tuple[str, str] | None:
    """Does this role look like one the user already applied to?

    Returns (kind, the matching profile entry), where kind is:

      "exact"   — same company, same title. Unambiguous: drop it.
      "partial" — same company, and one title is a prefix of the other, e.g.
                  profile "Senior Director, Product Management" against the
                  board's "Senior Director, Product Management (Platform)".

    "partial" is deliberately NOT treated as a drop. A company can have two
    distinct
    senior roles whose titles differ only by a specialty, and a free-text
    already-applied entry can name neither, so suppressing both would hide a
    role the user may never have applied to. The caller flags these instead and lets the user
    decide — a visible "you may have already applied" beats a silent drop.
    """
    c, t = _norm(company), _norm(title)
    if not c or not t:
        return None
    for ac, at, raw in index:
        if ac != c:
            continue
        if at == t:
            return "exact", raw
        if t.startswith(at) or at.startswith(t):
            return "partial", raw
    return None
