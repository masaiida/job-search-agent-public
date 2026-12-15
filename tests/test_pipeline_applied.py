"""Already-applied suppression at the pipeline level.

In one run the agent opened issues for two Senior Director Planner roles at the
same company (invented here as Acme). "Acme — Senior Director, Supply Chain Management (Remote US)"
was the FIRST line of the ALREADY APPLIED block in the prompt that scored
them 99 and 97. The instruction was there; nothing enforced it.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent import feedback, pipeline  # noqa: E402
from job_agent.models import Role  # noqa: E402

_PROFILE = ["Acme — Senior Director, Supply Chain Management (Remote US)"]


def _role(company, title, notes=""):
    return Role(company=company, title=title,
                apply_url=f"https://x/{title}", notes=notes)


def test_the_exact_role_is_dropped():
    idx = feedback.applied_index(_PROFILE)
    kept, dropped = pipeline.suppress_already_applied(
        [_role("acme", "Senior Director, Supply Chain Management")], idx)
    assert (kept, dropped) == ([], 1)


def test_two_specialty_suffixed_roles_are_kept_but_flagged():
    """Neither is an exact hit, so neither may vanish silently — but the user
    must see the warning before applying twice."""
    idx = feedback.applied_index(_PROFILE)
    roles = [_role("acme", "Senior Director, Supply Chain Management (Platform)"),
             _role("acme", "Senior Director, Supply Chain Management (Growth)")]
    kept, dropped = pipeline.suppress_already_applied(roles, idx)
    assert dropped == 0 and len(kept) == 2
    for r in kept:
        assert "may have already applied" in r.notes
        assert "Senior Director, Supply Chain Management (Remote US)" in r.notes


def test_an_unrelated_role_passes_through_untouched():
    idx = feedback.applied_index(_PROFILE)
    kept, dropped = pipeline.suppress_already_applied(
        [_role("globex", "VP Supply Chain", notes="Found by direct ATS board read.")], idx)
    assert dropped == 0
    assert kept[0].notes == "Found by direct ATS board read."


def test_the_flag_is_appended_not_substituted():
    idx = feedback.applied_index(_PROFILE)
    kept, _ = pipeline.suppress_already_applied(
        [_role("acme", "Senior Director, Supply Chain Management (Platform)",
               notes="Found by direct ATS board read.")], idx)
    assert kept[0].notes.startswith("Found by direct ATS board read.")
    assert "may have already applied" in kept[0].notes


def test_an_empty_index_changes_nothing():
    roles = [_role("acme", "Senior Director, Supply Chain Management")]
    kept, dropped = pipeline.suppress_already_applied(roles, [])
    assert kept == roles and dropped == 0
