"""Email notifications via SMTP.

Used mainly by scheduled (`--dry-run`) runs so you get a digest of the roles
the agent surfaced and know to come do the interactive apply step. Works from
a local cron job (no MCP / external service needed).

Configure via .env:
  SMTP_USER, SMTP_PASSWORD   (for Gmail, use an App Password, not your login)
  NOTIFY_TO                  (recipient; defaults to SMTP_USER)
  SMTP_HOST / SMTP_PORT      (default smtp.gmail.com:587)
"""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage

from .config import Settings
from .models import Role


def send_email(settings: Settings, subject: str, body: str) -> bool:
    """Send a plain-text email. Returns True on success, False otherwise.

    Never raises — a failed notification must not break a pipeline run.
    """
    if not settings.notify_enabled:
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.notify_from or settings.smtp_user
    msg["To"] = settings.notify_to
    msg.set_content(body)

    try:
        context = ssl.create_default_context()
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
            server.starttls(context=context)
            server.login(settings.smtp_user, settings.smtp_password)
            server.send_message(msg)
        return True
    except Exception as e:  # network, auth, etc. — report, don't crash
        print(f"  (notification failed: {e})")
        return False


def format_digest(roles: list[Role], dedup_months: int) -> str:
    """Human-readable email body summarizing surfaced roles."""
    lines = [
        f"Your job-search agent surfaced {len(roles)} new role(s) "
        f"(excluding anything seen in the last {dedup_months} months).",
        "",
        "Open an **Apply** link below to apply on the company's own site. "
        "Close this issue once you've worked through it.",
        "",
    ]
    for r in roles:
        lines.append(f"[{r.relevance_score:>3}] {r.title} @ {r.company}")
        if r.location:
            lines.append(f"      {r.location}")
        if r.rationale:
            lines.append(f"      Why: {r.rationale}")
        lines.append(f"      Apply: {r.apply_url}")
        lines.append("")
    return "\n".join(lines)


def notify_digest(settings: Settings, roles: list[Role]) -> None:
    """Send the surfaced-roles digest if email is configured."""
    if not roles or not settings.notify_enabled:
        return
    subject = f"[Job Agent] {len(roles)} new role(s) to review"
    if send_email(settings, subject, format_digest(roles, settings.dedup_months)):
        print(f"  → emailed digest to {settings.notify_to}")
