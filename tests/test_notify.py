"""Tests for notification formatting and the enabled-gate (no network)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent.config import Settings  # noqa: E402
from job_agent.models import Role  # noqa: E402
from job_agent.notify import format_digest, notify_digest  # noqa: E402


def _settings(**kw) -> Settings:
    base = dict(
        anthropic_api_key="x", model="m", data_dir=Path("/tmp"),
        dedup_months=6, cv_path=None,
    )
    base.update(kw)
    return Settings(**base)


def test_notify_disabled_without_credentials():
    assert _settings().notify_enabled is False


def test_notify_enabled_with_credentials():
    s = _settings(smtp_user="a@b.com", smtp_password="pw", notify_to="a@b.com")
    assert s.notify_enabled is True


def test_format_digest_includes_role_details():
    roles = [
        Role(company="Acme", title="Principal Planner",
             apply_url="https://acme.com/careers/1", location="Remote",
             relevance_score=88, rationale="Great fit"),
    ]
    body = format_digest(roles, 6)
    assert "Principal Planner @ Acme" in body
    assert "88" in body
    assert "https://acme.com/careers/1" in body
    assert "Great fit" in body


def test_notify_digest_is_noop_when_disabled():
    # Should not raise and should not attempt to send.
    notify_digest(_settings(), [Role(company="A", title="T", apply_url="u")])
