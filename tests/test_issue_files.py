"""Tests for per-role issue rendering and decision recording (no network)."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent.models import Role  # noqa: E402
from job_agent.pipeline import _role_issue, _write_issue_files  # noqa: E402
from job_agent.store import Store  # noqa: E402
from job_agent.config import Settings  # noqa: E402


def _role():
    return Role(
        company="Vandelay Industries", title="Senior Director, Import Logistics",
        apply_url="https://self.inc/careers/123", source_url="https://board/x",
        location="Denver, CO", description="Own the logistics supply chain.",
        notes="verified open", relevance_score=88, rationale="Bullseye fit.",
    )


def test_role_issue_title_and_marker():
    title, body = _role_issue(_role())
    assert title == "[88] Senior Director, Import Logistics @ Vandelay Industries"
    assert "Bullseye fit." in body
    assert "https://self.inc/careers/123" in body
    # hidden marker carries the fingerprint for the feedback loop
    assert f"job-agent fp:{_role().fingerprint}" in body


def test_write_issue_files(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_AGENT_ISSUE_DIR", str(tmp_path))
    settings = Settings(anthropic_api_key="x", model="m", data_dir=tmp_path,
                        dedup_months=6, cv_path=None)
    _write_issue_files(settings, [_role()])
    files = sorted(os.listdir(tmp_path))
    assert files == ["issue_001.md"]
    content = (tmp_path / "issue_001.md").read_text()
    assert content.splitlines()[0].startswith("[88] ")


def test_record_decision_updates_status(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    role = _role()
    store.record_role(role, "surfaced")
    store.record_decision(role.fingerprint, "rejected", "comp")
    apps = store.list_applications()
    assert apps[0].status == "rejected"
    assert "comp" in apps[0].notes
