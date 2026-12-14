"""SQLite persistence + 6-month dedup tracking.

Tracks every role we surface/apply to so we never resurface a role applied
to within the look-back window (default 6 months).
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from .models import Application, Contact, Role

_SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
    fingerprint     TEXT PRIMARY KEY,
    company         TEXT NOT NULL,
    title           TEXT NOT NULL,
    apply_url       TEXT,
    status          TEXT NOT NULL,
    relevance_score INTEGER DEFAULT 0,
    notes           TEXT DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    -- The ATS's own posting id (e.g. "gh:7000000101"). Survives an employer
    -- retitling a posting, which company+title identity does not.
    ats_key         TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS contacts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint     TEXT,           -- related role fingerprint, if any
    name            TEXT NOT NULL,
    title           TEXT,
    company         TEXT,
    linkedin_url    TEXT,
    reason          TEXT,
    draft_message   TEXT,
    status          TEXT NOT NULL,  -- drafted | sent | skipped
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL
);
"""


class Store:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(_SCHEMA)
            self._migrate(c)

    @staticmethod
    def _migrate(c: sqlite3.Connection) -> None:
        """Add columns to a database created by an earlier version.

        _SCHEMA is CREATE TABLE IF NOT EXISTS, so it never alters a table that
        already exists — the committed data/*.sqlite3 carries months of
        decisions and must not be rebuilt to gain a column.
        """
        cols = {r["name"] for r in c.execute("PRAGMA table_info(applications)")}
        if "ats_key" not in cols:
            c.execute("ALTER TABLE applications ADD COLUMN ats_key TEXT DEFAULT ''")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ---- dedup ----

    def recent_fingerprints(self, months: int) -> set[str]:
        """Fingerprints of roles touched within the look-back window.

        Only counts roles we actually engaged with (approved/applied), plus
        anything surfaced recently, so we don't keep re-showing the same lead.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=months * 30)).isoformat()
        with self._conn() as c:
            rows = c.execute(
                "SELECT fingerprint FROM applications WHERE updated_at >= ?",
                (cutoff,),
            ).fetchall()
        return {r["fingerprint"] for r in rows}

    @staticmethod
    def _norm_key(company: str, title: str) -> str:
        norm = lambda s: re.sub(r"[^a-z0-9]+", "", (s or "").lower())  # noqa: E731
        return f"{norm(company)}::{norm(title)}"

    def recent_dedup_keys(self, months: int) -> set[str]:
        """Punctuation-insensitive dedup keys for recently-touched roles."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=months * 30)).isoformat()
        with self._conn() as c:
            rows = c.execute(
                "SELECT company, title FROM applications WHERE updated_at >= ?",
                (cutoff,),
            ).fetchall()
        return {self._norm_key(r["company"], r["title"]) for r in rows}

    def recent_ats_keys(self, months: int) -> set[str]:
        """ATS posting ids for recently-touched roles.

        Backfilled from apply_url rather than read from the column alone, so
        rows written before ats_key existed — including every decision the
        user has already recorded — participate immediately.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=months * 30)).isoformat()
        with self._conn() as c:
            rows = c.execute(
                "SELECT ats_key, apply_url FROM applications WHERE updated_at >= ?",
                (cutoff,),
            ).fetchall()
        keys = set()
        for r in rows:
            key = r["ats_key"] or Role(company="", title="",
                                       apply_url=r["apply_url"] or "").ats_key
            if key:
                keys.add(key)
        return keys

    def filter_new_roles(self, roles: list[Role], months: int) -> list[Role]:
        """Drop roles already seen recently — by fingerprint, title key, OR posting id.

        The normalized key catches reposts whose title differs only in spacing
        or punctuation. The posting id catches the opposite case: the employer
        edits the title of a posting that keeps its URL, which once resurfaced
        two roles the user had explicitly rejected.
        """
        seen_fp = self.recent_fingerprints(months)
        seen_key = self.recent_dedup_keys(months)
        seen_ats = self.recent_ats_keys(months)
        out: list[Role] = []
        for r in roles:
            if r.fingerprint in seen_fp or r.dedup_key in seen_key:
                continue
            if r.ats_key and r.ats_key in seen_ats:
                continue
            out.append(r)
        return out

    # ---- applications ----

    def upsert_application(self, app: Application) -> None:
        app.updated_at = datetime.now(timezone.utc).isoformat()
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO applications
                    (fingerprint, company, title, apply_url, status,
                     relevance_score, notes, created_at, updated_at, ats_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    status=excluded.status,
                    relevance_score=excluded.relevance_score,
                    notes=excluded.notes,
                    updated_at=excluded.updated_at,
                    ats_key=excluded.ats_key
                """,
                (
                    app.fingerprint, app.company, app.title, app.apply_url,
                    app.status, app.relevance_score, app.notes,
                    app.created_at, app.updated_at,
                    Role(company=app.company, title=app.title,
                         apply_url=app.apply_url or "").ats_key,
                ),
            )

    def record_role(self, role: Role, status: str, notes: str = "") -> Application:
        app = Application(
            fingerprint=role.fingerprint,
            company=role.company,
            title=role.title,
            apply_url=role.apply_url,
            status=status,
            relevance_score=role.relevance_score,
            notes=notes,
        )
        self.upsert_application(app)
        return app

    def record_decision(self, fingerprint: str, decision: str, reason: str = "") -> None:
        """Apply a user decision (applied/rejected/dismissed) to a known role.

        Updates the existing row by fingerprint so the role is excluded from
        future surfacing. No-op if we have no record of that fingerprint.
        """
        from datetime import datetime, timezone

        note = f"{decision}" + (f": {reason}" if reason else "")
        with self._conn() as c:
            c.execute(
                """
                UPDATE applications
                   SET status = ?, notes = ?, updated_at = ?
                 WHERE fingerprint = ?
                """,
                (decision, note, datetime.now(timezone.utc).isoformat(), fingerprint),
            )

    def list_applications(self, status: str | None = None) -> list[Application]:
        q = "SELECT * FROM applications"
        params: tuple = ()
        if status:
            q += " WHERE status = ?"
            params = (status,)
        q += " ORDER BY updated_at DESC"
        with self._conn() as c:
            rows = c.execute(q, params).fetchall()
        return [
            Application(
                fingerprint=r["fingerprint"], company=r["company"], title=r["title"],
                apply_url=r["apply_url"], status=r["status"],
                relevance_score=r["relevance_score"], notes=r["notes"],
                created_at=r["created_at"], updated_at=r["updated_at"],
            )
            for r in rows
        ]

    # ---- meta (small persisted counters/flags, e.g. angle-rotation state) ----

    def get_meta(self, key: str, default: str = "") -> str:
        with self._conn() as c:
            row = c.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def next_rotation_index(self, key: str, n_groups: int) -> int:
        """Return the next 0-indexed rotation slot for `key` and advance it.

        Driven by an explicit counter rather than calendar math, since the run
        cadence isn't fixed (a weekly external dispatcher today, possibly
        something else later) — the index just needs to advance by one each
        time discovery actually runs, so the full angle set is covered every
        `n_groups` runs regardless of how often or how regularly runs happen.
        """
        current = int(self.get_meta(key, "0") or "0")
        idx = current % n_groups
        self.set_meta(key, str(current + 1))
        return idx

    # ---- contacts ----

    def record_contact(self, contact: Contact, status: str, fingerprint: str = "") -> None:
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO contacts
                    (fingerprint, name, title, company, linkedin_url, reason,
                     draft_message, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fingerprint, contact.name, contact.title, contact.company,
                    contact.linkedin_url, contact.reason, contact.draft_message,
                    status, datetime.now(timezone.utc).isoformat(),
                ),
            )
