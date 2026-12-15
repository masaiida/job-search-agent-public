"""Direct ATS board reads — mocked HTTP, no network, no paid run.

These cover the deterministic discovery path added because web search was
losing 3-5 of 9 angles per run to rate limits and timeouts, and real roles
(Wonka, Hooli, Umbrella) were never being found at all.
"""

import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent import boards  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _title_fixture import LEADERSHIP  # noqa: E402


def teardown_function(_):
    boards._TRANSPORT = None


# ── title targeting ──────────────────────────────────────────────────────────
# The filter is the user's (`targeting.title_filter`). The first tests pin the
# mechanism; the rest run real-run regression cases against LEADERSHIP, a
# test-only filter for a senior product search.

def test_no_filter_configured_passes_every_title():
    for t in ("Senior Software Engineer", "Product Manager", "Nurse"):
        assert boards.is_target_title(t) is True, t
        assert boards.is_target_title(t, {"targeting": {}}) is True, t
    assert boards.is_target_title("") is False


def test_levels_functions_and_exclude_all_apply():
    prof = {"targeting": {"title_filter": {
        "levels": ["staff", "principal"], "functions": ["engineer"],
        "exclude": ["manager"]}}}
    assert boards.is_target_title("Staff Software Engineer", prof) is True
    assert boards.is_target_title("Senior Software Engineer", prof) is False
    assert boards.is_target_title("Principal Designer", prof) is False
    assert boards.is_target_title("Principal Engineer, Manager", prof) is False


def test_matching_is_on_whole_words_and_phrases():
    prof = {"targeting": {"title_filter": {"levels": ["vp", "head of"],
                                           "exclude": ["art"]}}}
    assert boards.is_target_title("MVP Program Lead", prof) is False
    assert boards.is_target_title("Head  of Product", prof) is True
    assert boards.is_target_title("VP, Partner Programs", prof) is True
    assert boards.is_target_title("VP, Art", prof) is False


def test_target_titles_accept_director_and_above():
    for t in [
        "VP of Product",
        "VP, Product Management - Marketplace",
        "Head of Product, Fleet Tracking",
        "Head of Global Logistics Business",
        "Director, Product Management",
        "Senior Director, Product Management",
        "SVP Product",
        "Chief Product Officer",
        "General Manager, Embedded Scheduling",
        "President, Field Services",
    ]:
        assert boards.is_target_title(t, LEADERSHIP) is True, t


def test_target_titles_reject_below_director():
    for t in [
        "Senior Product Manager",
        "Group Product Manager",
        "Principal Product Manager",
        "Product Manager",
        "Associate Director, Product",
        "Deputy Director of Product",
        "Product Analyst",
    ]:
        assert boards.is_target_title(t, LEADERSHIP) is False, t


def test_target_titles_reject_off_function_seniors():
    for t in [
        "VP of Engineering",
        "Director of Sales",
        "Head of Marketing",
        "VP, People",
        "Director, Legal Counsel",
        "Head of Design",
        "VP of Customer Support",
        "Director, Data Science",
    ]:
        assert boards.is_target_title(t, LEADERSHIP) is False, t


def test_target_title_empty_is_false():
    assert boards.is_target_title("", LEADERSHIP) is False


# Shaped on the first production run with direct board reads (the titles
# themselves are invented). The "keep" set is the kind that genuinely matched
# (scored 48-83); the "drop" set is the kind that leaked through and cluttered
# the run with 15 junk issues (scored 8-38).

_REAL_KEEP = [
    "Head of Product - Fleet Tracking",
    "VP, Product Management - Marketplace",
    "Director of Product Management, Developer Platforms",
    "Director, Product Management (Search & Discovery)",
    "VP, Product Management - Applied Intelligence",
    "VP of Product",
    "Senior Director, Self-Serve Growth",
    "Director of Product, Scheduling",
]

