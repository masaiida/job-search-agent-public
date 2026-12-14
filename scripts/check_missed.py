#!/usr/bin/env python3
"""Detect a weekly run that never happened.

The job has no GitHub cron — it is fired once a week by an EXTERNAL scheduler
(cron-job.org) POSTing to the workflow_dispatch API with a personal access
token. That makes the schedule a single point of failure with two silent
failure modes, both outside this repo:

  * the external scheduler stops firing (account lapsed, service down,
    job disabled), or
  * the PAT it authenticates with expires or is revoked, so GitHub rejects
    the dispatch and never records a run at all.

Either way nothing in the repo notices: no workflow starts, so no workflow
fails, so no alert fires. A missed week is invisible until a human happens
to look — which is exactly how the first miss was found.

This module answers one question: given the last recorded run, has a
scheduled fire time come and gone without a run? The watchdog workflow uses
it to alert AND to run the job itself, so a dead scheduler degrades from
"silently skipped forever" to "a day late".
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# The schedule the external trigger is configured for: Mondays 13:00 UTC by
# default. If you schedule your trigger differently, change these two and the
# comment in job-search.yml to match, or the watchdog will misfire.
SCHEDULE_WEEKDAY = 0      # Monday (Python: Monday == 0)
SCHEDULE_HOUR = 13        # 13:00 UTC
# How long after the expected time to wait before calling it missed. The run
# itself takes ~45 minutes, and the stamp is written at the END, so this must
# comfortably exceed the run duration or a still-in-progress run looks missed.
GRACE_HOURS = 3

_STAMP = Path(__file__).resolve().parents[1] / "data" / "last_run_at"


def last_expected_run(
    now: datetime,
    *,
    weekday: int = SCHEDULE_WEEKDAY,
    hour: int = SCHEDULE_HOUR,
    grace_hours: int = GRACE_HOURS,
) -> datetime:
    """The most recent scheduled fire time that is already `grace_hours` past.

    Returning the scheduled instant — rather than comparing a raw age in days —
    is what makes a same-day miss detectable. A pure ">7 days old" test cannot
    fire on the Monday a run is skipped, because the previous week's run is
    only 7 days and change old at that point.
    """
    cutoff = now - timedelta(hours=grace_hours)
    candidate = cutoff.replace(hour=hour, minute=0, second=0, microsecond=0)
    if candidate > cutoff:
        candidate -= timedelta(days=1)
    while candidate.weekday() != weekday:
        candidate -= timedelta(days=1)
    return candidate


def is_missed(last_run: datetime | None, now: datetime, **kw) -> bool:
    """True if a scheduled run should have happened since `last_run`."""
    if last_run is None:
        return True
    return last_run < last_expected_run(now, **kw)


def read_stamp(path: Path | None = None) -> datetime | None:
    """Parse data/last_run_at, written at the end of every successful run.

    The path is resolved at CALL time, not bound as a default at import time,
    so the location stays overridable (tests, and any future relocation of the
    data directory).
    """
    path = Path(path) if path is not None else _STAMP
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


ALERT_BODY = """\
The weekly job is fired by an external scheduler (cron-job.org) that POSTs to
the workflow_dispatch API with a personal access token. No dispatch arrived, so
GitHub never created a run — which is why nothing failed and nothing alerted.

**Check, in order:**

1. **The PAT has most likely expired.** GitHub PATs default to 30/60/90-day
   expiry. Issue a new one with `actions: write` on this repo and update the
   Authorization header in the cron-job.org job.
2. **The cron-job.org job itself** — is it enabled, and what does its execution
   history show? A 401 there confirms the token.
3. The request body must still name your default branch, e.g.
   `{"ref": "main"}`.

**This week is being covered:** the watchdog is running the job itself right
now, in the same workflow run that filed this issue — so no week is lost while
the trigger is repaired. Confirm it finished in that run's log before relying
on it; this issue is filed BEFORE the job runs, so it cannot report the
outcome. The watchdog keeps covering each missed week until the scheduler
works again. Close this once the external trigger is fixed.
"""


def alert_body(now: datetime | None = None) -> str:
    """Markdown body for the missed-run alert issue."""
    now = now or datetime.now(timezone.utc)
    last = read_stamp()
    expected = last_expected_run(now)
    seen = f"{last:%Y-%m-%d %H:%M UTC}" if last else "never (no stamp found)"
    overdue = now - expected
    return (f"Expected a run at **{expected:%Y-%m-%d %H:%M UTC}** "
            f"({overdue.days}d {overdue.seconds // 3600}h ago). "
            f"Last recorded run: **{seen}**.\n\n" + ALERT_BODY)


def main() -> int:
    """Exit 1 when a run was missed (the watchdog's signal to act), else 0."""
    if "--body" in sys.argv:
        print(alert_body())
        return 0
    now = datetime.now(timezone.utc)
    last = read_stamp()
    expected = last_expected_run(now)

    if not is_missed(last, now):
        seen = f"{last:%Y-%m-%d %H:%M UTC}" if last else "never"
        print(f"on schedule — last run {seen}, most recent expected "
              f"{expected:%Y-%m-%d %H:%M UTC}")
        return 0

    seen = f"{last:%Y-%m-%d %H:%M UTC}" if last else "never (no stamp found)"
    overdue = now - expected
    print(f"MISSED RUN — expected {expected:%Y-%m-%d %H:%M UTC} "
          f"({overdue.days}d {overdue.seconds // 3600}h ago), last run {seen}")
    print("The external scheduler (cron-job.org) did not reach GitHub. Usual "
          "causes: its PAT expired or was revoked, or the scheduled job is "
          "disabled/failing on that service.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
