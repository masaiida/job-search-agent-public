"""Semi-automated application submission via Playwright.

Design: the agent opens the company's application page in a real (headed)
browser, best-effort pre-fills common fields from the profile, and attaches
the CV. It then hands control to the user to review and click submit. This is
robust across the many different ATS layouts (Greenhouse, Lever, Workday,
Ashby, ...) precisely because the human does the final, irreversible step.

The browser context is persisted to data/browser_state so logins (and any
SSO) carry across runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings
from .models import Role

# Map common field intents to the profile values and the label/name/
# placeholder substrings we look for. Matching is case-insensitive.
_FIELD_HINTS: list[tuple[str, list[str]]] = [
    ("full_name", ["full name", "your name", "name"]),
    ("first_name", ["first name", "given name"]),
    ("last_name", ["last name", "family name", "surname"]),
    ("email", ["email", "e-mail"]),
    ("phone", ["phone", "mobile", "telephone"]),
    ("location", ["location", "city", "where are you based"]),
    ("linkedin_url", ["linkedin"]),
    ("portfolio_url", ["portfolio", "website", "personal site"]),
    ("github_url", ["github"]),
]


@dataclass
class ApplyResult:
    status: str          # applied | skipped | failed
    notes: str = ""


def _identity_values(settings: Settings) -> dict[str, str]:
    ident = settings.profile.get("identity", {})
    full = str(ident.get("full_name", "")).strip()
    first, _, last = full.partition(" ")
    values = {
        "full_name": full,
        "first_name": first,
        "last_name": last,
        "email": str(ident.get("email", "")),
        "phone": str(ident.get("phone", "")),
        "location": str(ident.get("location", "")),
        "linkedin_url": str(ident.get("linkedin_url", "")),
        "portfolio_url": str(ident.get("portfolio_url", "")),
        "github_url": str(ident.get("github_url", "")),
    }
    return {k: v for k, v in values.items() if v}


def _value_for(intent: str, values: dict[str, str]) -> str | None:
    return values.get(intent)


def _try_fill(page: Any, values: dict[str, str]) -> list[str]:
    """Best-effort fill of visible text inputs. Returns labels filled."""
    filled: list[str] = []
    inputs = page.query_selector_all(
        "input[type='text'], input[type='email'], input[type='tel'], "
        "input:not([type]), textarea"
    )
    for el in inputs:
        try:
            if not el.is_visible() or not el.is_editable():
                continue
            if (el.input_value() or "").strip():
                continue  # don't clobber pre-filled values
            descriptor = " ".join(
                filter(
                    None,
                    [
                        el.get_attribute("name") or "",
                        el.get_attribute("id") or "",
                        el.get_attribute("placeholder") or "",
                        el.get_attribute("aria-label") or "",
                    ],
                )
            ).lower()
            for intent, hints in _FIELD_HINTS:
                if any(h in descriptor for h in hints):
                    val = _value_for(intent, values)
                    if val:
                        el.fill(val)
                        filled.append(intent)
                    break
        except Exception:
            continue  # any single field failing must not abort the run
    return filled


def _try_attach_cv(page: Any, cv_path: Path) -> bool:
    """Attach the CV to the first file input we find."""
    file_inputs = page.query_selector_all("input[type='file']")
    for el in file_inputs:
        try:
            el.set_input_files(str(cv_path))
            return True
        except Exception:
            continue
    return False


def prepare_application(settings: Settings, role: Role) -> ApplyResult:
    """Open the application page, pre-fill, and wait for the user to submit.

    Requires a display (headed browser). Returns the user's verdict.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return ApplyResult(
            "failed",
            "Playwright not installed. Run: pip install playwright && playwright install chromium",
        )

    values = _identity_values(settings)
    cv_path = settings.cv_path
    state_dir = settings.browser_state_path
    state_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(state_dir),
            headless=False,
            accept_downloads=True,
        )
        page = context.pages[0] if context.pages else context.new_page()
        try:
            page.goto(role.apply_url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            context.close()
            return ApplyResult("failed", f"Could not open {role.apply_url}: {e}")

        filled = _try_fill(page, values)
        cv_attached = False
        if cv_path and cv_path.exists():
            cv_attached = _try_attach_cv(page, cv_path)

        print("\n  Browser is open with the application page.")
        print(f"  Pre-filled fields: {', '.join(filled) if filled else 'none (fill manually)'}")
        if cv_path and not cv_path.exists():
            print(f"  CV not found at {cv_path} — attach it manually.")
        elif cv_attached:
            print("  CV attached.")
        elif cv_path:
            print("  Could not find a file input — attach the CV manually.")
        print("  Review every field, then SUBMIT in the browser yourself.")
        verdict = input("  When done, type 'applied', 'skipped', or 'failed': ").strip().lower()
        context.close()

    if verdict not in {"applied", "skipped", "failed"}:
        verdict = "skipped"
    return ApplyResult(verdict, f"pre-filled: {filled}; cv_attached: {cv_attached}")
