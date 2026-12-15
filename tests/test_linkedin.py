"""Tests for linkedin.py contact-finding and message-drafting logic — no real LLM calls."""

import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent.linkedin import (
    find_contacts,
    draft_message,
    _run_find,
    _DRAFT_BY_TYPE,
)
from job_agent.models import Contact, Role


def _json_llm(router) -> MagicMock:
    """Fake LLM. `router` maps a prompt-substring → JSON string returned by complete()."""
    import json
    llm = MagicMock()

    def complete(prompt, **kwargs):
        for needle, payload in router.items():
            if needle in prompt:
                return payload
        return "null"

    llm.complete.side_effect = complete
    llm.extract_json.side_effect = lambda raw: json.loads(raw)
    return llm


ROLE = Role(
    company="Acme",
    title="VP Supply Chain, Logistics",
    apply_url="https://acme.com/jobs/123",
)

WARM_PATH = {
    "former_employers": ["Globex", "Initech"],
    "schools": ["Springfield University", "Shelbyville College"],
}

HM = '{"name":"Sarah Lee","title":"COO","linkedin_url":"https://linkedin.com/in/sarahlee","reason":"Owns supply chain; confirmed current via recent post","confidence":"high","search_hint":""}'
TA = '{"name":"Brandon Miles","title":"Head of Executive Recruiting","linkedin_url":"","reason":"Senior TA leader; profile URL not confirmed","confidence":"medium","search_hint":"Brandon Miles Head of Executive Recruiting Acme"}'
WP = '{"name":"Alex Rivera","title":"Director, Logistics","linkedin_url":"https://linkedin.com/in/alexrivera","reason":"Ex-Globex Developer Platform, now at Acme in logistics","confidence":"high","search_hint":""}'


# ── find_contacts: parallel per-slot ──────────────────────────────────────────

def test_find_contacts_returns_three_slots_in_priority_order():
    llm = _json_llm({
        "hiring manager": HM,
        "Talent Acquisition contact": TA,
        "shares a genuine background": WP,
    })
    contacts = find_contacts(llm, ROLE, warm_path=WARM_PATH)
    assert [c.contact_type for c in contacts] == ["hiring_manager", "recruiter", "warm_path"]
    assert llm.complete.call_count == 3  # one focused call per slot


def test_find_contacts_runs_each_slot_with_web():
    llm = _json_llm({"hiring manager": HM, "Talent Acquisition contact": TA,
                     "shares a genuine background": WP})
    find_contacts(llm, ROLE, warm_path=WARM_PATH)
    assert all(kw.get("use_web") for _, kw in llm.complete.call_args_list)


def test_find_contacts_skips_null_slots():
    llm = _json_llm({"hiring manager": HM, "Talent Acquisition contact": "null",
                     "shares a genuine background": "null"})
    contacts = find_contacts(llm, ROLE, warm_path=WARM_PATH)
    assert [c.contact_type for c in contacts] == ["hiring_manager"]


def test_find_contacts_warm_prompt_includes_signals():
    llm = _json_llm({})  # everything returns null; we only inspect prompts
    find_contacts(llm, ROLE, warm_path=WARM_PATH)
    warm_prompt = next(
        c.args[0] for c in llm.complete.call_args_list
        if "shares a genuine background" in c.args[0]
    )
    assert "Globex" in warm_prompt and "Initech" in warm_prompt
    assert "Springfield University" in warm_prompt


def test_find_contacts_currency_year_in_prompt():
    llm = _json_llm({})
    find_contacts(llm, ROLE, warm_path=WARM_PATH, year=2026)
    assert all("2026" in c.args[0] for c in llm.complete.call_args_list)


# ── _run_find: parsing + verification fields ──────────────────────────────────

def test_run_find_parses_confidence_and_hint():
    llm = _json_llm({"x": TA})
    c = _run_find(llm, "x", "recruiter", "Acme")
    assert c.name == "Brandon Miles"
    assert c.confidence == "medium"
    assert c.linkedin_url == ""
    assert c.search_hint.startswith("Brandon Miles")


def test_run_find_null_returns_none():
    llm = _json_llm({"x": "null"})
    assert _run_find(llm, "x", "hiring_manager", "Acme") is None


def test_run_find_bad_json_returns_none():
    llm = MagicMock()
    llm.complete.return_value = "no json here"
    llm.extract_json.side_effect = ValueError("no json")
    assert _run_find(llm, "x", "hiring_manager", "Acme") is None


# ── draft_message: recipient-aware, gold-standard ─────────────────────────────

def test_draft_uses_recipient_specific_template():
    contact = Contact(name="Sarah", title="COO", company="Acme",
                      contact_type="hiring_manager")
    llm = MagicMock()
    llm.complete.return_value = "Hi Sarah..."
    draft_message(llm, ROLE, contact)
    prompt = llm.complete.call_args.args[0]
    assert "HIRING MANAGER" in prompt
    assert "RECRUITER" not in prompt.split("HIRING MANAGER")[0]


def test_draft_warm_path_includes_shared_background():
    contact = Contact(name="Alex", title="Director", company="Acme",
                      reason="Ex-Globex Developer Platform", contact_type="warm_path")
    llm = MagicMock()
    llm.complete.return_value = "Hi Alex..."
    draft_message(llm, ROLE, contact)
    prompt = llm.complete.call_args.args[0]
    assert "WARM-PATH" in prompt
    assert "Ex-Globex Developer Platform" in prompt


def test_draft_embeds_the_users_own_example_and_bans_filler():
    contact = Contact(name="Sarah", title="Recruiter", company="Acme",
                      contact_type="recruiter")
    llm = MagicMock()
    llm.settings.profile = {"outreach": {"example_message": "Hi Sam, quick one."}}
    llm.complete.return_value = "msg"
    draft_message(llm, ROLE, contact)
    prompt = llm.complete.call_args.args[0]
    assert "Hi Sam, quick one." in prompt
    assert "BANNED filler" in prompt
    assert "wanted to reach out directly" in prompt  # the banned phrase is listed


def test_draft_stores_on_contact():
    contact = Contact(name="Bob", title="Recruiter", company="Acme",
                      contact_type="recruiter")
    llm = MagicMock()
    llm.complete.return_value = "  Hi Bob...  "
    msg = draft_message(llm, ROLE, contact)
    assert msg == "Hi Bob..."
    assert contact.draft_message == "Hi Bob..."


def test_draft_unknown_type_falls_back_to_hiring_manager():
    assert _DRAFT_BY_TYPE.get("nonexistent") is None  # documents the .get fallback
    contact = Contact(name="X", title="Y", company="Acme", contact_type="")
    llm = MagicMock()
    llm.complete.return_value = "msg"
    draft_message(llm, ROLE, contact)
    assert "HIRING MANAGER" in llm.complete.call_args.args[0]


def test_no_example_message_means_no_borrowed_voice():
    contact = Contact(name="Sarah", title="Recruiter", company="Acme",
                      contact_type="recruiter")
    llm = MagicMock()
    llm.settings.profile = {}
    llm.complete.return_value = "msg"
    draft_message(llm, ROLE, contact)
    prompt = llm.complete.call_args.args[0]
    assert "example of the applicant's own voice" not in prompt
    assert "BANNED filler" in prompt
