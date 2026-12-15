"""Geography policy, in two layers.

Layer 1, preference: an earlier filter required a preferred metro or
remote-in-country and dropped most of a run's candidates on geography. It
was removed. location_ok now only LABELS a role outside the preferred places.

Layer 2, the optional country filter: is_in_allowed_countries drops roles
outside `targeting.countries`. It is far wider than what was removed, because
it keeps in-country ONSITE roles anywhere, which location_ok does not treat
as preferred. The two predicates are NOT interchangeable.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent import matching, pipeline  # noqa: E402
from job_agent.models import Role  # noqa: E402


def _role(location, notes=""):
    return Role(company="Acme", title="VP Product",
                apply_url="https://job-boards.greenhouse.io/acme/jobs/1",
                location=location, notes=notes)


def test_the_pipeline_never_drops_on_the_preference_rule():
    """The country gate must be is_in_allowed_countries, never location_ok.
    Filtering on location_ok would silently delete every onsite role outside
    the preferred metro — New York and San Francisco both fail it."""
    import inspect
    src = inspect.getsource(pipeline.run)
    assert "if location_ok(" not in src
    assert "is_in_allowed_countries(r.location, allowed_countries)" in src


def test_us_onsite_roles_survive_the_filter_but_location_ok_rejects_them():
    """The whole reason this needed a new predicate rather than reinstating
    the old one."""
    for loc in ("New York, NY", "San Francisco, CA", "Chicago, IL"):
        assert pipeline.is_us_based(loc) is True, loc
        assert pipeline.location_ok(loc) is False, loc


def test_out_of_scope_roles_are_labelled_not_removed():
    roles = [_role("Singapore"), _role("London, UK"), _role("Remote - EMEA")]
    n = pipeline.label_out_of_scope(roles)
    assert n == 3 and len(roles) == 3
    for r in roles:
        assert "Outside your preferred locations" in r.notes


PREF = ["Denver", "Colorado"]   # whatever the profile's preferred_locations says


def test_in_scope_roles_are_left_alone():
    roles = [_role("Denver, CO"), _role("Remote - US"), _role("Remote")]
    assert pipeline.label_out_of_scope(roles, PREF) == 0
    assert all(r.notes == "" for r in roles)


def test_the_label_is_appended_not_substituted():
    r = _role("Tokyo, Japan", notes="Found by direct ATS board read.")
    pipeline.label_out_of_scope([r], PREF)
    assert r.notes.startswith("Found by direct ATS board read.")
    assert "Outside your preferred locations" in r.notes


def test_labelling_twice_does_not_duplicate_the_note():
    """run() labels after the JD read; a re-run must not stack markers."""
    r = _role("Berlin, Germany")
    pipeline.label_out_of_scope([r], PREF)
    pipeline.label_out_of_scope([r], PREF)
    assert r.notes.count("Outside your preferred locations") == 1


def test_the_label_reaches_the_issue_body():
    r = _role("Singapore")
    r.relevance_score = 72
    pipeline.label_out_of_scope([r], PREF)
    _, body = pipeline._role_issue(r)
    assert "Outside your preferred locations" in body
    assert "**Location:** Singapore" in body


def test_location_fit_is_still_worth_points_so_in_scope_ranks_higher():
    """Removing the filter must not make geography invisible — it is the only
    thing that keeps a preferred-place role ahead of an equivalent foreign one on the
    capped shortlist."""
    weights = {k: w for k, w, _ in matching.RUBRIC}
    assert weights["location_fit"] == 15


def test_the_rubric_tells_the_scorer_location_is_not_a_gate():
    desc = {k: d for k, _, d in matching.RUBRIC}["location_fit"]
    assert "a preference, not a gate" in desc.lower()


def test_a_non_us_role_is_not_hard_gated():
    """The hard-requirement gate must not pick geography up by accident."""
    r = _role("Singapore")
    r.score_breakdown = {"seniority_fit": 25, "domain_fit": 30,
                         "scope_ownership": 18, "location_fit": 0,
                         "company_fit": 8}
    r.relevance_score = 81
    kept, gated = pipeline.gate_hard_requirements([r])
    assert kept == [r] and gated == []


# ── the country filter, with countries: ["US"] ─────────────────────────────

def test_us_locations_are_kept():
    for loc in ("Denver, CO", "Remote - US", "USA", "United States",
                "Boston, Massachusetts", "Atlanta, GA", "Portland, OR",
                "Indianapolis, IN", "Wilmington, DE", "US-Remote",
                "Remote within Canada or United States",
                "Remote - United States or Latin America"):
        assert pipeline.is_us_based(loc) is True, loc


def test_non_us_locations_are_dropped():
    """Every one of these shapes was really surfaced by a US-only run."""
    for loc in ("London, UK", "Singapore", "Manila, Philippines",
                "Sydney, Australia", "Toronto, Canada", "Remote (EMEA)",
                "Remote - India", "Remote LATAM", "Remote - Europe",
                "Bengaluru, India", "Tel Aviv", "Mexico City", "Hong Kong",
                "Taguig", "Kuala Lumpur", "Dubai", "Sao Paulo, Brazil"):
        assert pipeline.is_us_based(loc) is False, loc


def test_ambiguous_locations_are_kept_not_guessed_at():
    """Silently hiding real US roles has been the costliest failure mode here,
    and verify.py regrounds the location before the filter runs again."""
    for loc in ("", "Remote", "Fully Remote", "Remote (Global)",
                "Remote - Anywhere", "Hybrid"):
        assert pipeline.is_us_based(loc) is True, loc


def test_two_letter_codes_lose_to_a_spelled_out_place_name():
    """DE is Delaware AND Germany. "Berlin, DE" is Germany; "Wilmington, DE"
    is Delaware. A spelled-out city outranks a code."""
    assert pipeline.is_us_based("Berlin, DE") is False
    assert pipeline.is_us_based("Wilmington, DE") is True


def test_us_place_names_beat_their_foreign_namesakes():
    """Checked before the non-US list, so these resolve as US."""
    assert pipeline.is_us_based("Dublin, OH") is True      # not Ireland
    assert pipeline.is_us_based("Georgia") is True         # the state
    assert pipeline.is_us_based("Washington") is True


def test_the_filter_runs_again_on_the_jd_grounded_location():
    """Discovery's guess is not good enough to filter on: an ATS header saying
    "Remote, US" for a role the posting puts abroad is a real, observed bug."""
    import inspect
    src = inspect.getsource(pipeline.run)
    assert src.count("is_in_allowed_countries(r.location, allowed_countries)") == 2


def test_both_search_prompts_take_the_location_rule_from_config():
    """The prompts must carry no geography of their own — it is injected from
    `targeting` at call time, so discovery stops spending angles on roles the
    filter will drop without the repo having an opinion about where you live."""
    from job_agent import discovery
    for prompt in (discovery._HARVEST_PROMPT, discovery._TITLE_FIRST_PROMPT):
        assert "{location_rule}" in prompt
        assert "{domains}" in prompt


def test_a_configured_country_produces_a_country_only_rule():
    """Onsite anywhere in the country must stay explicitly in scope, or the
    model reads "US only" as "the preferred metro only"."""
    from job_agent import targeting
    rule = targeting.location_rule(
        {"targeting": {"countries": ["US"], "preferred_locations": ["Denver"]}})
    assert "LOCATION: US ONLY" in rule
    assert "onsite/hybrid in ANY city there" in rule


def test_no_configured_country_produces_no_constraint():
    from job_agent import targeting
    rule = targeting.location_rule({})
    assert "NOT A CONSTRAINT" in rule


def test_an_empty_country_list_filters_nothing():
    """A fresh clone must not silently drop roles on geography."""
    for loc in ("London, UK", "Singapore", "Remote (EMEA)", "Tokyo"):
        assert pipeline.is_in_allowed_countries(loc, []) is True, loc


def test_a_country_with_no_builtin_vocabulary_filters_nothing():
    """Better to filter nothing than to guess and delete real roles."""
    for loc in ("Berlin, Germany", "Denver, CO"):
        assert pipeline.is_in_allowed_countries(loc, ["DE"]) is True, loc
