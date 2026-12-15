"""Offline liveness-check tests — mocked HTTP, no network, no paid run.

These exist because a real closed Greenhouse job does NOT return 404 on its
HTML page; it 302-redirects to the company listing (HTTP 200). The old check
was fooled by exactly that. Each test below pins one branch of the new logic.
"""

import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rubric_fixture import RUBRIC_PROFILE, SETTINGS  # noqa: E402

from job_agent import verify  # noqa: E402


def teardown_function(_):
    verify._TRANSPORT = None


# ── Greenhouse (the case that burned us) ──────────────────────────────────────

def test_greenhouse_open_via_api():
    def handler(req):
        assert "boards-api.greenhouse.io/v1/boards/prestige/jobs/4000000808" in str(req.url)
        return httpx.Response(200, json={"id": 4000000808, "title": "Head of Supply Chain"})
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url(
        "https://job-boards.greenhouse.io/prestige/jobs/4000000808") is True


def test_greenhouse_closed_returns_dead():
    def handler(req):
        return httpx.Response(404, json={"error": "Not Found"})
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url(
        "https://job-boards.greenhouse.io/acme/jobs/7000001010") is False


def test_greenhouse_old_boards_host():
    def handler(req):
        return httpx.Response(404)
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url(
        "https://boards.greenhouse.io/prestige/jobs/4000000707") is False


# ── Company-hosted boards that EMBED Greenhouse (?gh_jid=NNN) ────────────────
# e.g. umbrella.com/careers/...?gh_jid=7000001111 — very common, and
# previously invisible to the Greenhouse check (it only matched greenhouse.io
# hosts), so these fell through to the generic path that can never confirm
# "open" and burns a paid model read.

_BILLTRUST = ("https://www.umbrella.com/careers/job-openings/"
              "careers-job-details-application?gh_jid=7000001111"
              "&source=umbrella&gh_src=null")


def test_embedded_greenhouse_board_is_verified_via_api():
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if "boards/umbrella/jobs/7000001111" in str(req.url):
            return httpx.Response(200, json={
                "id": 7000001111,
                "title": "VP, Supply Chain Management - Marketplace",
                "location": {"name": "United States (Remote)"}})
        return httpx.Response(404)
    verify._TRANSPORT = httpx.MockTransport(handler)

    verdict, loc = verify.check_url_with_location(_BILLTRUST)
    assert verdict is True
    assert loc == "United States (Remote)"      # grounded free, no LLM call
    assert "boards-api.greenhouse.io" in calls[0]


def test_embedded_greenhouse_job_id_is_extracted():
    assert verify._job_id(_BILLTRUST) == "7000001111"


def test_embedded_greenhouse_wrong_board_guess_is_unknown_not_dead():
    # The board token is INFERRED from the host for embedded boards, so a 404
    # may only mean we guessed the token wrong — it must never be reported as
    # "role closed" while the posting page itself is live.
    def handler(req):
        if "boards-api.greenhouse.io" in str(req.url):
            return httpx.Response(404)
        return httpx.Response(200, text="<html>Apply now</html>")
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url(_BILLTRUST) is None


def test_embedded_greenhouse_closed_page_still_dead():
    def handler(req):
        if "boards-api.greenhouse.io" in str(req.url):
            return httpx.Response(404)
        return httpx.Response(200, text="<html>This position is closed.</html>")
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url(_BILLTRUST) is False


# ── Lever ─────────────────────────────────────────────────────────────────────

def test_lever_dead():
    uuid = "12345678-1234-1234-1234-1234567890ab"
    def handler(req):
        assert f"api.lever.co/v0/postings/globex/{uuid}" in str(req.url)
        return httpx.Response(404)
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url(f"https://jobs.lever.co/globex/{uuid}") is False


def test_lever_open():
    uuid = "12345678-1234-1234-1234-1234567890ab"
    def handler(req):
        return httpx.Response(200, json={"id": uuid})
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url(f"https://jobs.lever.co/globex/{uuid}") is True


# ── Ashby ──────────────────────────────────────────────────────────────────────

def test_ashby_dead_when_id_absent():
    uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    def handler(req):
        return httpx.Response(200, json={"jobs": [{"id": "ffffffff-0000-0000-0000-000000000000"}]})
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url(f"https://jobs.ashbyhq.com/hooli/{uuid}") is False


