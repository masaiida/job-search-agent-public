"""Missed-run detection — pure date logic, no clock, no network.

A real missed week was invisible because nothing ran: the external scheduler
never reached GitHub, so no workflow started, so no workflow failed. These
tests pin the detector that now catches that.
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_missed  # noqa: E402


def _utc(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)


# ── last_expected_run ────────────────────────────────────────────────────────

def test_expected_run_is_the_monday_just_past():
    # Monday afternoon, well past the 13:00 UTC fire time.
    assert check_missed.last_expected_run(_utc(2026, 9, 21, 16, 49)) == _utc(2026, 9, 21, 13)


def test_expected_run_skips_back_while_inside_the_grace_window():
    # 13:30 Monday: the run may still be in flight (it takes ~45 min and the
    # stamp is written last), so the expected time must still be LAST Monday.
    assert check_missed.last_expected_run(_utc(2026, 9, 21, 13, 30)) == _utc(2026, 9, 14, 13)


def test_expected_run_from_midweek_points_at_that_monday():
    assert check_missed.last_expected_run(_utc(2026, 9, 23, 10)) == _utc(2026, 9, 21, 13)
    assert check_missed.last_expected_run(_utc(2026, 9, 20, 23, 59)) == _utc(2026, 9, 14, 13)


# ── is_missed ────────────────────────────────────────────────────────────────

def test_a_missed_week_is_detected():
    # Last run one Monday, checked the following Monday afternoon with no run
    # since.
    assert check_missed.is_missed(_utc(2026, 9, 14, 13, 46), _utc(2026, 9, 21, 16, 49)) is True


def test_a_healthy_week_is_not_flagged():
    # This Monday's run completed — quiet until next Monday passes unmet.
    assert check_missed.is_missed(_utc(2026, 9, 21, 13, 46), _utc(2026, 9, 23, 16)) is False


def test_run_still_in_flight_is_not_flagged():
    # Checked 30 min after the fire time, before the stamp is written.
    assert check_missed.is_missed(_utc(2026, 9, 14, 13, 46), _utc(2026, 9, 21, 13, 30)) is False


def test_a_seven_day_age_test_would_have_missed_this_and_this_one_does_not():
    # Guards the reason the check is schedule-based, not age-based: on the
    # Monday a run is skipped the previous run is only ~7d old, so a naive
    # ">7 days" rule stays silent for another full day.
    last, now = _utc(2026, 9, 14, 13, 46), _utc(2026, 9, 21, 16, 49)
    assert (now - last) < timedelta(days=7, hours=4)   # a 7-day age rule sleeps
    assert check_missed.is_missed(last, now) is True   # this one fires


def test_never_run_is_missed():
    assert check_missed.is_missed(None, _utc(2026, 9, 21, 16, 49)) is True


def test_several_missed_weeks_stay_flagged():
    assert check_missed.is_missed(_utc(2026, 8, 31, 13), _utc(2026, 9, 21, 16, 49)) is True


# ── stamp parsing ────────────────────────────────────────────────────────────

def test_reads_the_real_stamp_format(tmp_path):
    p = tmp_path / "last_run_at"
    p.write_text("2026-09-14T13:46:20Z\n", encoding="utf-8")
    assert check_missed.read_stamp(p) == _utc(2026, 9, 14, 13, 46).replace(second=20)


def test_missing_or_corrupt_stamp_reads_as_none(tmp_path):
    assert check_missed.read_stamp(tmp_path / "nope") is None
    bad = tmp_path / "bad"
    bad.write_text("not a timestamp", encoding="utf-8")
    assert check_missed.read_stamp(bad) is None


def test_committed_stamp_in_repo_parses():
    # The file the watchdog actually reads must stay parseable. A fresh clone
    # has no stamp yet — the first successful run writes it — so this only
    # asserts that an EXISTING stamp is readable, never that one is present.
    if not check_missed._STAMP.exists():
        import pytest
        pytest.skip("no run stamp yet (fresh clone)")
    assert check_missed.read_stamp() is not None


# ── alert body ───────────────────────────────────────────────────────────────

def test_alert_body_names_the_real_cause_and_the_remedy():
    body = check_missed.alert_body(_utc(2026, 9, 21, 16, 49))
    assert "2026-09-21 13:00 UTC" in body        # the fire time that was missed
    assert "PAT" in body                          # the most likely cause
    assert "cron-job.org" in body                 # where to look
    assert "running the job itself" in body       # that the week is covered
    # The issue is filed BEFORE the self-heal runs, so it must not claim an
    # outcome it cannot know.
    assert "filed BEFORE the job runs" in body


def test_alert_body_handles_a_missing_stamp(tmp_path, monkeypatch):
    monkeypatch.setattr(check_missed, "_STAMP", tmp_path / "absent")
    assert "never (no stamp found)" in check_missed.alert_body(_utc(2026, 9, 21, 16, 49))