_REAL_DROP = [
    "Senior Director, Enterprise Risk Strategy",
    "Head of Internal Tools & Architecture",
    "Chief of Staff Director, Product",
    "Business Operations Director, Marketplace",
    "Sr Director, Corporate Development",
    "Vice President, Retail Partnerships",
    "Senior Director, Servicing Operations",
    "Vice President, Solutions Consulting",
    "Head of Technical Program Management - Platform",
    "Director, Accounts Management",
    "Director, Platform Accounts Management",
    "Senior Manager - Product Partner Operations",
    "Senior Partner Consultant, SI Programs",
    "Independent Risk Management Director, Enterprise Products",
]


def test_real_run_titles_that_should_be_kept():
    for t in _REAL_KEEP:
        assert boards.is_target_title(t, LEADERSHIP) is True, t


def test_real_run_titles_that_leaked_are_now_rejected():
    for t in _REAL_DROP:
        assert boards.is_target_title(t, LEADERSHIP) is False, t


# ── board readers ────────────────────────────────────────────────────────────

def test_greenhouse_board_parses_jobs_with_description():
    # content=true is required: without it the JD is absent and the scorer
    # grades a board slug + title with description="".
    def handler(req):
        assert "boards-api.greenhouse.io/v1/boards/northwind/jobs" in str(req.url)
        assert "content=true" in str(req.url)
        return httpx.Response(200, json={"jobs": [
            {"id": 1, "title": "Head of Product, Route Planning",
             "location": {"name": "Remote - US"},
             "absolute_url": "https://job-boards.greenhouse.io/northwind/jobs/1",
             "content": "&lt;p&gt;Own the &lt;b&gt;route planning&lt;/b&gt; P&amp;L.&lt;/p&gt;"},
        ]})
    boards._TRANSPORT = httpx.MockTransport(handler)
    jobs = boards._greenhouse_board("northwind", 5.0)
    assert jobs[0]["title"] == "Head of Product, Route Planning"
    assert jobs[0]["location"] == "Remote - US"
    assert jobs[0]["url"] == "https://job-boards.greenhouse.io/northwind/jobs/1"
    # HTML-escaped markup must arrive as readable plain text.
    assert jobs[0]["description"] == "Own the route planning P&L."


def test_clean_text_strips_markup_and_caps_length():
    assert boards._clean_text("&lt;p&gt;Hello&nbsp;&amp;  world&lt;/p&gt;") == "Hello & world"
    assert boards._clean_text("") == ""
    assert len(boards._clean_text("x" * 5000)) == boards._DESC_CHARS


def test_description_reaches_the_role_for_scoring():
    def handler(req):
        return httpx.Response(200, json={"jobs": [
            {"id": 1, "title": "Head of Product, Scheduling",
             "location": {"name": "Remote - US"},
             "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
             "content": "&lt;p&gt;Own the scheduling product line.&lt;/p&gt;"},
        ]})
    boards._TRANSPORT = httpx.MockTransport(handler)
    role = boards.crawl({"greenhouse": ["acme"]}, timeout=5.0)[0]
    assert role.description == "Own the scheduling product line."


def test_lever_board_parses_jobs():
    def handler(req):
        assert "api.lever.co/v0/postings/duffco" in str(req.url)
        return httpx.Response(200, json=[
            {"id": "abc", "text": "Head of Global Logistics Business",
             "categories": {"location": "Singapore"},
             "hostedUrl": "https://jobs.lever.co/duffco/abc"},
        ])
    boards._TRANSPORT = httpx.MockTransport(handler)
    jobs = boards._lever_board("duffco", 5.0)
    assert jobs[0]["title"] == "Head of Global Logistics Business"
    assert jobs[0]["location"] == "Singapore"


def test_ashby_board_parses_jobs():
    def handler(req):
        assert "api.ashbyhq.com/posting-api/job-board/wonka" in str(req.url)
        return httpx.Response(200, json={"jobs": [
            {"id": "u1", "title": "VP of Product", "location": "Remote",
             "jobUrl": "https://jobs.ashbyhq.com/wonka/u1"},
        ]})
    boards._TRANSPORT = httpx.MockTransport(handler)
    jobs = boards._ashby_board("wonka", 5.0)
    assert jobs[0]["title"] == "VP of Product"


