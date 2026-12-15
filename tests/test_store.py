"""Tests for persistence and 6-month dedup."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent.models import Role  # noqa: E402
from job_agent.store import Store  # noqa: E402


def _role(company="Acme", title="Principal Planner") -> Role:
    return Role(company=company, title=title, apply_url="https://acme.com/careers/1")


def test_record_and_list(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    role = _role()
    store.record_role(role, "applied")
    apps = store.list_applications()
    assert len(apps) == 1
    assert apps[0].company == "Acme"
    assert apps[0].status == "applied"


def test_fingerprint_is_url_independent():
    a = Role(company="Acme", title="Principal Planner", apply_url="https://a.com/1")
    b = Role(company="acme", title="principal planner", apply_url="https://a.com/2")
    assert a.fingerprint == b.fingerprint


def test_dedup_filters_recent(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    seen = _role()
    store.record_role(seen, "applied")
    fresh = _role(company="Globex")
    result = store.filter_new_roles([seen, fresh], months=6)
    assert [r.company for r in result] == ["Globex"]


# ── meta / rotation counter ────────────────────────────────────────────────

def test_meta_round_trips(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    assert store.get_meta("missing", "default") == "default"
    store.set_meta("k", "v1")
    assert store.get_meta("k") == "v1"
    store.set_meta("k", "v2")
    assert store.get_meta("k") == "v2"


def test_next_rotation_index_advances_each_call(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    seq = [store.next_rotation_index("angle_rotation", 3) for _ in range(7)]
    assert seq == [0, 1, 2, 0, 1, 2, 0]


def test_next_rotation_index_persists_across_store_instances(tmp_path):
    db = tmp_path / "db.sqlite3"
    Store(db).next_rotation_index("angle_rotation", 3)
    Store(db).next_rotation_index("angle_rotation", 3)
    assert Store(db).next_rotation_index("angle_rotation", 3) == 2


def test_dedup_catches_punctuation_repost(tmp_path):
    """A repost differing only in title punctuation must still dedupe."""
    store = Store(tmp_path / "db.sqlite3")
    store.record_role(_role(company="Globex", title="Director of Supply Chain, Growth/AI"),
                      "applied")
    repost = _role(company="Globex", title="Director of Supply Chain, Growth / AI")
    assert store.filter_new_roles([repost], months=6) == []


def test_dedup_allows_old(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    role = _role()
    store.record_role(role, "applied")
    # Backdate the record beyond the window.
    old = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
    with store._conn() as c:
        c.execute("UPDATE applications SET updated_at = ?", (old,))
    result = store.filter_new_roles([role], months=6)
    assert len(result) == 1  # old enough to resurface


# ── ATS posting id: dedup that survives a retitle ────────────────────────────
#
# In one run two roles the user had explicitly REJECTED came back as new
# issues because the employer edited the title: one appended a longer team
# name, the other appended a new supply chain. company+title identity gave
# each a brand-new fingerprint, so every recorded decision stopped applying.
# (Companies, titles and ids below are invented; the shapes are real.)

def _at(company, title, url):
    return Role(company=company, title=title, apply_url=url)


def test_ats_key_from_a_greenhouse_board_url():
    assert _at("acme", "x", "https://job-boards.greenhouse.io/acme/jobs/7000000101"
               ).ats_key == "gh:7000000101"


def test_ats_key_from_an_embedded_board_url():
    """The Initech shape — a company domain with ?gh_jid=."""
    assert _at("initech", "x",
               "https://www.initech.com/careers/position/8000012/?gh_jid=8000012"
               ).ats_key == "gh:8000012"


def test_board_and_embedded_urls_normalize_to_the_same_key():
    a = _at("initech", "Head of Supply Chain, Fleet Hub",
            "https://www.initech.com/careers/position/8000012/?gh_jid=8000012")
    b = _at("initech", "Head of Supply Chain, Fleet Hub - Telematics",
            "https://job-boards.greenhouse.io/initech/jobs/8000012")
    assert a.fingerprint != b.fingerprint      # the bug: different identities
    assert a.ats_key == b.ats_key == "gh:8000012"


def test_ats_key_for_lever_and_ashby():
    assert _at("duffco", "x", "https://jobs.lever.co/duffco/ABCDEF0123456789"
               ).ats_key == "lever:abcdef0123456789"
    assert _at("wonka", "x", "https://jobs.ashbyhq.com/wonka/abcdef0123456789"
               ).ats_key == "ashby:abcdef0123456789"


def test_ats_key_is_empty_when_not_derivable():
    assert _at("x", "y", "https://example.com/careers/some-role").ats_key == ""
    assert _at("x", "y", "").ats_key == ""


def test_a_retitled_posting_is_deduped(tmp_path):
    """The exact Acme case."""
    store = Store(tmp_path / "db.sqlite3")
    store.record_role(
        _at("acme", "Senior Director, Supply Chain Management (Developer Platforms)",
            "https://job-boards.greenhouse.io/acme/jobs/7000000101"), "rejected")
    retitled = _at("acme",
                   "Senior Director, Supply Chain Management (Developer Experience and Platforms)",
                   "https://job-boards.greenhouse.io/acme/jobs/7000000101")
    assert store.filter_new_roles([retitled], months=6) == []


def test_a_genuine_repost_at_a_new_url_is_still_caught_by_title(tmp_path):
    """The posting id must ADD to the title keys, never replace them."""
    store = Store(tmp_path / "db.sqlite3")
    store.record_role(_at("globex", "Director of Supply Chain",
                          "https://job-boards.greenhouse.io/globex/jobs/111"), "applied")
    repost = _at("globex", "Director of Supply Chain",
                 "https://job-boards.greenhouse.io/globex/jobs/999")
    assert store.filter_new_roles([repost], months=6) == []


def test_a_different_role_at_the_same_company_still_passes(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    store.record_role(_at("acme", "Senior Director, Supply Chain Management (Growth)",
                          "https://job-boards.greenhouse.io/acme/jobs/7000000606"),
                      "rejected")
    other = _at("acme", "VP, Risk Supply Chain",
                "https://job-boards.greenhouse.io/acme/jobs/7000000101")
    assert store.filter_new_roles([other], months=6) == [other]


def test_rows_written_before_the_column_existed_still_dedupe(tmp_path):
    """Backfill from apply_url: months of recorded decisions must count."""
    db = tmp_path / "db.sqlite3"
    store = Store(db)
    store.record_role(_at("acme", "Old Title",
                          "https://job-boards.greenhouse.io/acme/jobs/7000000101"),
                      "rejected")
    with store._conn() as c:                      # simulate the pre-migration row
        c.execute("UPDATE applications SET ats_key = ''")
    retitled = _at("acme", "Brand New Title",
                   "https://job-boards.greenhouse.io/acme/jobs/7000000101")
    assert Store(db).filter_new_roles([retitled], months=6) == []
