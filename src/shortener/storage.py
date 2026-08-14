"""Persistence layer.

A narrow :class:`LinkRepository` protocol keeps the service logic independent of
the storage engine. Two implementations ship:

``SqliteLinkRepository``
    Durable default. Uses WAL mode for concurrent readers, and relies on a
    UNIQUE constraint for code allocation so two racing writers cannot both
    claim the same code -- correctness comes from the database, not from a
    check-then-write in Python.

``InMemoryLinkRepository``
    Used by fast unit tests and by the orchestrator's smoke checks. Guarded by
    a lock so it behaves like the SQLite one under concurrency.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Protocol

from .models import ClickEvent, Link, from_iso, to_iso, utcnow


class DuplicateCodeError(Exception):
    """Raised by repositories when a code is already taken."""


class LinkRepository(Protocol):
    def insert(self, link: Link) -> Link: ...
    def get(self, code: str) -> Link | None: ...
    def find_by_idempotency_key(self, key: str) -> Link | None: ...
    def soft_delete(self, code: str, when: datetime) -> bool: ...
    def record_click(self, event: ClickEvent) -> None: ...
    def clicks_for(self, code: str) -> list[ClickEvent]: ...
    def count_links(self) -> int: ...
    def healthcheck(self) -> None: ...


# --------------------------------------------------------------------------
# SQLite
# --------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS links (
    code             TEXT PRIMARY KEY,
    target_url       TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    expires_at       TEXT,
    deleted_at       TEXT,
    owner            TEXT NOT NULL DEFAULT 'anonymous',
    idempotency_key  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_links_idempotency
    ON links(idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS clicks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    code              TEXT NOT NULL,
    occurred_at       TEXT NOT NULL,
    referrer_host     TEXT,
    user_agent_family TEXT NOT NULL,
    visitor_hash      TEXT NOT NULL,
    FOREIGN KEY(code) REFERENCES links(code)
);
CREATE INDEX IF NOT EXISTS idx_clicks_code ON clicks(code);
CREATE INDEX IF NOT EXISTS idx_clicks_occurred ON clicks(code, occurred_at);
"""


class SqliteLinkRepository:
    """SQLite-backed repository.

    A connection is opened per operation. That is deliberately simple rather
    than fast: it sidesteps cross-thread connection sharing entirely, and the
    prototype's write volume is far below where pooling would matter. The
    trade-off is recorded in docs/architecture.md.
    """

    def __init__(self, path: str) -> None:
        self._path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _migrate(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    # -- links ------------------------------------------------------------

    def insert(self, link: Link) -> Link:
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO links
                        (code, target_url, created_at, expires_at, deleted_at, owner, idempotency_key)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        link.code,
                        link.target_url,
                        to_iso(link.created_at),
                        to_iso(link.expires_at),
                        to_iso(link.deleted_at),
                        link.owner,
                        link.idempotency_key,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateCodeError(str(exc)) from exc
        return link

    def get(self, code: str) -> Link | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM links WHERE code = ?", (code,)).fetchone()
        return _row_to_link(row) if row else None

    def find_by_idempotency_key(self, key: str) -> Link | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM links WHERE idempotency_key = ?", (key,)
            ).fetchone()
        return _row_to_link(row) if row else None

    def soft_delete(self, code: str, when: datetime) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE links SET deleted_at = ? WHERE code = ? AND deleted_at IS NULL",
                (to_iso(when), code),
            )
        return cursor.rowcount > 0

    def count_links(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])

    # -- clicks -----------------------------------------------------------

    def record_click(self, event: ClickEvent) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO clicks (code, occurred_at, referrer_host, user_agent_family, visitor_hash)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    event.code,
                    to_iso(event.occurred_at),
                    event.referrer_host,
                    event.user_agent_family,
                    event.visitor_hash,
                ),
            )

    def clicks_for(self, code: str) -> list[ClickEvent]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM clicks WHERE code = ? ORDER BY occurred_at ASC", (code,)
            ).fetchall()
        return [
            ClickEvent(
                code=row["code"],
                occurred_at=from_iso(row["occurred_at"]) or utcnow(),
                referrer_host=row["referrer_host"],
                user_agent_family=row["user_agent_family"],
                visitor_hash=row["visitor_hash"],
            )
            for row in rows
        ]

    def healthcheck(self) -> None:
        with self._connect() as conn:
            conn.execute("SELECT 1").fetchone()