def test_board_reader_returns_empty_on_404():
    boards._TRANSPORT = httpx.MockTransport(lambda r: httpx.Response(404))
    assert boards._greenhouse_board("nosuchboard", 5.0) == []
    assert boards._lever_board("nosuchboard", 5.0) == []
    assert boards._ashby_board("nosuchboard", 5.0) == []


# ── crawl ────────────────────────────────────────────────────────────────────

def test_crawl_returns_only_target_titles_across_atses():
    def handler(req):
        u = str(req.url)
        if "greenhouse" in u:
            return httpx.Response(200, json={"jobs": [
                {"id": 1, "title": "VP, Product Management - Marketplace",
                 "location": {"name": "United States (Remote)"},
                 "absolute_url": "https://job-boards.greenhouse.io/umbrella/jobs/1"},
                {"id": 2, "title": "Senior Software Engineer",
                 "location": {"name": "Remote"},
                 "absolute_url": "https://job-boards.greenhouse.io/umbrella/jobs/2"},
            ]})
        if "ashbyhq" in u:
            return httpx.Response(200, json={"jobs": [
                {"id": "u1", "title": "VP of Product", "location": "Remote",
                 "jobUrl": "https://jobs.ashbyhq.com/wonka/u1"},
            ]})
        return httpx.Response(404)
    boards._TRANSPORT = httpx.MockTransport(handler)

    roles = boards.crawl({"greenhouse": ["umbrella"], "ashby": ["wonka"]},
                         timeout=5.0, profile=LEADERSHIP)
    titles = sorted(r.title for r in roles)
    assert titles == ["VP of Product", "VP, Product Management - Marketplace"]
    by_title = {r.title: r for r in roles}
    assert by_title["VP of Product"].apply_url == "https://jobs.ashbyhq.com/wonka/u1"
    assert by_title["VP, Product Management - Marketplace"].location == "United States (Remote)"


def test_crawl_skips_unreadable_boards_without_failing():
    def handler(req):
        if "greenhouse" in str(req.url):
            return httpx.Response(200, json={"jobs": [
                {"id": 1, "title": "Head of Product", "location": {"name": "Remote - US"},
                 "absolute_url": "https://job-boards.greenhouse.io/good/jobs/1"},
            ]})
        return httpx.Response(500)          # lever board is down
    boards._TRANSPORT = httpx.MockTransport(handler)

    roles = boards.crawl({"greenhouse": ["good"], "lever": ["broken"]}, timeout=5.0)
    assert [r.title for r in roles] == ["Head of Product"]


def test_crawl_dedups_same_role_seen_twice():
    def handler(req):
        return httpx.Response(200, json={"jobs": [
            {"id": 1, "title": "Head of Product", "location": {"name": "Remote - US"},
             "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1"},
        ]})
    boards._TRANSPORT = httpx.MockTransport(handler)
    roles = boards.crawl({"greenhouse": ["acme", "acme"]}, timeout=5.0)
    assert len(roles) == 1


def test_crawl_with_empty_registry_is_noop():
    assert boards.crawl({}, timeout=5.0) == []


# ── registry ─────────────────────────────────────────────────────────────────

def test_load_registry_reads_shipped_config():
    reg = boards.load_registry()
    # Ships EMPTY on purpose — the watchlist is the user's to build. What is
    # guaranteed is the shape, so adding a token is a one-line edit.
    assert set(reg) <= {"greenhouse", "lever", "ashby"}
    assert all(isinstance(v or [], list) for v in reg.values())


def test_load_registry_missing_file_is_empty():
    assert boards.load_registry("/nonexistent/boards.yaml") == {}


# ── location statements past the description cut ─────────────────────────────