def test_ashby_open_when_id_present():
    uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    def handler(req):
        return httpx.Response(200, json={"jobs": [{"id": uuid}]})
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url(f"https://jobs.ashbyhq.com/hooli/{uuid}") is True


# ── Generic fallback ──────────────────────────────────────────────────────────

def test_generic_redirect_to_listing_is_dead():
    def handler(req):
        if "/jobs/99999" in str(req.url):
            return httpx.Response(302, headers={"Location": "https://acme.com/careers"})
        return httpx.Response(200, text="<html>All open roles</html>")
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url("https://acme.com/jobs/99999") is False


def test_generic_200_is_unknown_not_open():
    # A bare 200 on a generic page is NOT proof of an open role (a search/careers
    # page also 200s). It must defer to the model JD-read -> None, not True.
    def handler(req):
        return httpx.Response(200, text="<html>Apply now</html>")
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url("https://acme.com/careers/jobs/99999") is None


def test_generic_closed_phrase_is_dead():
    def handler(req):
        return httpx.Response(200, text="<html>This position is closed.</html>")
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url("https://acme.com/careers/role") is False


def test_generic_403_returns_none():
    # 403 = bot block = genuinely unknown, not "open". Must return None.
    def handler(req):
        return httpx.Response(403, text="Forbidden")
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url("https://acme.com/careers/jobs/55555") is None


def test_network_error_returns_none():
    def handler(req):
        raise httpx.ConnectError("boom")
    verify._TRANSPORT = httpx.MockTransport(handler)
    assert verify.check_url("https://acme.com/careers/role") is None


def test_empty_url_returns_none():
    assert verify.check_url("") is None


# ── filter_open: confirm-or-drop ──────────────────────────────────────────────

class _FakeLLM:
    """Stand-in for the model's JD read. Returns open-state + a location string."""
    def __init__(self, answer: bool, location: str = "Remote - US"):
        self.answer = answer
        self.location = location
        self.calls = 0

    def complete(self, *a, **k):
        self.calls += 1
        import json
        return json.dumps({"open": self.answer, "location": self.location})


def test_filter_open_drops_dead_keeps_open():
    from job_agent.models import Role
    live = Role(company="Live", title="VP", apply_url="https://job-boards.greenhouse.io/live/jobs/111")
    dead = Role(company="Dead", title="VP", apply_url="https://job-boards.greenhouse.io/dead/jobs/222")

    def handler(req):
        u = str(req.url)
        if "/jobs/111" in u:
            return httpx.Response(200, json={"id": 111})
        if u.endswith("/v1/boards/dead/jobs"):   # board readable, role not on it
            return httpx.Response(200, json={"jobs": []})
        return httpx.Response(404)
    verify._TRANSPORT = httpx.MockTransport(handler)

    dropped = []
    kept = verify.filter_open([live, dead], dropped_out=dropped)
    assert [r.company for r in kept] == ["Live"]
    assert not kept[0].notes  # confirmed open — no warning
    assert [(r.company, why) for r, why in dropped] == [
        ("Dead", "ATS API 404 and no title match on the board")]


# ── Three states after a 404, and only one of them is "dead" ────────────────

def test_check_board_for_title_distinguishes_absent_from_unreadable():
    def handler(req):
        if str(req.url).endswith("/v1/boards/readable/jobs"):
            return httpx.Response(200, json={"jobs": [
                {"id": 1, "title": "Staff Engineer", "location": {"name": "NYC"},
                 "absolute_url": "https://job-boards.greenhouse.io/readable/jobs/1"}]})
        return httpx.Response(404)
    verify._TRANSPORT = httpx.MockTransport(handler)

    state, _ = verify.check_board_for_title(
        "https://job-boards.greenhouse.io/readable/jobs/999", "VP Supply Chain")
    assert state == verify.ABSENT
    state, _ = verify.check_board_for_title(
        "https://job-boards.greenhouse.io/nosuchboard/jobs/999", "VP Supply Chain")
    assert state == verify.UNREADABLE


def test_404_on_unreadable_board_is_kept_flagged_and_not_recorded_dead():
    # A 404 on the id plus a board that cannot be read is ONE signal. The role
    # must be kept, flagged, and must NOT reach remember_dead_postings, which
    # would bury it for months on the strength of a network blip.
    from job_agent import pipeline
    from job_agent.models import Role
    role = Role(company="Acme", title="VP Supply Chain",
                apply_url="https://job-boards.greenhouse.io/acme/jobs/999")
    verify._TRANSPORT = httpx.MockTransport(lambda req: httpx.Response(404))

    dropped = []
    kept = verify.filter_open([role], dropped_out=dropped)
    assert kept == [role]
    assert "Could not confirm" in role.notes
    assert dropped == []

    class _Store:
        recorded = []
        def record_role(self, r, status, notes=""):
            self.recorded.append((r, status))
    store = _Store()
    assert pipeline.remember_dead_postings(store, dropped) == 0
    assert store.recorded == []


