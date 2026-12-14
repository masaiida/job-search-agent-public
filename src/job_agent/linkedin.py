"""Identify networking contacts near the hiring team and draft outreach messages.

DRAFT-ONLY: the agent identifies contacts and writes the message; the user
sends it manually from their own LinkedIn account. This keeps the workflow
within LinkedIn's Terms of Service (no automated scraping or messaging).

Quality model
-------------
Each of the three contact slots is searched in its OWN parallel web-search
call so none starve the others of search budget (the earlier single-call
design ran out of budget mid-task and returned junior recruiters):

  1. Hiring manager — the current leader who owns this role's function
  2. TA lead — the most senior recruiter, executive-search-focused for Dir+ roles
  3. Warm path — a current employee sharing a background signal, ranked by how
     relevant their function is to the role (a sales AE alum is near-useless)

Every candidate must be verified as CURRENTLY at the company; the model
reports a confidence level and the currency evidence so a stale contact
(e.g. someone who left a year ago) is flagged rather than presented as fact.
LinkedIn URLs are only included when confirmed — otherwise a search string is
returned instead of a guessed URL.
"""

from __future__ import annotations

import threading
from datetime import date

from .llm import LLM
from .models import Contact, Role

# Shared rules appended to every find prompt.
_FIND_RULES = """\
Hard rules:
  - CURRENCY: Only surface someone you can confirm is CURRENTLY at the company \
as of {year}. Search for recent evidence (recent posts, current title on \
LinkedIn, recent company announcements). If the obvious person appears to have \
LEFT, do not present them as current — either find the person who holds the \
role now, or return them with confidence "low" and say so plainly in "reason".
  - NO INVENTED URLs: set "linkedin_url" only if you actually found and verified \
the real public profile URL. If you cannot confirm the exact URL, set it to "" \
and put a precise LinkedIn search string in "search_hint" (e.g. \
"Jane Smith VP Product {company}").
  - Confidence: "high" = verified current employee with confirmed profile; \
"medium" = strong evidence but one piece unconfirmed; "low" = best guess, \
notable doubt (state the doubt in "reason").

Return ONLY a JSON object with these keys (or the literal null if you truly \
cannot identify anyone):
  - name          (string)
  - title         (string)
  - linkedin_url  (string — verified public profile URL, or "")
  - reason        (string — why they fit AND your currency evidence)
  - confidence    (string — "high" | "medium" | "low")
  - search_hint   (string — LinkedIn search string, or "")
"""

_FIND_HIRING_MANAGER = """\
Use web search to identify the SINGLE most likely hiring manager for this role: \
the leader who owns the function this position reports into (e.g. for a product \
role, the Head/VP/CPO of Product; for a role in a specific product area, the \
leader of that org). Prefer the direct manager over the CEO. Confirm they currently \
hold that role.

Role:
  Company: {company}
  Title:   {title}
  Link:    {apply_url}

{rules}
"""

_FIND_TA_LEAD = """\
Use web search to identify the best Talent Acquisition contact for this role. \
This is a Director-or-above / executive-level role, so prioritize SENIORITY and \
EXECUTIVE-SEARCH focus: look for "Head of Executive Recruiting", "Director, \
Talent Acquisition", "Leadership Recruiter", or whoever owns senior/leadership \
hiring at the company. A generic junior "Recruiter" is a last resort, not the \
target — only return one if no senior TA leader can be found.

Role:
  Company: {company}
  Title:   {title}
  Link:    {apply_url}

{rules}
"""

_FIND_WARM_PATH = """\
Use web search to identify ONE current employee at the company who shares a \
genuine background signal with the applicant:
  Former employers: {warm_employers}
  Schools attended: {warm_schools}

RANK BY RELEVANCE, not just overlap. A person whose CURRENT function is in or \
adjacent to this role (product, the role's own product area, finance, \
strategy, or the \
hiring team itself) is far more valuable than someone in an unrelated function \
such as Sales or Support — even if the unrelated person is also an alum. Only \
return a low-relevance match (e.g. a sales rep who happens to share a school) \
with confidence "low", and say in "reason" that the connection is warm but \
holds little influence on this hire. If there is no useful overlap at all, \
return null.

Role:
  Company: {company}
  Title:   {title}
  Link:    {apply_url}

{rules}
"""