def _jd(location_clause: str, filler_chars: int = 4000) -> str:
    return ("About the role. " + ("blah " * (filler_chars // 5)) + location_clause)


def test_location_clause_beyond_the_cut_is_carried():
    """The Initech case: ATS header said 'Remote, US', the JD did not.

    The clause sits ~4000 chars in, well past _DESC_CHARS, so before this the
    scorer graded location on the header alone and gave it 15/15.
    """
    text = boards._clean_text(_jd("This role is based in New York or Miami."))
    assert "[location per JD]" in text
    assert "New York or Miami" in text


def test_hybrid_and_onsite_requirements_are_carried():
    for clause in (
        "Employees are expected onsite three days a week in our Denver office.",
        "This is a hybrid position; you must reside in the Bay Area.",
        "Candidates must be located in Toronto or willing to relocate.",
    ):
        text = boards._clean_text(_jd(clause))
        assert "[location per JD]" in text, clause


def test_no_location_language_appends_nothing():
    text = boards._clean_text(_jd("We offer competitive equity and benefits."))
    assert "[location per JD]" not in text


def test_short_jd_is_untouched():
    """Nothing past the cut means nothing to recover — no marker, no duplication."""
    text = boards._clean_text("Head of Product. This role is based in Portland, OR.")
    assert "[location per JD]" not in text
    assert text.endswith("based in Portland, OR.")


def test_clause_already_inside_the_excerpt_is_not_repeated():
    early = "This role is based in New York or Miami."
    text = boards._clean_text(early + " " + ("blah " * 1000))
    assert text.count("New York or Miami") == 1


def test_location_note_is_bounded():
    clause = "This role is based in New York. " * 200
    text = boards._clean_text(_jd(clause))
    assert len(text) <= boards._DESC_CHARS + boards._LOCATION_NOTE_CHARS + 32


# ── fractional / interim / part-time are in scope ───────────────────────────
#
# Two gaps once kept them from surfacing: "CPO" was not a recognized level
# word, and a fractional title with no conventional exec noun ("Fractional
# Product Leader") matched no level at all. A leadership filter needs "cpo",
# "fractional" and "interim" among its levels.

def test_cpo_is_recognized_as_seniority():
    assert boards.is_target_title("CPO", LEADERSHIP) is True
    assert boards.is_target_title("CPO, Marketplace", LEADERSHIP) is True
    assert boards.is_target_title("Fractional CPO", LEADERSHIP) is True


def test_fractional_titles_without_a_conventional_exec_noun_qualify():
    for t in ("Fractional Product Leader", "Fractional CPO / Advisor",
              "Fractional Product Consultant"):
        assert boards.is_target_title(t, LEADERSHIP) is True, t


def test_fractional_and_interim_variants_of_normal_exec_titles_qualify():
    for t in ("Fractional Chief Product Officer", "Interim VP, Product",
              "Fractional Head of Product", "Interim General Manager, Logistics",
              "Contract Director, Product Management",
              "Head of Product (Part-Time)"):
        assert boards.is_target_title(t, LEADERSHIP) is True, t


def test_part_time_alone_confers_no_seniority():
    """The reason "part-time" is NOT a seniority signal: it attaches to junior
    roles just as readily, where "fractional"/"interim" do not."""
    assert boards.is_target_title("Part-Time Executive Assistant", LEADERSHIP) is False
    assert boards.is_target_title("Part-Time Customer Support Associate", LEADERSHIP) is False


def test_fractional_does_not_smuggle_in_off_function_roles():
    """"fractional" counts as a level, so the exclude list is what keeps
    off-function fractional roles out. It has to hold."""
    for t in ("Fractional Recruiter", "Interim Staff Accountant",
              "Fractional Marketing Director", "Interim Controller"):
        assert boards.is_target_title(t, LEADERSHIP) is False, t


def test_still_rejects_what_it_always_rejected():
    for t in ("Senior Product Manager", "Associate Director, Product",
              "Senior Partner Consultant, SI Programs", "Art Director, Performance",
              "Creative Director"):
        assert boards.is_target_title(t, LEADERSHIP) is False, t


def test_scoring_rubric_tells_the_model_not_to_dock_fractional_roles():
    """A fractional role scoring scope_ownership 0 is now disqualified
    outright by the hard gate, so the rubric must be explicit."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from job_agent import matching
    text = " ".join(d for _, _, d in matching.RUBRIC).lower()
    assert "fractional" in text and "interim" in text
    seniority = dict((k, d) for k, _, d in matching.RUBRIC)["seniority_fit"].lower()
    assert "not its hours or duration" in seniority
