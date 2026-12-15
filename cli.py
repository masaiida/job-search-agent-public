#!/usr/bin/env python3
"""Job Search Agent — command-line entry point.

Usage:
  python cli.py run                # full run (discover, approve, apply, outreach)
  python cli.py run --dry-run      # discover + score only, no actions
  python cli.py run --no-outreach  # apply but skip LinkedIn drafting
  python cli.py list               # show tracked applications
  python cli.py list --status applied
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Make `src` importable when run directly.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from job_agent.config import load_settings  # noqa: E402
from job_agent.store import Store  # noqa: E402


def cmd_run(args: argparse.Namespace) -> int:
    from job_agent import pipeline

    settings = load_settings(args.profile)
    pipeline.run(settings, do_outreach=not args.no_outreach, dry_run=args.dry_run)
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    """Run discovery + liveness verification with NO downstream filtering —
    no location gate, no dedup-against-history, no relevance scoring.

    This exists to answer one question directly: does the pipeline's core
    mechanism (search -> resolve -> verify) find ANY real, currently-open
    role at all, independent of whether it would pass this profile's strict
    location, title-filter, rubric and dedup gates? If this finds real open roles and the
    normal `run` doesn't, the problem is narrow criteria + normal weekly
    attrition, not broken infrastructure. If THIS finds nothing either, the
    problem is upstream (discovery/resolve/verify itself), not the filters.

    Costs about what a normal run costs (full phase 1+2+2b+verify) since it
    doesn't skip any of the expensive stages, only the free downstream ones.
    """
    from job_agent import discovery, verify
    from job_agent.llm import LLM

    settings = load_settings(args.profile)
    llm = LLM(settings)

    print("=" * 70)
    print("DIAGNOSTIC RUN: no location filter, no dedup, no score threshold.")
    print("Answers: does discovery+resolve+verify find ANY real open role?")
    print("=" * 70)

    roles = discovery.discover_roles(llm, settings.max_results_per_run, "")
    print(f"\n→ discovery returned {len(roles)} role(s) with a real posting link "
          f"(before any filtering)")

    if not roles:
        print("\nRESULT: discovery itself found nothing this run. That points at "
              "an upstream problem (search/resolve), not narrow criteria.")
        print(f"\n{llm.usage_summary()}")
        return 1

    print("\n→ Verifying liveness (no location/dedup/score filtering applied)…")
    confirmed = verify.filter_open(roles, llm=llm)

    print(f"\nRESULT: {len(confirmed)}/{len(roles)} role(s) confirmed genuinely "
          f"open, unfiltered by your location, title filter, rubric and dedup:\n")
    for r in confirmed:
        print(f"  {r.company} — {r.title}")
        print(f"    location: {r.location or 'unknown'}")
        print(f"    apply:    {r.apply_url}")
        if r.notes:
            print(f"    notes:    {r.notes}")
        print()

    if confirmed:
        print("This confirms the pipeline mechanism works end-to-end: it can "
              "find and verify real open roles. Whether they pass THIS "
              "profile's location, title filter, rubric and dedup is a separate, "
              "narrower question — see the counts above for how many of "
              "these actually match your targeting and rubric.")
    else:
        print("Discovery found leads but NONE verified as currently open. "
              "That points at stale/closed leads dominating this run, or a "
              "verify.py problem, not narrow profile criteria.")

    print(f"\n{llm.usage_summary()}")
    return 0


def cmd_outreach(args: argparse.Namespace) -> int:
    from job_agent.outreach import run_for_issue
    run_for_issue(args.issue_number, output_file=args.output)
    return 0


def cmd_smoke_test(args: argparse.Namespace) -> int:
    """Run real search angle(s) end-to-end and report timing — a fast way to
    prove a tuning change won't blow the per-call timeout, without waiting for
    a full weekly run.

    --angle tests ONE angle in isolation (~$0.10-0.30, ~1-2 min). This can
    only tell you whether that angle's task is inherently too slow — it
    CANNOT catch a slowdown caused by concurrent load, because production
    always fires all angles at once (search.concurrency).

    --concurrent N runs N angles at the SAME TIME, the same way
    discovery._phase1_harvest does in production, so it also tests whether
    concurrent API load pushes individual calls toward the timeout. This is
    the only way to reproduce the actual conditions every real timeout has
    happened under. Costs roughly N x a single-angle run.
    """
    import threading
    import time
    from job_agent import discovery
    from job_agent.llm import LLM

    settings = load_settings(args.profile)
    llm = LLM(settings)
    cfg = settings.profile.get("search", {})
    angles = discovery._build_angles(settings.profile)
    per_angle = int(cfg.get("per_angle", 5))

    if args.concurrent and args.concurrent > 1:
        n = min(args.concurrent, len(angles))
        test_angles = angles[:n]
        print(f"Smoke-testing {n} angles CONCURRENTLY (per_angle={per_angle}, "
              f"effort=low, max_iterations=3) — reproducing production load…")
        results: dict[str, tuple[float, int, str]] = {}
        lock = threading.Lock()

        def worker(angle: str) -> None:
            start = time.monotonic()
            try:
                roles = discovery._search_angle(llm, angle, per_angle, "")
                elapsed = time.monotonic() - start
                status = "TIMED OUT" if not roles and elapsed > 1100 else "ok"
            except Exception as e:
                elapsed = time.monotonic() - start
                roles, status = [], f"error: {type(e).__name__}"
            with lock:
                results[angle] = (elapsed, len(roles), status)

        threads = [threading.Thread(target=worker, args=(a,)) for a in test_angles]
        wall_start = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wall_elapsed = time.monotonic() - wall_start

        timed_out = 0
        for angle, (elapsed, count, status) in sorted(results.items(), key=lambda kv: -kv[1][0]):
            if status != "ok":
                timed_out += 1
            print(f"  [{status:>9}] {elapsed:6.0f}s  {count} lead(s)  {angle[:50]!r}")
        print(f"\nWall clock: {wall_elapsed:.0f}s for {n} concurrent angles "
              f"({timed_out}/{n} timed out or errored)")
        print(f"\n{llm.usage_summary()}")
        return 1 if timed_out else 0

    angle = args.angle or angles[0]
    if angle not in angles:
        print(f"Error: {angle!r} is not a configured angle. Choices: {angles}",
              file=sys.stderr)
        return 1

    print(f"Smoke-testing angle {angle!r} in ISOLATION (per_angle={per_angle}, "
          f"effort=low, max_iterations=3) — use --concurrent N to also test "
          f"under production-like concurrent load…")
    start = time.monotonic()
    roles = discovery._search_angle(llm, angle, per_angle, "")
    elapsed = time.monotonic() - start

    print(f"\n{'PASS' if roles or elapsed < 1100 else 'TIMED OUT'}: "
          f"{elapsed:.0f}s elapsed, {len(roles)} lead(s) returned")
    for r in roles:
        specific = discovery._is_specific_posting(r.apply_url)
        print(f"  [{'ats-url' if specific else 'needs-resolve'}] "
              f"{r.company} — {r.title}")
    print(f"\n{llm.usage_summary()}")

    if elapsed > 900:
        print(f"\nWARNING: {elapsed:.0f}s is within 25% of the 1200s client "
              f"timeout even in isolation — this config is at real risk of "
              f"timing out. (Note: passing here does NOT rule out a "
              f"concurrency-load timeout; use --concurrent N for that.)",
              file=sys.stderr)
        return 1
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    settings = load_settings(args.profile)
    store = Store(settings.db_path)
    apps = store.list_applications(args.status)
    if not apps:
        print("No applications tracked yet.")
        return 0
    for a in apps:
        print(f"  [{a.status:<9}] {a.updated_at[:10]}  "
              f"({a.relevance_score:>3})  {a.title} @ {a.company}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Job Search Agent")
    parser.add_argument(
        "--profile", default=None,
        help="Path to profile YAML (default: config/profile.yaml)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run the full search/apply pipeline")
    p_run.add_argument("--dry-run", action="store_true",
                       help="Discover & score only; take no actions")
    p_run.add_argument("--no-outreach", action="store_true",
                       help="Apply but skip LinkedIn message drafting")
    p_run.set_defaults(func=cmd_run)

    p_out = sub.add_parser("outreach", help="Generate LinkedIn outreach for an applied role")
    p_out.add_argument("--issue-number", type=int, required=True,
                       help="GitHub issue number of the applied role")
    p_out.add_argument("--output", default="outreach_out.md",
                       help="Output file for the comment markdown")
    p_out.set_defaults(func=cmd_outreach)

    p_diag = sub.add_parser(
        "diagnose",
        help="Run discovery+verify with NO location/dedup/score filtering — "
             "isolates infra problems from narrow-criteria zero-yield weeks",
    )
    p_diag.set_defaults(func=cmd_diagnose)

    p_smoke = sub.add_parser(
        "smoke-test",
        help="Run search angle(s) to check timing before a config change goes live",
    )
    p_smoke.add_argument("--angle", default=None,
                         help="Angle to test in isolation (default: first configured angle)")
    p_smoke.add_argument("--concurrent", type=int, default=0,
                         help="Run N angles at the SAME TIME (like production) instead of "
                              "one in isolation — the only way to catch a concurrency-load "
                              "timeout, since isolation testing structurally cannot")
    p_smoke.set_defaults(func=cmd_smoke_test)

    p_list = sub.add_parser("list", help="List tracked applications")
    p_list.add_argument("--status", default=None,
                        help="Filter: surfaced|approved|applied|skipped|failed")
    p_list.set_defaults(func=cmd_list)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
