"""Load environment + profile configuration.

The profile (config/profile.yaml) is the single source of truth about the
user. It's loaded once and cached on the prompt via prompt caching in llm.py.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

DEFAULT_MODEL = "claude-sonnet-4-6"
PROJECT_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class Settings:
    """Runtime settings resolved from environment + profile."""

    anthropic_api_key: str
    model: str
    data_dir: Path
    dedup_months: int
    cv_path: Path | None
    profile: dict[str, Any] = field(default_factory=dict)
    profile_path: Path | None = None

    # Email notifications (used by scheduled runs to tell you what was found).
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    notify_from: str = ""
    notify_to: str = ""

    @property
    def notify_enabled(self) -> bool:
        """Email is configured when we have credentials and a recipient."""
        return bool(self.smtp_user and self.smtp_password and self.notify_to)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "applications.db"

    @property
    def browser_state_path(self) -> Path:
        # Persisted browser context so LinkedIn / sites stay logged in.
        return self.data_dir / "browser_state"

    @property
    def min_relevance_score(self) -> int:
        return int(self.profile.get("search", {}).get("min_relevance_score", 70))

    @property
    def max_results_per_run(self) -> int:
        return int(self.profile.get("search", {}).get("max_results_per_run", 10))

    def profile_brief(self) -> str:
        """A stable, human-readable rendering of the profile for the LLM.

        Kept deterministic (sorted keys) so it caches cleanly as a prompt prefix.
        """
        return yaml.safe_dump(self.profile, sort_keys=True, default_flow_style=False)


def _resolve_cv_path(env_cv: str | None, profile: dict[str, Any]) -> Path | None:
    raw = env_cv or profile.get("identity", {}).get("cv_path")
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = (PROJECT_ROOT / p).resolve()
    return p


def load_settings(profile_path: str | os.PathLike[str] | None = None) -> Settings:
    """Load settings from .env and the YAML profile.

    Raises a clear error if required pieces are missing so first-run setup
    is obvious.
    """
    load_dotenv(PROJECT_ROOT / ".env")

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. Copy .env.example to .env and add your key."
        )

    if profile_path is None:
        profile_path = PROJECT_ROOT / "config" / "profile.yaml"
    profile_path = Path(profile_path)
    if not profile_path.exists():
        raise RuntimeError(
            f"Profile not found at {profile_path}. "
            "Copy config/profile.example.yaml to config/profile.yaml and edit it."
        )
    profile = yaml.safe_load(profile_path.read_text()) or {}

    data_dir = Path(os.environ.get("JOB_AGENT_DATA_DIR", PROJECT_ROOT / "data"))
    data_dir.mkdir(parents=True, exist_ok=True)

    smtp_user = os.environ.get("SMTP_USER", "")
    return Settings(
        anthropic_api_key=api_key,
        model=os.environ.get("JOB_AGENT_MODEL", DEFAULT_MODEL),
        data_dir=data_dir,
        dedup_months=int(os.environ.get("JOB_AGENT_DEDUP_MONTHS", "6")),
        cv_path=_resolve_cv_path(os.environ.get("JOB_AGENT_CV_PATH"), profile),
        profile=profile,
        profile_path=profile_path,
        smtp_host=os.environ.get("SMTP_HOST", "smtp.gmail.com"),
        smtp_port=int(os.environ.get("SMTP_PORT", "587")),
        smtp_user=smtp_user,
        smtp_password=os.environ.get("SMTP_PASSWORD", ""),
        # Default From/To to the SMTP account so single-account Gmail use
        # works with just SMTP_USER + SMTP_PASSWORD set.
        notify_from=os.environ.get("NOTIFY_FROM", smtp_user),
        notify_to=os.environ.get("NOTIFY_TO", smtp_user),
    )