def _run_find(llm: LLM, prompt: str, contact_type: str, company: str) -> Contact | None:
    """Run one focused find search and parse a single Contact (or None)."""
    raw = llm.complete(prompt, use_web=True, max_tokens=8000)
    try:
        data = llm.extract_json(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("name"):
        return None
    return Contact(
        name=str(data.get("name", "")).strip(),
        title=str(data.get("title", "")).strip(),
        company=company,
        linkedin_url=str(data.get("linkedin_url", "")).strip(),
        reason=str(data.get("reason", "")).strip(),
        confidence=str(data.get("confidence", "")).strip().lower(),
        search_hint=str(data.get("search_hint", "")).strip(),
        contact_type=contact_type,
    )


def find_contacts(
    llm: LLM,
    role: Role,
    warm_path: dict | None = None,
    year: int | None = None,
) -> list[Contact]:
    """Find up to 3 contacts via parallel per-slot searches.

    Returns them in priority order: hiring manager, TA lead, warm path.
    Each slot gets its own full-budget web search so none starves the others.
    """
    if year is None:
        year = date.today().year
    wp = warm_path or {}
    employers = ", ".join(wp.get("former_employers", [])) or "none specified"
    schools = ", ".join(wp.get("schools", [])) or "none specified"
    rules = _FIND_RULES.format(year=year, company=role.company)

    common = dict(company=role.company, title=role.title, apply_url=role.apply_url)
    specs = [
        ("hiring_manager", _FIND_HIRING_MANAGER.format(rules=rules, **common)),
        ("recruiter", _FIND_TA_LEAD.format(rules=rules, **common)),
        ("warm_path", _FIND_WARM_PATH.format(
            rules=rules, warm_employers=employers, warm_schools=schools, **common)),
    ]

    results: dict[str, Contact | None] = {}
    lock = threading.Lock()

    def worker(ctype: str, prompt: str) -> None:
        try:
            contact = _run_find(llm, prompt, ctype, role.company)
        except Exception:
            contact = None
        with lock:
            results[ctype] = contact

    threads = [
        threading.Thread(target=worker, args=(c, p), daemon=True) for c, p in specs
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ordered = ["hiring_manager", "recruiter", "warm_path"]
    return [results[c] for c in ordered if results.get(c) is not None]


# ── Message drafting ──────────────────────────────────────────────────────────

# The gold standard for outreach: concrete titles and business units, zero
# filler, one specific timed ask. Used as the few-shot exemplar so drafts match
# that register.
#
# REPLACE THIS with a message in YOUR voice, naming YOUR real roles. The model
# copies the register of whatever is here, so a generic example produces
# generic drafts. The names and companies below are fictional.
_GOLD_EXAMPLE = """\
Hi Jordan — reaching out about the Head of Product role at Northwind. I've \
spent the last several years building developer platforms with full product-line \
ownership — Director of Product, CI Analytics at Globex, and Group PM, Developer \
Experience at Initech before that. The platform scope here is what draws me to \
this role. Would you have 15 minutes to connect this week or next?"""

_DRAFT_RULES = """\
This is the GOLD-STANDARD example of the applicant's own voice. Match its \
register exactly — concrete, senior, warm, zero filler:
---
{gold}
---

Rules:
  - Under 90 words. First person as the applicant. No emojis, no "Dear".
  - Pull the 2-3 MOST role-relevant credentials from the applicant's profile \
above, using the EXACT titles and business units (e.g. "Director of Product, \
CI Analytics", "Group PM, Developer Experience") — never a vague summary like \
"experience in the industry".
  - BANNED filler phrases — do not use any of these or similar: "wanted to \
reach out directly", "feels like a natural fit", "I'd love to hear more about \
the team's current priorities", "I came across", generic flattery.
  - End with ONE specific, time-bound ask (e.g. "15 minutes this week or next?").

Return ONLY the message text."""

_DRAFT_HIRING_MANAGER = """\
Write a LinkedIn outreach message to the HIRING MANAGER. Tone: peer-to-peer, \
leader-to-leader. Lead with the single most role-relevant credential, signal \
you understand the mandate, and ask for a short conversation.

Contact: {name}, {title} at {company}
Role applied for: {title_role} ({apply_url})

{rules}
"""

_DRAFT_RECRUITER = """\
Write a LinkedIn outreach message to a RECRUITER / Talent Acquisition leader. \
Tone: make their job easy — signal seniority and fit fast and concretely so \
they can immediately see you're a strong candidate worth advancing.

Contact: {name}, {title} at {company}
Role applied for: {title_role} ({apply_url})

{rules}
"""

_DRAFT_WARM_PATH = """\
Write a LinkedIn outreach message to a WARM-PATH contact (a current employee who \
shares the applicant's background). Tone: open with the genuine shared \
connection as the real reason for reaching out, then bridge to the role and ask \
for insight or a light internal nudge.

Contact: {name}, {title} at {company}
Shared background / why they're a warm contact: {reason}
Role applied for: {title_role} ({apply_url})

{rules}
"""

_DRAFT_BY_TYPE = {
    "hiring_manager": _DRAFT_HIRING_MANAGER,
    "recruiter": _DRAFT_RECRUITER,
    "warm_path": _DRAFT_WARM_PATH,
}


def draft_message(llm: LLM, role: Role, contact: Contact) -> str:
    """Draft a LinkedIn outreach message tailored to the contact type."""
    template = _DRAFT_BY_TYPE.get(contact.contact_type, _DRAFT_HIRING_MANAGER)
    rules = _DRAFT_RULES.format(gold=_GOLD_EXAMPLE)
    prompt = template.format(
        name=contact.name,
        title=contact.title,
        company=contact.company,
        reason=contact.reason,
        title_role=role.title,
        apply_url=role.apply_url,
        rules=rules,
    )
    msg = llm.complete(prompt, max_tokens=2000).strip()
    contact.draft_message = msg
    return msg