def _row_to_link(row: sqlite3.Row) -> Link:
    return Link(
        code=row["code"],
        target_url=row["target_url"],
        created_at=from_iso(row["created_at"]) or utcnow(),
        expires_at=from_iso(row["expires_at"]),
        deleted_at=from_iso(row["deleted_at"]),
        owner=row["owner"],
        idempotency_key=row["idempotency_key"],
    )


# --------------------------------------------------------------------------
# In-memory
# --------------------------------------------------------------------------


class InMemoryLinkRepository:
    """Thread-safe dictionary-backed repository for tests and smoke checks."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._links: dict[str, Link] = {}
        self._by_key: dict[str, str] = {}
        self._clicks: list[ClickEvent] = []

    def insert(self, link: Link) -> Link:
        with self._lock:
            if link.code in self._links:
                raise DuplicateCodeError(f"code {link.code!r} already exists")
            if link.idempotency_key and link.idempotency_key in self._by_key:
                raise DuplicateCodeError("idempotency key already used")
            self._links[link.code] = link
            if link.idempotency_key:
                self._by_key[link.idempotency_key] = link.code
            return link

    def get(self, code: str) -> Link | None:
        with self._lock:
            return self._links.get(code)

    def find_by_idempotency_key(self, key: str) -> Link | None:
        with self._lock:
            code = self._by_key.get(key)
            return self._links.get(code) if code else None

    def soft_delete(self, code: str, when: datetime) -> bool:
        with self._lock:
            link = self._links.get(code)
            if link is None or link.is_deleted():
                return False
            self._links[code] = Link(
                code=link.code,
                target_url=link.target_url,
                created_at=link.created_at,
                expires_at=link.expires_at,
                deleted_at=when,
                owner=link.owner,
                idempotency_key=link.idempotency_key,
            )
            return True

    def record_click(self, event: ClickEvent) -> None:
        with self._lock:
            self._clicks.append(event)

    def clicks_for(self, code: str) -> list[ClickEvent]:
        with self._lock:
            return sorted(
                (event for event in self._clicks if event.code == code),
                key=lambda event: event.occurred_at,
            )

    def count_links(self) -> int:
        with self._lock:
            return len(self._links)

    def healthcheck(self) -> None:
        return None


# --------------------------------------------------------------------------
# Aggregation helpers (pure functions -- easy to unit test in isolation)
# --------------------------------------------------------------------------


def aggregate_by_day(events: list[ClickEvent], *, days: int = 30) -> list[tuple[str, int]]:
    """Dense daily series covering the last ``days`` UTC days.

    Dense rather than sparse: a client charting the result should not have to
    reconstruct the zero days itself.
    """
    if days < 1:
        raise ValueError("days must be >= 1")
    today = utcnow().date()
    window_start = today - timedelta(days=days - 1)
    counts: Counter[str] = Counter()
    for event in events:
        day = event.occurred_at.astimezone(timezone.utc).date()
        if day >= window_start:
            counts[day.isoformat()] += 1
    return [
        ((window_start + timedelta(days=offset)).isoformat(),
         counts.get((window_start + timedelta(days=offset)).isoformat(), 0))
        for offset in range(days)
    ]


def top_labels(values: list[str | None], *, limit: int = 5, fallback: str = "direct") -> list[tuple[str, int]]:
    counts = Counter(value or fallback for value in values)
    return counts.most_common(limit)
