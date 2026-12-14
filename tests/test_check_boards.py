"""Board-registry audit — classification logic, no network.

Most of a registry's boards once returned nothing and the run log could not
say why. These tests pin the distinction the audit exists to draw: a board that
answers with no jobs is healthy, a board whose slug lives on a different ATS
is a one-word fix, and only a slug that resolves nowhere is really dead.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx  # noqa: E402
import pytest  # noqa: E402

import check_boards  # noqa: E402
from job_agent import boards  # noqa: E402


def _row(registered, token, greenhouse=None, lever=None, ashby=None):
    return {"registered": registered, "token": token,
            "found": {"greenhouse": greenhouse, "lever": lever, "ashby": ashby}}


# ── classify ─────────────────────────────────────────────────────────────────

def test_resolving_with_jobs_is_ok():
    assert check_boards.classify(_row("greenhouse", "northwind", greenhouse=40)) == "ok"


def test_resolving_with_no_jobs_is_not_a_bug():
    """The case the crawl cannot see: a real board that is hiring nobody."""
    assert check_boards.classify(_row("greenhouse", "cyberdyne", greenhouse=0)) == "empty"


def test_token_living_on_a_different_ats_is_flagged():
    assert check_boards.classify(_row("ashby", "hooli", greenhouse=120)) == "wrong-ats"


def test_wrong_ats_wins_over_empty():
    """Registered board answers 200-but-empty while the real one has postings."""
    row = _row("ashby", "duff", greenhouse=85, ashby=0)
    assert check_boards.classify(row) == "wrong-ats"


def test_resolving_nowhere_is_dead():
    assert check_boards.classify(_row("greenhouse", "notacompany")) == "dead"


# ── report ───────────────────────────────────────────────────────────────────

def test_report_counts_only_actionable_rows_as_broken():
    rows = [
        _row("greenhouse", "northwind", greenhouse=40),      # ok
        _row("greenhouse", "cyberdyne", greenhouse=0),      # empty — not broken
        _row("ashby", "hooli", greenhouse=120),         # wrong-ats — broken
        _row("greenhouse", "notacompany"),                # dead — broken
    ]
    text, broken = check_boards.report(rows)
    assert broken == 2
    assert "actually on **greenhouse (120 jobs)**" in text
    assert "`greenhouse: notacompany`" in text
    # An idle board must not be listed as something to fix.
    assert "cyberdyne" in text and "- `greenhouse: cyberdyne`" not in text


def test_report_on_a_clean_registry_is_not_broken():
    _, broken = check_boards.report([_row("lever", "duffco", lever=12)])
    assert broken == 0


# ── probe ────────────────────────────────────────────────────────────────────

@pytest.fixture
def transport(monkeypatch):
    def install(handler):
        monkeypatch.setattr(boards, "_TRANSPORT", httpx.MockTransport(handler))
    yield install
    monkeypatch.setattr(boards, "_TRANSPORT", None)


def test_probe_distinguishes_404_from_an_empty_board(transport):
    def handler(request):
        if "gone" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json={"jobs": []})
    transport(handler)
    assert check_boards.probe("greenhouse", "gone") is None
    assert check_boards.probe("greenhouse", "quiet") == 0


def test_probe_counts_jobs_per_ats_shape(transport):
    def handler(request):
        host = request.url.host
        if "greenhouse" in host:
            return httpx.Response(200, json={"jobs": [{}, {}, {}]})
        if "lever" in host:
            return httpx.Response(200, json=[{}, {}])          # bare list
        return httpx.Response(200, json={"jobs": [{}]})
    transport(handler)
    assert check_boards.probe("greenhouse", "x") == 3
    assert check_boards.probe("lever", "x") == 2
    assert check_boards.probe("ashby", "x") == 1


def test_probe_survives_junk_and_network_failure(transport):
    def handler(request):
        if "boom" in request.url.path:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, text="not json")
    transport(handler)
    assert check_boards.probe("greenhouse", "boom") is None
    assert check_boards.probe("greenhouse", "junk") is None


def test_audit_probes_every_token_against_all_three(transport):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(404)
    transport(handler)
    rows = check_boards.audit({"greenhouse": ["a"], "lever": ["b"]}, timeout=1.0)
    assert len(rows) == 2
    assert len(seen) == 6          # 2 tokens x 3 ATSs
    assert all(check_boards.classify(r) == "dead" for r in rows)
