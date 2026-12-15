"""Tests for outreach module — no network, no LLM calls."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent.outreach import (
    IssueData,
    already_has_outreach,
    role_from_issue,
    OUTREACH_MARKER,
    _format_contact_block,
)
from job_agent.models import Contact, Role


# ── role_from_issue ───────────────────────────────────────────────────────────

def _make_issue(title: str, body: str, labels=None, comments=None) -> IssueData:
    return IssueData(
        number=42,
        title=title,
        body=body,
        comments=comments or [],
        labels=labels or ["job-match"],
    )


SAMPLE_BODY = """\
**Fit score: 82 / 100**

**Why:** Strong match.

- **Location:** Remote (US)
- **Apply (company site if found):** https://job-boards.greenhouse.io/acme/jobs/12345
- **Found via:** https://linkedin.com/jobs/1

Description here.

<!-- job-agent fp:abc123def456 -->
"""


def test_role_from_issue_parses_correctly():
    issue = _make_issue("[82] VP of Supply Chain @ Acme Corp", SAMPLE_BODY)
    role = role_from_issue(issue)
    assert role is not None
    assert role.company == "Acme Corp"
    assert role.title == "VP of Supply Chain"
    assert role.apply_url == "https://job-boards.greenhouse.io/acme/jobs/12345"


def test_role_from_issue_handles_multi_word_company():
    body = SAMPLE_BODY.replace("greenhouse.io/acme/jobs/12345",
                                "lever.co/vandelay/abcd1234")
    issue = _make_issue("[75] Head of Supply Chain @ Vandelay Industries Inc", body)
    role = role_from_issue(issue)
    assert role.company == "Vandelay Industries Inc"
    assert role.title == "Head of Supply Chain"


def test_role_from_issue_bad_title_returns_none():
    issue = _make_issue("Not a job title format", SAMPLE_BODY)
    assert role_from_issue(issue) is None


def test_role_from_issue_missing_apply_url_still_parses():
    body = "**Fit score: 70 / 100**\n\nNo apply link here.\n"
    issue = _make_issue("[70] VP Supply Chain @ Globex", body)
    role = role_from_issue(issue)
    assert role is not None
    assert role.apply_url == ""


# ── already_has_outreach ──────────────────────────────────────────────────────

def test_already_has_outreach_false_when_no_comments():
    issue = _make_issue("[80] VP @ Co", SAMPLE_BODY, comments=[])
    assert already_has_outreach(issue) is False


def test_already_has_outreach_false_when_no_marker():
    issue = _make_issue("[80] VP @ Co", SAMPLE_BODY, comments=["Applied", "Good luck!"])
    assert already_has_outreach(issue) is False


def test_already_has_outreach_true_when_marker_present():
    issue = _make_issue("[80] VP @ Co", SAMPLE_BODY,
                        comments=[f"Applied", f"{OUTREACH_MARKER}\n## LinkedIn Outreach"])
    assert already_has_outreach(issue) is True


# ── _format_contact_block ─────────────────────────────────────────────────────

def test_format_contact_block_includes_key_fields():
    role = Role(company="Acme", title="VP Supply Chain",
                apply_url="https://greenhouse.io/acme/jobs/1")
    contact = Contact(
        name="Jane Smith",
        title="VP Engineering",
        company="Acme",
        linkedin_url="https://linkedin.com/in/janesmith",
        reason="Likely hiring manager for this role",
        draft_message="Hi Jane, I noticed Acme is hiring a VP Supply Chain...",
    )
    block = _format_contact_block(role, contact, 1)
    assert "Jane Smith" in block
    assert "VP Engineering" in block
    assert "linkedin.com/in/janesmith" in block
    assert "Likely hiring manager" in block
    assert "Hi Jane" in block
    assert "Contact 1" in block


def test_format_contact_block_no_linkedin_url():
    role = Role(company="Acme", title="VP", apply_url="")
    contact = Contact(name="Bob", title="Recruiter", company="Acme",
                      linkedin_url="", reason="", draft_message="Hi Bob...")
    block = _format_contact_block(role, contact, 2)
    assert "Bob" in block
    assert "linkedin.com/in/" not in block  # no profile link when URL is empty


def test_format_contact_block_missing_draft_shows_fallback():
    role = Role(company="Acme", title="VP", apply_url="")
    contact = Contact(name="Bob", title="Recruiter", company="Acme",
                      linkedin_url="", reason="", draft_message="")
    block = _format_contact_block(role, contact, 1)
    assert "message drafting failed" in block


# ── Contact model warm_path field ────────────────────────────────────────────

def test_contact_has_contact_type_field():
    c = Contact(name="Alice", title="Planner", company="Acme")
    assert c.contact_type == ""


def test_contact_warm_path_type_stored():
    c = Contact(name="Alice", title="Planner", company="Acme", contact_type="warm_path")
    assert c.contact_type == "warm_path"


def test_contact_hiring_manager_type_stored():
    c = Contact(name="Alice", title="VP", company="Acme", contact_type="hiring_manager")
    assert c.contact_type == "hiring_manager"


# ── _format_contact_block: confidence + search-hint surfacing ─────────────────

def test_format_block_low_confidence_shows_warning():
    contact = Contact(name="Sam", title="Recruiter", company="Acme",
                      contact_type="recruiter", confidence="low",
                      draft_message="Hi Sam...")
    block = _format_contact_block(Role(company="Acme", title="VP", apply_url=""), contact, 2)
    assert "Confidence: low" in block
    assert "Talent Acquisition" in block  # type label rendered


def test_format_block_high_confidence_no_warning():
    contact = Contact(name="Sarah", title="COO", company="Acme",
                      contact_type="hiring_manager", confidence="high",
                      linkedin_url="https://linkedin.com/in/sarah", draft_message="Hi")
    block = _format_contact_block(Role(company="Acme", title="VP", apply_url=""), contact, 1)
    assert "Confidence" not in block
    assert "Hiring manager" in block


def test_format_block_uses_search_hint_when_no_url():
    contact = Contact(name="Brandon", title="Head of Exec Recruiting", company="Acme",
                      contact_type="recruiter", confidence="medium",
                      linkedin_url="", search_hint="Brandon Miles Acme",
                      draft_message="Hi Brandon...")
    block = _format_contact_block(Role(company="Acme", title="VP", apply_url=""), contact, 1)
    assert "Brandon Miles Acme" in block
    assert "search LinkedIn" in block
    assert "linkedin.com/in/" not in block  # no fabricated profile link