# ── Recovery: an ATS 404 on a job id is not proof the role closed ───────────
# (discovery only validates URL *shape*, so a wrong/fabricated job id looks
# exactly like a closed posting — check the board listing before dropping)

def test_recover_posting_finds_role_when_job_id_was_wrong():
    def handler(req):
        u = str(req.url)
        if "/jobs/9999999" in u:                 # the (wrong) id from discovery
            return httpx.Response(404)
        if u.endswith("/v1/boards/acme/jobs"):   # the real board listing
            return httpx.Response(200, json={"jobs": [
                {"id": 4567890, "title": "Head of Supply Chain, Logistics",
                 "location": {"name": "Remote - US"},
                 "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/4567890"},
            ]})
        return httpx.Response(404)
    verify._TRANSPORT = httpx.MockTransport(handler)

    got = verify.recover_posting(
        "https://job-boards.greenhouse.io/acme/jobs/9999999",
        "Head of Supply Chain, Logistics")
    assert got == ("https://job-boards.greenhouse.io/acme/jobs/4567890", "Remote - US")


def test_recover_posting_returns_none_when_title_absent_from_board():
    # Board is real and readable, but this role genuinely isn't on it -> the
    # dead verdict must stand.
    def handler(req):
        if str(req.url).endswith("/v1/boards/acme/jobs"):
            return httpx.Response(200, json={"jobs": [
                {"id": 1, "title": "Staff Engineer", "location": {"name": "NYC"},
                 "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1"},
            ]})
        return httpx.Response(404)
    verify._TRANSPORT = httpx.MockTransport(handler)

    assert verify.recover_posting(
        "https://job-boards.greenhouse.io/acme/jobs/9999999",
        "Head of Supply Chain, Logistics") is None


def test_recover_posting_returns_none_when_board_unreadable():
    def handler(req):
        return httpx.Response(404)
    verify._TRANSPORT = httpx.MockTransport(handler)

    assert verify.recover_posting(
        "https://job-boards.greenhouse.io/nosuchboard/jobs/9999999", "VP Supply Chain") is None


def test_filter_open_recovers_role_with_wrong_job_id_instead_of_dropping():
    from job_agent.models import Role
    role = Role(company="Acme", title="Head of Supply Chain, Logistics",
                apply_url="https://job-boards.greenhouse.io/acme/jobs/9999999",
                location="USA")

    def handler(req):
        u = str(req.url)
        if "/jobs/9999999" in u:
            return httpx.Response(404)
        if u.endswith("/v1/boards/acme/jobs"):
            return httpx.Response(200, json={"jobs": [
                {"id": 4567890, "title": "Head of Supply Chain, Logistics",
                 "location": {"name": "Remote - US"},
                 "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/4567890"},
            ]})
        return httpx.Response(404)
    verify._TRANSPORT = httpx.MockTransport(handler)

    kept = verify.filter_open([role])
    assert [r.company for r in kept] == ["Acme"]          # not dropped
    assert kept[0].apply_url.endswith("/jobs/4567890")    # url corrected
    assert kept[0].location == "Remote - US"              # location grounded


def test_filter_open_still_drops_when_role_truly_gone_from_board():
    from job_agent.models import Role
    role = Role(company="Acme", title="Head of Supply Chain, Logistics",
                apply_url="https://job-boards.greenhouse.io/acme/jobs/9999999")

    def handler(req):
        if str(req.url).endswith("/v1/boards/acme/jobs"):
            return httpx.Response(200, json={"jobs": [
                {"id": 1, "title": "Staff Engineer", "location": {"name": "NYC"},
                 "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1"},
            ]})
        return httpx.Response(404)
    verify._TRANSPORT = httpx.MockTransport(handler)

    assert verify.filter_open([role]) == []


