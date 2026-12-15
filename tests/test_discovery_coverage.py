"""Regressions for the three ways a genuinely-matching role goes missing.

Each of these was a real bug that cost real roles. They are kept because the
failure modes are generic: any fork will hit them.

  1. A board slug that is WRONG, parked in the dead list as if the company had
     no public board. The crawl then never reads a live board.
  2. A whole CATEGORY of employer missing from the registry. The registry was
     first built by listing companies in the target industry, which silently
     excluded vertical-software companies that run large orgs in the target
     product area.
  3. domain_fit scoring the EMPLOYER's industry instead of the ROLE's product
     area, so a role owning the target product area at a company outside the
     target industry scored near zero.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent import boards, matching  # noqa: E402
from job_agent.models import Role  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _title_fixture import LEADERSHIP  # noqa: E402

_ROOT = Path(__file__).resolve().parents[1]


def _registry():
    return yaml.safe_load((_ROOT / "config" / "boards.yaml").read_text())


# ── 1. a wrong slug hides a live board ──────────────────────────────────────

def test_every_registry_token_is_unique_across_ats():
    """The same slug listed under two ATSs means one of them is wrong, and the
    wrong one wastes a request every run."""
    tokens = [t for v in _registry().values() for t in v]
    assert len(tokens) == len(set(tokens))


def test_parked_slugs_are_documented_not_deleted():
    """A slug that resolves nowhere is usually a TYPO, not a company without a
    board. Deleting the entry loses the coverage gap; parking it keeps it
    visible and fixable from one live posting URL."""
    text = (_ROOT / "config" / "boards.yaml").read_text()
    assert "Slugs that resolved on NO ATS" in text


# ── 2. the employer category that was missing ───────────────────────────────

def test_the_registry_ships_empty_but_well_formed():
    """The watchlist is the user's to build. What this repo guarantees is the
    SHAPE: the three readable ATSs, present and parseable, so adding a token
    is a one-line edit and the audit can check it."""
    reg = _registry()
    assert set(reg) == {"greenhouse", "lever", "ashby"}
    assert all(isinstance(v or [], list) for v in reg.values())


def test_an_empty_registry_is_a_supported_state_not_a_crash():
    """A fresh clone must run. Discovery falls back to web search alone."""
    assert boards.crawl({}, timeout=1.0) == []
    reg = {k: (v or []) for k, v in _registry().items()}
    assert boards.crawl(reg, timeout=1.0) == []


# ── 3. domain_fit must score the role, not the employer ─────────────────────

def test_domain_fit_scores_the_role_not_the_employers_industry():
    desc = {k: d for k, _, d in matching.RUBRIC}["domain_fit"]
    low = desc.lower()
    assert "product area first" in low
    # The employer's industry must not override the role's product area.
    assert "the employer's industry does not have to match" in low \
        or "do not mark it down for the employer not being classified" in low
    # And the rubric must be sector-free: the sectors come from the profile.
    assert "{domains}" in matching._DEFAULT_RUBRIC[1][2]
    # And the inverse: an off-area role at a famous company in the target
    # industry is NOT a match.
    assert "scores low" in low


def test_domain_fit_no_longer_keys_on_industry_alone():
    desc = {k: d for k, _, d in matching.RUBRIC}["domain_fit"]
    assert "Near 0 for unrelated industries" not in desc


def test_no_sector_is_hardcoded_anywhere_in_the_rubric_or_prompts():
    """The whole point: this repo ships no opinion about which industry you
    are hunting. That comes from `targeting:` in your profile."""
    from job_agent import discovery
    blob = " ".join(d for _, _, d, _ in matching._DEFAULT_RUBRIC).lower()
    blob += (discovery._HARVEST_PROMPT + discovery._TITLE_FIRST_PROMPT).lower()
    sectors = ("fintech", "payments", "lending", "insurtech", "edtech",
               "healthtech", "biotech", "crypto", "gaming", "adtech")
    places = ("austin", "seattle", "new york", "san francisco", "chicago",
              "boston", "denver", "london", "berlin", "tokyo")
    for word in sectors + places:
        assert word not in blob, word


# ── the shapes these roles take must survive the title filter ───────────────

def test_domain_shaped_titles_pass_the_title_filter():
    for t in ("Director of Product, Fleet Tracking",
              "Sr Director of Logistics and Embedded Scheduling",
              "Senior Director, Product Management – HealthTech",
              "VP of Product, Marketplace"):
        assert boards.is_target_title(t, LEADERSHIP) is True, t


def test_embedded_board_urls_yield_a_stable_posting_id():
    """Many companies embed Greenhouse on their own domain. Both URL shapes
    must normalize to the same id or dedup breaks."""
    board = Role(company="x", title="y",
                 apply_url="https://job-boards.greenhouse.io/acme/jobs/6000000505")
    embed = Role(company="x", title="y",
                 apply_url="https://www.acme.com/careers/open-positions/?gh_jid=6000000505")
    assert board.ats_key == embed.ats_key == "gh:6000000505"


# ── titles come from the profile, never from the prompts ────────────────────

def test_search_prompts_carry_no_titles_of_their_own():
    from job_agent import discovery, linkedin
    blob = (discovery._HARVEST_PROMPT + discovery._TITLE_FIRST_PROMPT
            + linkedin._FIND_HIRING_MANAGER + linkedin._FIND_TA_LEAD).lower()
    for word in ("director", "head of product", "cpo", "chief product",
                 "general manager", " gm ", "vp product", "vp, product"):
        assert word not in blob, word


def test_search_prompts_use_the_profiles_titles():
    from job_agent import discovery, targeting
    prof = {"targeting": {"titles": ["Staff Data Engineer", "Data Platform Lead"]}}
    q = targeting.title_query(prof)
    assert q == '("Staff Data Engineer" OR "Data Platform Lead")'
    p = discovery._TITLE_FIRST_PROMPT.format(
        k=5, learnings="", domains="x", location_rule="",
        titles=targeting.titles_phrase(prof), title_query=q)
    assert "site:jobs.lever.co " + q in p
    # Older profiles keep titles under constraints.
    assert targeting.titles({"constraints": {"titles": ["A"]}}) == ["A"]
    assert "profile" in targeting.titles_phrase({})
