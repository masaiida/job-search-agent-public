"""Tests for feedback parsing + learnings (pure functions, no network)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent import feedback  # noqa: E402


def test_parse_applied():
    assert feedback.parse_decision(["Applied!"], "closed") == ("applied", "")


def test_parse_rejected_with_reason():
    d, reason = feedback.parse_decision(["Rejected — reason: comp too low"], "closed")
    assert d == "rejected"
    assert reason == "comp too low"


def test_parse_rejected_reason_variants():
    _, reason = feedback.parse_decision(["rejected, reason role scope"], "open")
    assert reason == "role scope"


def test_parse_closed_without_comment_is_dismissed():
    assert feedback.parse_decision([], "closed") == ("dismissed", "")


def test_parse_open_no_comment_is_undecided():
    assert feedback.parse_decision([], "open") == (None, "")


def test_extract_fingerprint():
    assert feedback.extract_fingerprint("text <!-- job-agent fp:abc123 -->") == "abc123"
    assert feedback.extract_fingerprint("no marker here") is None


def test_build_learnings_empty():
    assert feedback.build_learnings([], []) == ""


def test_build_learnings_includes_titles_and_reasons():
    text = feedback.build_learnings(
        ["GM, Marketplace @ Acme"],
        [("VP, Strategy @ Globex", "no budget ownership")],
    )
    assert "GM, Marketplace @ Acme" in text
    assert "VP, Strategy @ Globex" in text
    assert "no budget ownership" in text


# ── already-applied suppression ──────────────────────────────────────────────
#
# One run surfaced "Senior Director, Supply Chain Management (Platform) @ acme" at
# 99/100 while "Acme — Senior Director, Supply Chain Management
# (Remote US)" was the first line of the ALREADY APPLIED block in the very
# prompt that scored it. These pin the code-level check that replaces that
# prompt instruction.

def test_parses_the_profile_entry_shape():
    assert feedback.parse_applied_entry(
        "Acme — Senior Director, Supply Chain Management (Remote US)"
    ) == ("acme", "seniordirectorsupplychainmanagement")


def test_parses_plain_hyphen_and_en_dash_separators():
    for sep in ("-", "–", "—"):
        got = feedback.parse_applied_entry(f"Globex {sep} VP Supply Chain (Portland)")
        assert got == ("globex", "vpsupplychain"), sep


def test_unparseable_entries_are_skipped_not_crashed():
    assert feedback.parse_applied_entry("no separator here") is None
    assert feedback.parse_applied_entry("") is None
    assert feedback.applied_index(["junk", "Globex — VP Supply Chain"]) == [
        ("globex", "vpsupplychain", "Globex — VP Supply Chain")]


def test_exact_title_match_is_exact():
    idx = feedback.applied_index(["Acme — Senior Director, Supply Chain Management (Remote US)"])
    assert feedback.applied_match("acme", "Senior Director, Supply Chain Management", idx) == (
        "exact", "Acme — Senior Director, Supply Chain Management (Remote US)")


def test_a_specialty_suffixed_role_is_a_partial_not_an_exact():
    """Must NOT be silently dropped: the profile entry names no specialty, and
    Acme has two distinct Senior Director Planner roles (Platform, Growth). Flag
    it and let the user decide."""
    idx = feedback.applied_index(["Acme — Senior Director, Supply Chain Management (Remote US)"])
    kind, _ = feedback.applied_match("acme", "Senior Director, Supply Chain Management (Platform)", idx)
    assert kind == "partial"


def test_punctuation_and_case_do_not_defeat_the_match():
    idx = feedback.applied_index(["Sterling Cooper — Director of Supply Chain/Growth"])
    assert feedback.applied_match("sterlingcooper", "director of supply chain / growth", idx)[0] == "exact"


def test_a_different_company_never_matches():
    idx = feedback.applied_index(["Acme — Senior Director, Supply Chain Management"])
    assert feedback.applied_match("globex", "Senior Director, Supply Chain Management", idx) is None


def test_an_unrelated_title_at_the_same_company_never_matches():
    idx = feedback.applied_index(["Acme — Senior Director, Supply Chain Management"])
    assert feedback.applied_match("acme", "Head of Risk Operations", idx) is None


def test_empty_index_matches_nothing():
    assert feedback.applied_match("acme", "Senior Director", []) is None
