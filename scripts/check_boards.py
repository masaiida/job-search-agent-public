#!/usr/bin/env python3
"""Audit every ATS board token in config/boards.yaml.

One run read thousands of postings from barely a third of the registered
boards. The rest returned nothing, and the run log cannot say why: "wrong token", "token
belongs to a different ATS" and "this board genuinely has no open roles"
all look identical from inside a crawl that skips failures silently.

That distinction is the whole point. A board under the wrong ATS is a
one-word fix that adds hundreds of postings to the deterministic half of
discovery — the half that costs nothing, cannot be rate-limited, and never
invents a URL. Guessing at it is how a registry ends up mostly dead entries
in the first place, so this probes instead: every token is tried against ALL THREE
ATS APIs, and the report says which of the three answered.

Run it from CI (boards are not reachable from every environment):
    python scripts/check_boards.py

Exit code is 1 when anything is wrong, so a workflow can gate on it.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent import boards  # noqa: E402

_ATS = ("greenhouse", "lever", "ashby")


_ENDPOINT = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{t}/jobs",
    "lever": "https://api.lever.co/v0/postings/{t}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{t}",
}


def probe(ats: str, token: str, timeout: float = 20.0) -> int | None:
    """Number of postings `token` returns on `ats`, or None if it does not resolve.

    0 and None are deliberately different, and that is why this does not reuse
    boards._READERS: those return [] for a 404 and [] for a board with no open
    roles alike, which is exactly the ambiguity this script exists to remove.
    A board that answers 200 with an empty list is registered correctly and is
    simply hiring nobody today — not something to "fix".
    """
    url = _ENDPOINT[ats].format(t=token)
    try:
        with boards._client(timeout) as c:
            r = c.get(url)
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception:
        return None
    jobs = data if isinstance(data, list) else (data or {}).get("jobs")
    return len(jobs) if isinstance(jobs, list) else None


def audit(registry: dict[str, list[str]], timeout: float = 20.0,
          workers: int = 16) -> list[dict]:
    """Probe every (registered ATS, token) pair against all three ATSs."""
    pairs = [(ats, t) for ats, tokens in registry.items() for t in tokens]
    results: list[dict] = []

    def one(pair):
        ats, token = pair
        found = {a: probe(a, token, timeout) for a in _ATS}
        return {"registered": ats, "token": token, "found": found}

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for r in pool.map(one, pairs):
            results.append(r)
    return sorted(results, key=lambda r: (r["registered"], r["token"]))


def classify(row: dict) -> str:
    """ok | empty | wrong-ats | dead"""
    found, reg = row["found"], row["registered"]
    if found[reg]:
        return "ok"
    # Checked before "empty": a token that answers 200-with-no-jobs where it is
    # registered but has real postings on another ATS is misfiled, not idle.
    if any(found[a] for a in _ATS if a != reg):
        return "wrong-ats"
    if found[reg] == 0:
        return "empty"
    return "dead"


def report(rows: list[dict]) -> tuple[str, int]:
    """Markdown report plus the count of rows that need a human edit."""
    buckets: dict[str, list[dict]] = {"ok": [], "empty": [], "wrong-ats": [], "dead": []}
    for r in rows:
        buckets[classify(r)].append(r)

    out = [f"# Board registry audit — {len(rows)} token(s)", ""]
    out.append(f"- **{len(buckets['ok'])}** resolving with open roles")
    out.append(f"- **{len(buckets['empty'])}** resolving but hiring nobody right now (fine)")
    out.append(f"- **{len(buckets['wrong-ats'])}** registered under the WRONG ATS (fix these)")
    out.append(f"- **{len(buckets['dead'])}** not found on any ATS (bad token — fix or drop)")
    out.append("")

    if buckets["wrong-ats"]:
        out += ["## Registered under the wrong ATS", "",
                "Move each of these to the ATS named on the right.", ""]
        for r in buckets["wrong-ats"]:
            right = [f"{a} ({r['found'][a]} jobs)" for a in _ATS if a != r["registered"]
                     and r["found"][a]]
            out.append(f"- `{r['token']}`: listed under **{r['registered']}**, "
                       f"actually on **{', '.join(right)}**")
        out.append("")

    if buckets["dead"]:
        out += ["## Not found on any ATS", "",
                "The slug is wrong, the company moved ATS, or the board is private. "
                "Find one live posting on the company's careers page and copy the "
                "slug out of its URL — or drop the entry.", ""]
        for r in buckets["dead"]:
            out.append(f"- `{r['registered']}: {r['token']}`")
        out.append("")

    if buckets["ok"]:
        out += ["## Resolving", ""]
        for r in buckets["ok"]:
            out.append(f"- `{r['registered']}: {r['token']}` — {r['found'][r['registered']]}")
        out.append("")

    if buckets["empty"]:
        out += ["## Resolving, no open roles today", "",
                ", ".join(f"`{r['registered']}:{r['token']}`" for r in buckets["empty"]), ""]

    return "\n".join(out), len(buckets["wrong-ats"]) + len(buckets["dead"])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--out", help="also write the report to this file")
    args = ap.parse_args()

    registry = boards.load_registry()
    if not registry:
        print("no registry found at config/boards.yaml", file=sys.stderr)
        return 1

    text, broken = report(audit(registry, timeout=args.timeout))
    print(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
