"""Core data structures shared across the pipeline."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Role:
    """An open role discovered by the agent."""

    company: str
    title: str
    # Direct application URL on the company's own site (NOT a job board).
    apply_url: str
    location: str = ""
    source_url: str = ""        # board/listing where the agent found the lead
    description: str = ""       # short summary
    posted_date: str = ""
    notes: str = ""             # e.g. "verified open"; "company link not found"

    # Filled in by the matching stage.
    relevance_score: int = 0
    rationale: str = ""
    # Per-criterion points behind relevance_score, e.g.
    # {"seniority_fit": 20, "domain_fit": 25, ...}. Kept so a score is always
    # explainable — "disqualified for scoring 44" is useless without showing
    # which criteria lost the points.
    score_breakdown: dict[str, int] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        """Stable ID for dedup: company + normalized title.

        Deliberately URL-independent so the same role posted at a new URL
        still de-dupes against a prior application.
        """
        key = f"{self.company.strip().lower()}::{self.title.strip().lower()}"
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    @property
    def dedup_key(self) -> str:
        """Punctuation/whitespace-insensitive identity for dedup.

        Collapses everything but letters and digits so reposts that differ only
        in punctuation or spacing — e.g. "Growth/AI" vs "Growth / AI" — still
        collide. Kept separate from `fingerprint` (which is embedded in issue
        markers and must stay stable) so this can tighten without a migration.
        """
        norm = lambda s: re.sub(r"[^a-z0-9]+", "", (s or "").lower())  # noqa: E731
        return f"{norm(self.company)}::{norm(self.title)}"

    @property
    def ats_key(self) -> str:
        """The ATS's own posting id, e.g. "gh:7000000101" — "" if not derivable.

        `fingerprint` and `dedup_key` are both company+title, deliberately
        URL-independent so a repost at a new URL still collides. That has an
        exact inverse failure: when the EMPLOYER edits the title of a posting
        that keeps its URL, the role gets a brand-new identity and every
        decision the user recorded against it stops applying.

        Observed twice in a single run: two roles that had already been
        reviewed and declined came back as brand-new matches a few weeks
        later, because each employer had edited the posting's title while
        keeping its URL. One gained a product-area suffix, the other a
        product-name suffix. Same posting, same id, new identity.

        The posting id is the one identifier the employer does not change. It
        is used ALONGSIDE the title keys, never instead of them — a genuine
        repost gets a new id and must still be caught by title.

        Greenhouse ids are globally unique, so the board URL
        (…greenhouse.io/acme/jobs/7000000101) and the embedded-board form
        (…initech.com/careers/position/8000012/?gh_jid=8000012) normalize to
        the same key, which is what links Initech's two sightings.
        """
        url = (self.apply_url or "").strip()
        if not url:
            return ""
        m = re.search(r"[?&]gh_jid=(\d+)", url, re.I)
        if m:
            return f"gh:{m.group(1)}"
        if re.search(r"greenhouse\.io", url, re.I):
            m = re.search(r"/jobs/(\d+)", url)
            if m:
                return f"gh:{m.group(1)}"
        m = re.search(r"jobs\.lever\.co/[^/]+/([0-9a-f-]{16,})", url, re.I)
        if m:
            return f"lever:{m.group(1).lower()}"
        m = re.search(r"jobs\.ashbyhq\.com/[^/]+/([0-9a-f-]{16,})", url, re.I)
        if m:
            return f"ashby:{m.group(1).lower()}"
        return ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Role":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Application:
    """A record of a role we surfaced and/or applied to."""

    fingerprint: str
    company: str
    title: str
    apply_url: str
    status: str                 # surfaced | approved | applied | skipped | failed
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    relevance_score: int = 0
    notes: str = ""


@dataclass
class Contact:
    """A networking target identified for follow-up."""

    name: str
    title: str
    company: str
    linkedin_url: str = ""
    reason: str = ""            # why they're relevant + currency evidence
    draft_message: str = ""
    contact_type: str = ""      # "hiring_manager" | "recruiter" | "warm_path" | ""
    confidence: str = ""        # "high" | "medium" | "low" — verification strength
    search_hint: str = ""       # LinkedIn search string when no URL was confirmed
