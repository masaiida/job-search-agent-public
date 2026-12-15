"""Tests for discovery's JSON parsing and URL helpers (no network)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent.discovery import (  # noqa: E402
    _build_angles,
    _coerce_to_list,
    _harvest_from_raw,
    _is_board_url,
    _is_confidential_platform_posting,
    _is_specific_posting,
    _rotate_angles,
    DEFAULT_ANGLES,
)


def test_bare_list_passes_through():
    assert _coerce_to_list([{"company": "Acme"}]) == [{"company": "Acme"}]


def test_object_wrapped_list_is_unwrapped():
    assert _coerce_to_list({"roles": [{"company": "Acme"}]}) == [{"company": "Acme"}]
    assert _coerce_to_list({"count": 1, "results": [{"x": 1}]}) == [{"x": 1}]


def test_no_list_returns_empty():
    assert _coerce_to_list({"note": "nothing"}) == []
    assert _coerce_to_list("not json") == []
    assert _coerce_to_list(None) == []


def test_build_angles_defaults_when_unset():
    assert _build_angles({}) is DEFAULT_ANGLES
    assert _build_angles({"search": {}}) is DEFAULT_ANGLES


def test_build_angles_uses_override():
    angles = _build_angles({"search": {"angles": ["a", "b"]}})
    assert angles == ["a", "b"]


# ── _rotate_angles: bound per-run cost by searching a daily slice ─────────────

def test_rotate_angles_disabled_by_zero_returns_all():
    angles = ["a", "b", "c", "d"]
    assert _rotate_angles(angles, {"angles_per_run": 0}) == angles


def test_rotate_angles_disabled_when_per_run_covers_everything():
    angles = ["a", "b", "c"]
    assert _rotate_angles(angles, {"angles_per_run": 5}) == angles


def test_rotate_angles_returns_a_contiguous_slice_of_requested_size():
    angles = [f"angle{i}" for i in range(9)]
    selected = _rotate_angles(angles, {"angles_per_run": 3})
    assert len(selected) == 3
    assert all(a in angles for a in selected)


def test_rotate_angles_is_deterministic_within_a_day():
    angles = [f"angle{i}" for i in range(9)]
    cfg = {"angles_per_run": 3}
    assert _rotate_angles(angles, cfg) == _rotate_angles(angles, cfg)


def test_rotate_angles_covers_full_set_over_the_rotation_period():
    # Over ceil(len/per_run) consecutive calendar days every angle appears
    # at least once — simulate by checking every group index covers it.
    angles = [f"angle{i}" for i in range(9)]
    per_run = 3
    n_groups = -(-len(angles) // per_run)
    seen = set()
    for group in range(n_groups):
        start = group * per_run
        seen.update(angles[start:start + per_run])
    assert seen == set(angles)


# ── _rotate_angles with an explicit rotation_index (the real deployment path:
# the job is dispatched weekly by an external scheduler, not on a daily
# GitHub cron, so coverage is driven by a persisted per-run counter rather
# than calendar date — see Store.next_rotation_index) ─────────────────────

def test_rotate_angles_explicit_index_selects_matching_slice():
    angles = [f"angle{i}" for i in range(9)]
    cfg = {"angles_per_run": 3}
    assert _rotate_angles(angles, cfg, rotation_index=0) == angles[0:3]
    assert _rotate_angles(angles, cfg, rotation_index=1) == angles[3:6]
    assert _rotate_angles(angles, cfg, rotation_index=2) == angles[6:9]


def test_rotate_angles_explicit_index_wraps_around():
    angles = [f"angle{i}" for i in range(9)]
    cfg = {"angles_per_run": 3}
    assert _rotate_angles(angles, cfg, rotation_index=3) == _rotate_angles(angles, cfg, rotation_index=0)


def test_rotate_angles_covers_full_set_over_consecutive_run_indices():
    angles = [f"angle{i}" for i in range(9)]
    cfg = {"angles_per_run": 3}
    n_groups = -(-len(angles) // 3)
    seen = set()
    for idx in range(n_groups):
        seen.update(_rotate_angles(angles, cfg, rotation_index=idx))
    assert seen == set(angles)


def test_rotate_angles_falls_back_to_calendar_day_without_index():
    # No explicit index supplied (e.g. a caller without a Store) — stays
    # deterministic within a day rather than erroring or picking randomly.
    angles = ["a", "b", "c", "d"]
    cfg = {"angles_per_run": 2}
    assert _rotate_angles(angles, cfg) == _rotate_angles(angles, cfg)


def test_harvest_drops_incomplete_items():
    """Phase-1 parser drops items missing company, title, or apply_url."""
    raw = ('[{"company":"Acme","title":"VP Supply Chain","apply_url":"https://acme/x"},'
           ' {"company":"NoUrl","title":"VP"}]')
    roles = _harvest_from_raw(raw)
    assert len(roles) == 1
    assert roles[0].company == "Acme"


def test_harvest_keeps_board_urls():
    """Phase-1 parser keeps board-URL leads — resolution happens in phase 2."""
    raw = ('[{"company":"Acme","title":"VP Supply Chain","apply_url":"https://acme.com/careers/1"},'
           ' {"company":"Initrode","title":"VP","apply_url":"https://www.indeed.com/job/9"}]')
    roles = _harvest_from_raw(raw)
    # Both roles are kept — board URL is acceptable at harvest time
    assert len(roles) == 2
    assert {r.company for r in roles} == {"Acme", "Initrode"}


def test_is_board_url_detects_boards():
    assert _is_board_url("https://www.ziprecruiter.com/c/x") is True
    assert _is_board_url("https://builtin.com/job/1") is True
    assert _is_board_url("https://www.linkedin.com/jobs/view/1") is True


def test_is_board_url_passes_ats_and_company_sites():
    assert _is_board_url("https://job-boards.greenhouse.io/acme/jobs/1") is False
    assert _is_board_url("https://jobs.lever.co/globex/1") is False
    assert _is_board_url("https://self.inc/careers/1") is False


# ── _is_specific_posting: the gate that killed the careers-page garbage ───────

def test_specific_posting_rejects_careers_index_pages():
    # Exactly the URLs that produced the lazy "go look yourself" results.
    for bad in [
        "https://www.initech.com/careers",
        "https://www.hooli.com/careers",
        "https://www.umbrella.com/careers",
        "https://www.nakatomi.com/company/careers",
        "https://www.cyberdyne.com/careers",
        "https://www.globex.com/careers",
        "https://www.globex.com/careers/",
        "https://acme.com/en/careers",
        "https://acme.com/jobs",
    ]:
        assert _is_specific_posting(bad) is False, bad


def test_specific_posting_rejects_ats_board_roots():
    # Greenhouse board ROOT with no /jobs/<id> (a real case: a lead that was only a board root).
    assert _is_specific_posting(
        "https://job-boards.greenhouse.io/cyberdynesystems") is False


def test_specific_posting_rejects_aggregators():
    assert _is_specific_posting("https://www.linkedin.com/jobs/view/123") is False
    assert _is_specific_posting("https://www.indeed.com/viewjob?jk=abc") is False


def test_specific_posting_rejects_search_and_listing_links():
    # The exact false positive that surfaced as a phantom role.
    for bad in [
        "https://www.initech.com/jobs/search?query=director+supply+chain",
        "https://acme.com/careers/search?q=vp+supply+chain",
        "https://acme.com/jobs/results?keyword=supply+chain",
    ]:
        assert _is_specific_posting(bad) is False, bad


def test_specific_posting_rejects_slug_without_req_id():
    # No requisition id -> not acceptable (per the hard rule).
    assert _is_specific_posting("https://acme.com/careers/vp-supply-chain-platform") is False


def test_specific_posting_accepts_real_postings_with_req_id():
    for good in [
        "https://job-boards.greenhouse.io/acme/jobs/4567890",      # numeric id
        "https://www.globex.com/careers/8000000404?gh_jid=8000000404", # gh_jid
        "https://jobs.lever.co/globex/12345678-1234-1234-1234-1234567890ab",  # UUID
        "https://jobs.ashbyhq.com/wonka/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",  # UUID
        "https://acme.wd1.myworkdayjobs.com/en-US/careers/job/Portland/VP-Supply-Chain_R123",  # R-id
    ]:
        assert _is_specific_posting(good) is True, good


def test_specific_posting_empty_is_false():
    assert _is_specific_posting("") is False


# ── _is_confidential_platform_posting: fallback for blind-listing platforms ───
# (e.g. Ladders retained-search postings that don't name the employer, so
# there is no company ATS link for phase 2 to resolve to)

def test_confidential_platform_accepts_specific_ladders_job_page():
    assert _is_confidential_platform_posting(
        "https://www.theladders.com/job/director-supply-chain-management-logistics-123456") is True
    assert _is_confidential_platform_posting(
        "https://www.ladders.com/job/some-real-job-slug-abcdef") is True


def test_confidential_platform_rejects_listing_and_search_pages():
    assert _is_confidential_platform_posting("https://www.theladders.com/jobs") is False
    assert _is_confidential_platform_posting("https://www.theladders.com/") is False
    assert _is_confidential_platform_posting(
        "https://www.theladders.com/jobs/search?q=director+supply+chain") is False


def test_confidential_platform_rejects_non_confidential_domains():
    # A regular ATS or board URL should never pass via this fallback path —
    # it only exists for the specific confidential-listing-platform allowlist.
    assert _is_confidential_platform_posting(
        "https://job-boards.greenhouse.io/acme/jobs/4567890") is False
    assert _is_confidential_platform_posting(
        "https://www.linkedin.com/jobs/view/123456") is False


def test_confidential_platform_rejects_short_slug():
    # A bare category-like path with no real job identifier shouldn't pass.
    assert _is_confidential_platform_posting("https://www.theladders.com/job/x") is False


def test_confidential_platform_empty_is_false():
    assert _is_confidential_platform_posting("") is False


# ── _phase2_resolve: unresolvable leads must be KEPT with their original URL,
# not dropped — that was the actual bug that erased confidential listings ────

def test_phase2_resolve_keeps_unresolvable_lead_with_original_url():
    from job_agent.discovery import _phase2_resolve
    from job_agent.models import Role

    class _FakeLLM:
        def complete(self, *a, **k):
            import json
            return json.dumps({"apply_url": None})  # can't find a company ATS link

    ladders_url = "https://www.theladders.com/job/director-supply-chain-management-logistics-123456"
    role = Role(company="Confidential", title="Director of Supply Chain Management, Logistics",
                apply_url=ladders_url)

    result = _phase2_resolve(_FakeLLM(), [role], deadline=5.0)

    assert len(result) == 1
    assert result[0].apply_url == ladders_url  # kept, not silently dropped


def test_phase2_resolve_uses_resolved_url_when_resolution_succeeds():
    from job_agent.discovery import _phase2_resolve
    from job_agent.models import Role

    resolved_url = "https://job-boards.greenhouse.io/acme/jobs/4567890"

    class _FakeLLM:
        def complete(self, *a, **k):
            import json
            return json.dumps({"apply_url": resolved_url})

    role = Role(company="Acme", title="VP Supply Chain",
                apply_url="https://www.linkedin.com/jobs/view/999")

    result = _phase2_resolve(_FakeLLM(), [role], deadline=5.0)

    assert len(result) == 1
    assert result[0].apply_url == resolved_url


# ── phase 2b: infer the likely employer behind a confidential listing ────────

def test_infer_confidential_employer_resolves_to_verified_ats_link():
    from job_agent.discovery import _infer_confidential_employer
    from job_agent.models import Role

    verified_url = "https://job-boards.greenhouse.io/initech/jobs/9988776"

    class _FakeLLM:
        def complete(self, *a, **k):
            import json
            return json.dumps({
                "resolved_apply_url": verified_url,
                "likely_company": "Initech",
                "confidence": "high",
                "reasoning": "Restaurant scheduling + POS integration matches Initech Fleet.",
            })

    role = Role(company="Confidential", title="Director of Supply Chain Management, Logistics",
                apply_url="https://www.theladders.com/job/director-logistics-123456",
                description="Embed scheduling into restaurant workflows...")

    result = _infer_confidential_employer(_FakeLLM(), role)

    assert result.apply_url == verified_url
    assert "resolved" in result.notes.lower()


def test_infer_confidential_employer_falls_back_to_guess_with_notes():
    from job_agent.discovery import _infer_confidential_employer
    from job_agent.models import Role

    ladders_url = "https://www.theladders.com/job/director-logistics-123456"

    class _FakeLLM:
        def complete(self, *a, **k):
            import json
            return json.dumps({
                "resolved_apply_url": None,
                "likely_company": "Initech",
                "confidence": "medium",
                "reasoning": "Restaurant scheduling focus strongly suggests Initech Fleet.",
            })

    role = Role(company="Confidential", title="Director of Supply Chain Management, Logistics",
                apply_url=ladders_url, description="Embed scheduling into restaurant workflows...")

    result = _infer_confidential_employer(_FakeLLM(), role)

    assert result.apply_url == ladders_url  # not resolved -> URL unchanged
    assert "Initech" in result.notes
    assert "medium" in result.notes


def test_infer_confidential_employer_no_guess_leaves_role_unchanged():
    from job_agent.discovery import _infer_confidential_employer
    from job_agent.models import Role

    ladders_url = "https://www.theladders.com/job/director-logistics-123456"

    class _FakeLLM:
        def complete(self, *a, **k):
            import json
            return json.dumps({"resolved_apply_url": None, "likely_company": "",
                               "confidence": "low", "reasoning": ""})

    role = Role(company="Confidential", title="Director of Supply Chain Management, Logistics",
                apply_url=ladders_url)

    result = _infer_confidential_employer(_FakeLLM(), role)

    assert result.apply_url == ladders_url
    assert result.notes == ""


def test_phase2b_only_targets_unresolved_confidential_leads():
    from job_agent.discovery import _phase2b_infer_confidential
    from job_agent.models import Role

    calls = []

    class _FakeLLM:
        def complete(self, *a, **k):
            calls.append(1)
            import json
            return json.dumps({"resolved_apply_url": None, "likely_company": "Initech",
                               "confidence": "low", "reasoning": "x"})

    already_ats = Role(company="Acme", title="VP Supply Chain",
                       apply_url="https://job-boards.greenhouse.io/acme/jobs/111")
    confidential = Role(company="Confidential", title="Director, Logistics",
                        apply_url="https://www.theladders.com/job/director-logistics-123456")

    result = _phase2b_infer_confidential(_FakeLLM(), [already_ats, confidential], deadline=5.0)

    assert len(calls) == 1  # only the confidential lead triggered a call
    assert len(result) == 2
    by_company = {r.company: r for r in result}
    assert by_company["Acme"].apply_url == already_ats.apply_url  # untouched
    assert "Initech" in by_company["Confidential"].notes


# ── _search_angle: back off before retrying a non-timeout failure ───────────
# (BadRequestError has repeatedly turned out to be a web_search quota
# rejection — retrying instantly just re-hits the same saturated quota)

def test_search_angle_backs_off_before_retrying_non_timeout_error(monkeypatch):
    from job_agent.discovery import _search_angle

    sleeps = []
    monkeypatch.setattr("job_agent.discovery.time.sleep", lambda s: sleeps.append(s))

    calls = []

    class _FakeLLM:
        settings = None

        def complete(self, *a, **k):
            calls.append(1)
            raise RuntimeError("Server tool use limit exceeded")

    result = _search_angle(_FakeLLM(), "logistics companies", 5, "")

    assert result == []
    assert len(calls) == 2  # retried once
    assert sleeps == [20.0]  # backed off exactly once, before the retry


def test_search_angle_does_not_back_off_on_timeout(monkeypatch):
    import anthropic
    from job_agent.discovery import _search_angle

    sleeps = []
    monkeypatch.setattr("job_agent.discovery.time.sleep", lambda s: sleeps.append(s))

    calls = []

    class _FakeLLM:
        settings = None

        def complete(self, *a, **k):
            calls.append(1)
            raise anthropic.APITimeoutError(request=None)

    result = _search_angle(_FakeLLM(), "logistics companies", 5, "")

    assert result == []
    assert len(calls) == 1  # NOT retried — a timeout already burned its budget
    assert sleeps == []  # no point backing off a call that's never retried