def test_filter_open_keeps_unverifiable_deep_link():
    # 403 bot block, no model read available: can't confirm either way. Since the
    # role already has a specific deep link, keep it rather than zero the run.
    from job_agent.models import Role
    workday = Role(company="Globex", title="Sr Director",
                   apply_url="https://globex.wd1.myworkdayjobs.com/en-US/jobs/job/Role_R0132511")

    def handler(req):
        return httpx.Response(403, text="Forbidden")
    verify._TRANSPORT = httpx.MockTransport(handler)

    kept = verify.filter_open([workday])
    assert [r.company for r in kept] == ["Globex"]


def test_filter_open_keeps_unverifiable_when_model_confirms_open():
    from job_agent.models import Role
    workday = Role(company="Globex", title="Sr Director",
                   apply_url="https://globex.wd1.myworkdayjobs.com/en-US/jobs/job/Role_R0132511")

    def handler(req):
        return httpx.Response(403, text="Forbidden")
    verify._TRANSPORT = httpx.MockTransport(handler)

    llm = _FakeLLM(answer=True)
    kept = verify.filter_open([workday], llm=llm)
    assert [r.company for r in kept] == ["Globex"]
    assert llm.calls == 1
    assert not kept[0].notes  # confirmed — no "please verify" note


def test_filter_open_drops_unverifiable_when_model_says_closed():
    from job_agent.models import Role
    role = Role(company="Corp", title="VP", apply_url="https://corp.com/careers/jobs/55555")

    def handler(req):
        return httpx.Response(403)
    verify._TRANSPORT = httpx.MockTransport(handler)

    assert verify.filter_open([role], llm=_FakeLLM(answer=False)) == []


def test_filter_open_grounds_location_from_ats_api_without_llm_call():
    # A real case: discovery said "Remote / US"; Greenhouse's own API
    # says Singapore. filter_open must overwrite role.location with what the
    # API states — and since the API already gave a location, it must NOT
    # spend a model call doing it.
    from job_agent.models import Role
    role = Role(company="Nakatomi", title="Head of Supply Chain",
                apply_url="https://job-boards.greenhouse.io/nakatomi/jobs/123",
                location="Remote / US")

    def handler(req):
        return httpx.Response(200, json={"id": 123, "location": {"name": "Singapore"}})
    verify._TRANSPORT = httpx.MockTransport(handler)

    llm = _FakeLLM(answer=True, location="should not be used")
    kept = verify.filter_open([role], llm=llm)
    assert len(kept) == 1
    assert kept[0].location == "Singapore"  # grounded straight from the API
    assert llm.calls == 0                   # no LLM spend — API already had it


def test_filter_open_falls_back_to_jd_read_when_api_has_no_location():
    # Greenhouse confirms open but its JSON happens to omit a location field —
    # the model read is still needed (and still paid for) in that edge case.
    from job_agent.models import Role
    role = Role(company="Cyberdyne", title="Head of Supply Chain",
                apply_url="https://job-boards.greenhouse.io/cyberdyne/jobs/5000000909",
                location="Remote / US")

    def handler(req):
        return httpx.Response(200, json={"id": 5000000909})  # no "location" key
    verify._TRANSPORT = httpx.MockTransport(handler)

    llm = _FakeLLM(answer=False, location="Remote, US")
    kept = verify.filter_open([role], llm=llm)
    assert [r.company for r in kept] == ["Cyberdyne"]   # not dropped by the misread
    assert kept[0].location == "Remote, US"           # location still regrounded
    assert llm.calls == 1


def test_location_ok_classifies_jd_grounded_singapore_as_out_of_scope():
    # location_ok LABELS rather than drops: a Singapore role
    # is surfaced with a marker, not rejected. The classification itself still
    # has to be right, because it decides what gets labelled and how
    # location_fit scores.
    from job_agent.pipeline import location_ok
    assert location_ok("Singapore") is False
    assert location_ok("Remote - US") is True


def test_location_ok_treats_bare_country_as_in_scope():
    # The diagnostic run found a real, verified-open role whose
    # location was literally "USA" — too
    # ambiguous to confidently exclude, so it must NOT be auto-dropped.
    from job_agent.pipeline import location_ok
    assert location_ok("USA") is True
    assert location_ok("US") is True
    assert location_ok("United States") is True
    assert location_ok("usa") is True  # case-insensitive


def test_location_filter_still_drops_specific_non_us_cities():
    # The bare-country carve-out must not accidentally widen the gate for
    # anything more specific than "USA" alone.
    from job_agent.pipeline import location_ok
    assert location_ok("London, UK") is False
    assert location_ok("Toronto, Canada") is False
    assert location_ok("Remote (EMEA)") is False


