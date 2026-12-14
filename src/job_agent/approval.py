"""Human-in-the-loop approval prompts (CLI)."""

from __future__ import annotations

from .models import Contact, Role


def _ask(prompt: str, choices: tuple[str, ...], default: str) -> str:
    opts = "/".join(c if c != default else c.upper() for c in choices)
    while True:
        ans = input(f"{prompt} [{opts}]: ").strip().lower()
        if not ans:
            return default
        if ans in choices:
            return ans
        # allow first-letter shortcuts
        for c in choices:
            if c.startswith(ans):
                return c
        print(f"  Please choose one of: {', '.join(choices)}")


def confirm_apply(role: Role) -> bool:
    print("\n" + "=" * 70)
    print(f"  {role.title} @ {role.company}   (score: {role.relevance_score})")
    print(f"  {role.location}")
    if role.rationale:
        print(f"  Why: {role.rationale}")
    print(f"  Apply: {role.apply_url}")
    if role.description:
        print(f"  {role.description}")
    return _ask("  Apply to this role?", ("yes", "no"), "no") == "yes"


def confirm_send_message(role: Role, contact: Contact) -> bool:
    print("\n  ── LinkedIn outreach ─────────────────────────────────────────")
    print(f"  Contact: {contact.name} — {contact.title} @ {contact.company}")
    if contact.linkedin_url:
        print(f"  Profile: {contact.linkedin_url}")
    if contact.reason:
        print(f"  Why:     {contact.reason}")
    print("  Draft message:")
    for line in contact.draft_message.splitlines() or [contact.draft_message]:
        print(f"    {line}")
    # Draft-only design: we never auto-send. This records your intent and,
    # if 'yes', surfaces the message for you to copy/paste & send yourself.
    return _ask("  Mark this message as ready to send?", ("yes", "no"), "no") == "yes"
