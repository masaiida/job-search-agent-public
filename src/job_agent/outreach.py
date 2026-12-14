"""Generate LinkedIn outreach drafts for a role the user has applied to.

Triggered by the outreach workflow when the user comments "Applied" and closes
a job-match GitHub issue. Fetches the issue, parses the role, finds up to 2
contacts (hiring manager + recruiter), drafts messages for each, and returns
a formatted markdown comment ready to post back on the issue.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

try:
    import httpx
except Exception:  # pragma: no cover
    httpx = None  # type: ignore

from .llm import LLM
from .models import Contact, Role

# Marker we embed in every outreach comment so we never post twice.
OUTREACH_MARKER = "<!-- job-agent-outreach -->"

_APPLY_URL_RE = re.compile(
    r"\*\*Apply[^*]*\*\*[:\s]+<?(https?://[^\s>)]+)>?", re.IGNORECASE
)
_TITLE_SCORE_RE = re.compile(r"^\[[\d]+\]\s*(.+?)\s*@\s*(.+)$")


# ── GitHub helpers ────────────────────────────────────────────────────────────

@dataclass
class IssueData:
    number: int
    title: str
    body: str
    comments: list[str]
    labels: list[str]


def _github_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


def fetch_issue(repo: str, number: int, token: str) -> IssueData | None:
    """Fetch issue title, body, comment bodies, and label names from GitHub."""
    if httpx is None:
        return None
    base = f"https://api.github.com/repos/{repo}/issues/{number}"
    headers = _github_headers(token)
    try:
        with httpx.Client(timeout=20, headers=headers) as client:
            r = client.get(base)
            if r.status_code != 200:
                return None
            issue = r.json()
            cr = client.get(f"{base}/comments")
            comments_raw = cr.json() if cr.status_code == 200 else []
    except Exception:
        return None
    return IssueData(
        number=number,
        title=issue.get("title", ""),
        body=issue.get("body", ""),
        comments=[c.get("body", "") for c in (comments_raw or [])],
        labels=[lb.get("name", "") for lb in issue.get("labels", [])],
    )


def already_has_outreach(issue: IssueData) -> bool:
    """True if we already posted an outreach comment on this issue."""
    return any(OUTREACH_MARKER in c for c in issue.comments)


def post_comment(repo: str, number: int, body: str, token: str) -> bool:
    if httpx is None:
        return False
    url = f"https://api.github.com/repos/{repo}/issues/{number}/comments"
    try:
        with httpx.Client(timeout=20, headers=_github_headers(token)) as client:
            r = client.post(url, json={"body": body})
            return r.status_code == 201
    except Exception:
        return False


# ── Role extraction ───────────────────────────────────────────────────────────

def role_from_issue(issue: IssueData) -> Role | None:
    """Parse company, title, and apply_url out of a job-match issue."""
    m = _TITLE_SCORE_RE.match(issue.title)
    if not m:
        return None
    title, company = m.group(1).strip(), m.group(2).strip()
    url_m = _APPLY_URL_RE.search(issue.body)
    apply_url = url_m.group(1).strip() if url_m else ""
    if not (title and company):
        return None
    return Role(company=company, title=title, apply_url=apply_url)


# ── Outreach generation ───────────────────────────────────────────────────────

_TYPE_LABEL = {
    "hiring_manager": "Hiring manager",
    "recruiter": "Talent Acquisition",
    "warm_path": "Warm path",
}


def _format_contact_block(role: Role, contact: Contact, index: int) -> str:
    label = _TYPE_LABEL.get(contact.contact_type, "")
    heading = f"### Contact {index}: {contact.name} — {contact.title}"
    if label:
        heading += f"  _({label})_"
    lines = [heading]

    # Confidence flag — anything below "high" gets a visible warning so a stale
    # or unverified contact is never presented as fact.
    if contact.confidence and contact.confidence != "high":
        lines.append(f"⚠️ **Confidence: {contact.confidence}** — verify before sending.")

    if contact.linkedin_url:
        lines.append(f"🔗 [LinkedIn profile]({contact.linkedin_url})")
    elif contact.search_hint:
        lines.append(f"🔍 *URL unconfirmed — search LinkedIn:* `{contact.search_hint}`")

    if contact.reason:
        lines.append(f"*Why:* {contact.reason}")
    lines.append("")
    lines.append("**Draft message** *(copy-paste into LinkedIn)*")
    lines.append("")
    lines.append(contact.draft_message or "*(message drafting failed)*")
    return "\n".join(lines)


def generate_comment(llm: LLM, role: Role, warm_path: dict | None = None) -> str:
    """Find contacts, draft messages, and return a formatted markdown comment."""
    from .linkedin import draft_message, find_contacts

    contacts = find_contacts(llm, role, warm_path=warm_path)

    if not contacts:
        body = "\n".join([
            OUTREACH_MARKER,
            "## LinkedIn Outreach",
            "",
            f"Searched for hiring manager and recruiter at **{role.company}** "
            "but couldn't find verifiable profiles. Try searching LinkedIn directly for:",
            f"- The VP/Senior Director who owns the {role.title} function",
            f"- Talent Acquisition or Recruiting at {role.company}",
        ])
        return body

    blocks = []
    for i, contact in enumerate(contacts[:3], 1):
        draft_message(llm, role, contact)
        blocks.append(_format_contact_block(role, contact, i))

    body = "\n\n---\n\n".join([
        "\n".join([
            OUTREACH_MARKER,
            "## LinkedIn Outreach",
            "",
            f"Found {len(contacts[:2])} contact(s) at **{role.company}**. "
            "Messages are ready to copy-paste into LinkedIn:",
        ]),
        *blocks,
        "*Generated by job-search-agent — send from your own LinkedIn account.*",
    ])
    return body


# ── Entry point ───────────────────────────────────────────────────────────────

def run_for_issue(issue_number: int, output_file: str = "outreach_out.md") -> None:
    """Fetch the issue, generate outreach, write to output_file.

    Reads GITHUB_TOKEN, GITHUB_REPOSITORY, and ANTHROPIC_API_KEY from env.
    Exits silently (writes nothing) if the issue isn't a job-match or already
    has an outreach comment.
    """
    import sys
    sys.path.insert(0, str(__file__))  # ensure src is on path when called directly

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repo:
        print("  outreach: GITHUB_TOKEN / GITHUB_REPOSITORY not set — skipping")
        return

    print(f"→ Fetching issue #{issue_number}…")
    issue = fetch_issue(repo, issue_number, token)
    if issue is None:
        print("  outreach: could not fetch issue — skipping")
        return

    if "job-match" not in issue.labels:
        print("  outreach: issue is not a job-match — skipping")
        return

    if already_has_outreach(issue):
        print("  outreach: already posted — skipping")
        return

    role = role_from_issue(issue)
    if role is None:
        print("  outreach: could not parse role from issue — skipping")
        return

    print(f"  role: {role.title} @ {role.company}")

    from .config import load_settings
    settings = load_settings()
    llm = LLM(settings)
    warm_path = settings.profile.get("warm_path") or {}

    print("→ Finding contacts and drafting messages…")
    comment = generate_comment(llm, role, warm_path=warm_path)

    with open(output_file, "w", encoding="utf-8") as f:
        f.write(comment)
    print(f"  wrote outreach comment to {output_file}")
    print(f"→ Cost: {llm.usage_summary()}")