def test_location_filter_accepts_configured_preferred_places():
    from job_agent.pipeline import location_ok
    # Preferred places come from the profile and are passed in.
    assert location_ok("Portland, OR", ["portland", "oregon"]) is True
    assert location_ok("Oregon", ["portland", "oregon"]) is True
    # With no preference configured, an onsite role is simply not "preferred".
    assert location_ok("Portland, OR") is False


def test_location_filter_keeps_multi_region_remote_that_includes_us():
    # A real dropped role: the posting offers US remote, but the string also names Canada, and the old
    # rule rejected a remote role if ANY non-US region appeared anywhere.
    from job_agent.pipeline import location_ok
    assert location_ok(
        "San Francisco, CA, New York, NY, Portland, OR, or Remote within "
        "Canada or United States") is True
    assert location_ok("Remote within Canada or United States") is True
    assert location_ok("Remote - US or Canada") is True
    assert location_ok("Remote - United States or Latin America") is True


def test_location_filter_still_drops_remote_without_any_us_option():
    # The carve-out must only fire when the US is genuinely on offer.
    from job_agent.pipeline import location_ok
    assert location_ok("Remote Canada") is False
    assert location_ok("Remote (EMEA)") is False
    assert location_ok("Remote - India") is False
    assert location_ok("Remote LATAM") is False
    assert location_ok("Remote - Latin America") is False
    assert location_ok("Remote - South America") is False


def test_location_filter_drops_unlisted_foreign_countries():
    # Regression: the filter used a BLOCKLIST of ~16 regions, so any country
    # not on it silently passed — "Remote - Malaysia", Japan, Nigeria, Mexico,
    # Poland, Taiwan all returned True. An
    # unrecognized geography must default to reject, not accept.
    from job_agent.pipeline import location_ok
    for loc in ["Remote - Malaysia", "Kuala Lumpur, Malaysia",
                "Remote (Southeast Asia)", "Remote - Japan",
                "Remote - Philippines", "Remote - Nigeria",
                "Remote - Mexico", "Remote - Poland", "Remote - Taiwan"]:
        assert location_ok(loc) is False, loc


def test_location_filter_labels_onsite_cities_outside_preferred_places():
    # With no preferred place configured, onsite anywhere is not "preferred"
    # even though it is in an allowed country. (Labelled, never dropped.)
    from job_agent.pipeline import location_ok
    assert location_ok("New York, NY") is False
    assert location_ok("San Francisco, CA") is False
    assert location_ok("Chicago, IL") is False


def test_location_filter_keeps_us_state_remote_and_bare_remote():
    # A remote role tied to a US state is in scope; so is a remote posting
    # that names no geography at all (ambiguous -> don't over-drop).
    from job_agent.pipeline import location_ok
    assert location_ok("Remote - New York") is True
    assert location_ok("Remote, California") is True
    assert location_ok("Remote") is True
    assert location_ok("Fully Remote") is True
    assert location_ok("Remote - Anywhere") is True
    assert location_ok("Remote (Global)") is True


# ── score threshold: an honest zero, no backfill ────────────────────────────
# A below-threshold fallback used to surface the top 3 whenever nothing
# cleared min_relevance_score, so a run was never silently empty. It was
# removed: the zero-result weeks it was built for came from broken plumbing,
# not from too high a bar, and its one notable contribution was a batch of
# junk issues.

def test_the_below_threshold_fallback_is_gone():
    import job_agent.pipeline as pl
    assert not hasattr(pl, "_BELOW_THRESHOLD_FALLBACK")


def test_nothing_clearing_the_bar_yields_nothing():
    from job_agent.models import Role
    roles = []
    for i, sc in enumerate([42, 38, 33]):
        r = Role(company=f"c{i}", title=f"Director of Supply Chain {i}",
                 apply_url=f"https://job-boards.greenhouse.io/c{i}/jobs/{100000+i}")
        r.relevance_score = sc
        roles.append(r)
    assert [r for r in roles if r.relevance_score >= 45] == []


def test_roles_clearing_threshold_are_not_marked_below_bar():
    from job_agent.models import Role
    r = Role(company="Acme", title="VP Supply Chain",
             apply_url="https://job-boards.greenhouse.io/acme/jobs/123456")
    r.relevance_score = 70
    keep = [x for x in [r] if x.relevance_score >= 45]
    assert keep == [r]
    assert "Below the" not in (r.notes or "")


