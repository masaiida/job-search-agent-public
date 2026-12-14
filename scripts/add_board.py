#!/usr/bin/env python3
"""Paste a job-posting URL, get the board slug for config/boards.yaml.

The registry ships empty, and the hard part of filling it is not deciding
which companies to watch but finding the exact token each ATS uses for them.
The token is in the URL of any live posting. This reads it out:

    python scripts/add_board.py https://job-boards.greenhouse.io/acme/jobs/123
    python scripts/add_board.py URL [URL ...] --add     # also write boards.yaml
    python scripts/add_board.py URL --check             # also probe the ATS API

What it can read: Greenhouse, Lever and Ashby, the three ATSs with free public
board APIs. Anything else (Workday, SmartRecruiters, iCIMS, a bespoke careers
page) has no API this agent can read, so the script says so rather than
inventing a slug. Those companies are still found by the web-search half of
discovery.

A company-hosted careers page that embeds Greenhouse (`?gh_jid=123` on the
company's own domain) does not carry the slug at all. The script guesses one
from the domain and marks it UNVERIFIED. Do not trust a guess: run with
--check where the ATS APIs are reachable, or push and read the Board audit
workflow, which probes every token against all three ATSs. A wrong slug fails
silently in the weekly crawl, which is exactly why the audit exists.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

_ROOT = Path(__file__).resolve().parents[1]
_REGISTRY = _ROOT / "config" / "boards.yaml"
_ATS = ("greenhouse", "lever", "ashby")

# Path segments that sit where a slug would but are not one.
_NOT_A_SLUG = {"embed", "jobs", "job", "v1", "boards", "posting-api", "job-board"}

_GH_HOSTS = re.compile(r"(^|\.)(job-boards|boards)(\.eu)?\.greenhouse\.io$")
_GH_API = re.compile(r"^boards-api(\.eu)?\.greenhouse\.io$")
_LEVER_HOSTS = re.compile(r"^jobs(\.eu)?\.lever\.co$")
_ASHBY_HOSTS = re.compile(r"^jobs\.ashbyhq\.com$")
_KNOWN_ELSEWHERE = {
    "myworkdayjobs.com": "Workday",
    "smartrecruiters.com": "SmartRecruiters",
    "icims.com": "iCIMS",
    "workable.com": "Workable",
    "bamboohr.com": "BambooHR",
    "jobvite.com": "Jobvite",
    "taleo.net": "Taleo",
    "successfactors.com": "SuccessFactors",
    "linkedin.com": "LinkedIn (a job board, not the company's ATS)",
    "indeed.com": "Indeed (a job board, not the company's ATS)",
}


def _clean(slug: str) -> str:
    return slug.strip().lower()


def parse(url: str) -> dict:
    """Read the ATS and board slug out of one posting URL. No network.

    Returns {"ats", "slug", "certain", "note"}. `ats` is None when the URL is
    not one of the three readable ATSs. `certain` is False when the slug was
    guessed from a company domain rather than read from the URL.
    """
    raw = (url or "").strip()
    if not raw:
        return {"ats": None, "slug": "", "certain": False, "note": "empty input"}
    if "://" not in raw:
        raw = "https://" + raw
    u = urlparse(raw)
    host = u.netloc.lower().split(":")[0]
    parts = [p for p in u.path.split("/") if p]
    query = parse_qs(u.query)

    if _GH_HOSTS.search(host):
        # boards.greenhouse.io/embed/job_app?for=acme&token=123
        if query.get("for"):
            return _ok("greenhouse", query["for"][0])
        if parts and parts[0].lower() not in _NOT_A_SLUG:
            return _ok("greenhouse", parts[0])
        return _no("a Greenhouse URL with no board slug in it")
    if _GH_API.search(host):
        # boards-api.greenhouse.io/v1/boards/acme/jobs
        if len(parts) >= 3 and parts[0] == "v1" and parts[1] == "boards":
            return _ok("greenhouse", parts[2])
        return _no("a Greenhouse API URL with no board slug in it")
    if _LEVER_HOSTS.search(host):
        if parts:
            return _ok("lever", parts[0])
        return _no("a Lever URL with no company slug in it")
    if _ASHBY_HOSTS.search(host):
        if parts:
            return _ok("ashby", parts[0])
        return _no("an Ashby URL with no company slug in it")
    if host == "api.lever.co" and len(parts) >= 3 and parts[1] == "postings":
        return _ok("lever", parts[2])
    if host == "api.ashbyhq.com" and len(parts) >= 3 and parts[1] == "job-board":
        return _ok("ashby", parts[2])

    if query.get("gh_jid"):
        guess = query["source"][0] if query.get("source") else _slug_from_domain(host)
        return {"ats": "greenhouse", "slug": _clean(guess), "certain": False,
                "note": "company-hosted Greenhouse embed; slug GUESSED from the "
                        "domain. Verify it before relying on it."}
    if query.get("ashby_jid"):
        return {"ats": "ashby", "slug": _clean(_slug_from_domain(host)),
                "certain": False,
                "note": "company-hosted Ashby embed; slug GUESSED from the "
                        "domain. Verify it before relying on it."}

    for suffix, name in _KNOWN_ELSEWHERE.items():
        if host == suffix or host.endswith("." + suffix):
            return _no(f"{name}: no public board API this agent can read. "
                       "Web search still covers it.")
    return _no("not a Greenhouse, Lever or Ashby URL. Open one specific posting "
               "on the company's careers page and paste the URL it lands on.")


def _ok(ats: str, slug: str) -> dict:
    return {"ats": ats, "slug": _clean(slug), "certain": True, "note": ""}


def _no(note: str) -> dict:
    return {"ats": None, "slug": "", "certain": False, "note": note}


def _slug_from_domain(host: str) -> str:
    host = re.sub(r"^(www|jobs|careers|boards|job-boards)\.", "", host)
    return re.sub(r"\.[a-z.]+$", "", host).replace(".", "").replace("-", "")


def add_to_registry(text: str, ats: str, slug: str) -> tuple[str, bool]:
    """Return (new boards.yaml text, changed?). Comments are kept.

    Edits the text rather than round-tripping through a YAML library, because
    the file's comments are the setup instructions and a plain yaml.dump
    would throw all of them away.
    """
    import yaml

    data = yaml.safe_load(text) or {}
    if any(slug in (data.get(a) or []) for a in _ATS):
        return text, False
    lines = text.splitlines(keepends=True)
    key = re.compile(rf"^{ats}:\s*(\[\s*\])?\s*(#.*)?$")
    for i, line in enumerate(lines):
        if not key.match(line.rstrip("\n")):
            continue
        if "[" in line:                       # "greenhouse: []" -> block list
            lines[i] = f"{ats}:\n  - {slug}\n"
            return "".join(lines), True
        j = i + 1                             # append after the last item
        while j < len(lines) and re.match(r"^\s+-\s+\S", lines[j]):
            j += 1
        lines.insert(j, f"  - {slug}\n")
        return "".join(lines), True
    if text and not text.endswith("\n"):
        text += "\n"
    return text + f"\n{ats}:\n  - {slug}\n", True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Read the board slug out of a job-posting URL.")
    ap.add_argument("urls", nargs="+", help="one or more posting URLs")
    ap.add_argument("--add", action="store_true",
                    help="add each CERTAIN slug to config/boards.yaml")
    ap.add_argument("--check", action="store_true",
                    help="probe the ATS API to confirm the slug resolves "
                         "(needs network access to the ATS)")
    ap.add_argument("--registry", default=str(_REGISTRY), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    probe = None
    if args.check:
        sys.path.insert(0, str(_ROOT / "scripts"))
        sys.path.insert(0, str(_ROOT / "src"))
        from check_boards import probe  # noqa: E402

    registry = Path(args.registry)
    failures = 0
    for url in args.urls:
        r = parse(url)
        if not r["ats"]:
            failures += 1
            print(f"✗ {url}\n    {r['note']}")
            continue
        tag = "" if r["certain"] else "   (UNVERIFIED GUESS)"
        print(f"✓ {url}\n    {r['ats']}: {r['slug']}{tag}")
        if r["note"]:
            print(f"    {r['note']}")
        if probe is not None:
            n = probe(r["ats"], r["slug"])
            if n is None:
                print("    check: does NOT resolve on that ATS (or the API was "
                      "unreachable from here). Do not add it on this basis.")
            else:
                print(f"    check: resolves, {n} open posting(s) today")
        if args.add:
            if not r["certain"]:
                print("    not added: a guessed slug goes in by hand, after "
                      "you have verified it")
                continue
            text = registry.read_text(encoding="utf-8") if registry.exists() else ""
            new, changed = add_to_registry(text, r["ats"], r["slug"])
            if changed:
                registry.write_text(new, encoding="utf-8")
                print(f"    added to {registry.name}")
            else:
                print(f"    already in {registry.name} (under this or another ATS)")
    if args.add:
        print("\nNext: commit config/boards.yaml and read the Board audit "
              "workflow's report, which checks every slug against all three ATSs.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