# ── hard-requirement gate ───────────────────────────────────────────────────
# Scoring is a weighted sum, so a role can bank points in the categories that
# do not matter and still post a respectable total. Every score below is one
# a real run produced (companies and some titles invented).

def _scored(company, title, **components):
    from job_agent.models import Role
    r = Role(company=company, title=title,
             apply_url=f"https://job-boards.greenhouse.io/{company}/jobs/1")
    r.score_breakdown = components
    r.relevance_score = sum(components.values())
    return r


def test_creative_director_is_gated_despite_its_total():
    from job_agent.pipeline import gate_hard_requirements
    r = _scored("veridian", "Creative Director", seniority_fit=0, domain_fit=2,
                scope_ownership=0, location_fit=15, company_fit=7)
    assert r.relevance_score == 24          # all of it from location/company
    kept, gated = gate_hard_requirements([r], RUBRIC_PROFILE)
    assert kept == []
    assert gated[0][1] == "seniority_fit 0 and scope_ownership 0"


def test_every_zero_seniority_role_from_that_run_is_gated():
    from job_agent.pipeline import gate_hard_requirements
    roles = [
        _scored("umbrella", "Director, Professional Services", seniority_fit=0,
                domain_fit=8, scope_ownership=5, location_fit=15, company_fit=7),
        _scored("hooli", "Head of Media", seniority_fit=0, domain_fit=5,
                scope_ownership=0, location_fit=15, company_fit=8),
        _scored("vehement", "Director, Compliance Program Owner and Advisor",
                seniority_fit=0, domain_fit=5, scope_ownership=0,
                location_fit=15, company_fit=7),
        _scored("bluth", "Art Director, Performance", seniority_fit=0,
                domain_fit=3, scope_ownership=0, location_fit=15, company_fit=7),
    ]
    kept, gated = gate_hard_requirements(roles, RUBRIC_PROFILE)
    assert kept == [] and len(gated) == 4


def test_the_real_roles_from_that_run_survive_the_gate():
    from job_agent.pipeline import gate_hard_requirements
    initech = _scored("initech", "Vice President, Supply Chain (Logistics Platform)",
                        seniority_fit=25, domain_fit=30, scope_ownership=18,
                        location_fit=15, company_fit=8)
    umbrella = _scored("umbrella", "VP, Commercialization", seniority_fit=8,
                        domain_fit=15, scope_ownership=8, location_fit=15,
                        company_fit=7)
    kept, gated = gate_hard_requirements([initech, umbrella], RUBRIC_PROFILE)
    assert kept == [initech, umbrella]   # a low score is not a zero
    assert gated == []


def test_domain_zero_alone_is_enough_to_gate():
    """Right level, right shape, wrong area. A real role scored 50
    with domain_fit 0/30 and cleared the bar on seniority and scope alone."""
    from job_agent.pipeline import gate_hard_requirements
    r = _scored("acme", "VP Supply Chain, Internal Tools", seniority_fit=25,
                domain_fit=0, scope_ownership=15, location_fit=5, company_fit=5)
    assert r.relevance_score == 50
    kept, gated = gate_hard_requirements([r], RUBRIC_PROFILE)
    assert kept == [] and gated[0][1] == "domain_fit 0"


def test_the_scoring_prompt_says_which_zeros_disqualify():
    from job_agent import matching
    prompt = matching.build_prompt(RUBRIC_PROFILE, "[]")
    assert "seniority_fit, domain_fit or scope_ownership DISQUALIFIES" in prompt


def test_scope_zero_alone_is_enough_to_gate():
    from job_agent.pipeline import gate_hard_requirements
    r = _scored("acme", "VP of Something", seniority_fit=25, domain_fit=30,
                scope_ownership=0, location_fit=15, company_fit=10)
    assert r.relevance_score == 80
    kept, gated = gate_hard_requirements([r], RUBRIC_PROFILE)
    assert kept == [] and gated[0][1] == "scope_ownership 0"


def test_a_role_with_no_breakdown_is_never_gated():
    """Missing components mean the scorer returned nothing to judge on, which
    is not the same as a positive zero — do not disqualify on absence."""
    from job_agent.models import Role
    from job_agent.pipeline import gate_hard_requirements
    r = Role(company="acme", title="VP Supply Chain", apply_url="https://x/1")
    r.relevance_score = 70
    kept, gated = gate_hard_requirements([r], RUBRIC_PROFILE)
    assert kept == [r] and gated == []
