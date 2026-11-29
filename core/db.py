"""Database access and schema.

SQLite, deliberately. A subscription bot has a handful of writes per second at
its busiest, and the thing that actually matters is that a payment and the
access it buys are written in the *same transaction*. SQLite gives that for
free; a split between a cache and a database is what loses it.

Two schema decisions worth defending:

* **Money is integer minor units.** ``499.00 RUB`` is stored as ``49900``.
  Floats accumulate error and, worse, make equality comparisons unreliable -
  and the amount check in the webhook is an equality comparison.
* **Every timestamp is a UTC epoch float.** No local time anywhere. A
  subscription that expires "at midnight" has to mean one instant, not one per
  timezone the user travels through.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

__all__ = ["Database", "SCHEMA"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    tg_id         INTEGER NOT NULL UNIQUE,
    username      TEXT,
    created_at    REAL    NOT NULL,
    -- Set the first time a trial is started, and never cleared. One trial per
    -- account, forever, is the whole point.
    trial_used_at REAL,
    -- One-off purchases that are not time-limited.
    audit_credits INTEGER NOT NULL DEFAULT 0,
    is_blocked    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS entitlements (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    plan_code  TEXT    NOT NULL,
    -- 'payment' | 'trial' | 'admin_grant'. Kept so a support question
    -- ("why does this user have access?") has an answer in one query.
    source     TEXT    NOT NULL,
    starts_at  REAL    NOT NULL,
    expires_at REAL    NOT NULL,
    created_at REAL    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entitlements_user
    ON entitlements (user_id, expires_at DESC);

CREATE TABLE IF NOT EXISTS payments (
    id                  INTEGER PRIMARY KEY,
    -- The provider's id. UNIQUE because it is the only thing both sides agree
    -- on, and it is what the webhook arrives with.
    provider_payment_id TEXT    NOT NULL UNIQUE,
    user_id             INTEGER NOT NULL REFERENCES users(id),
    plan_code           TEXT    NOT NULL,
    -- Minor units (kopecks/cents), recorded when the payment was created so
    -- the webhook can check the provider reports the same amount.
    amount              INTEGER NOT NULL,
    currency            TEXT    NOT NULL,
    status              TEXT    NOT NULL,
    created_at          REAL    NOT NULL,
    updated_at          REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_events (
    id              INTEGER PRIMARY KEY,
    -- "<event>:<provider_payment_id>". The UNIQUE constraint is the
    -- idempotency guarantee: the second delivery of the same transition
    -- cannot insert, so it cannot be applied twice.
    idempotency_key TEXT    NOT NULL UNIQUE,
    event           TEXT    NOT NULL,
    payment_id      TEXT,
    outcome         TEXT    NOT NULL,
    received_at     REAL    NOT NULL,
    raw             TEXT
);

CREATE TABLE IF NOT EXISTS usage_log (
    id      INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    action  TEXT    NOT NULL,
    at      REAL    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_usage_user_at ON usage_log (user_id, at DESC);

CREATE TABLE IF NOT EXISTS admin_log (
    id       INTEGER PRIMARY KEY,
    actor_id INTEGER NOT NULL,
    action   TEXT    NOT NULL,
    target   TEXT,
    detail   TEXT,
    at       REAL    NOT NULL
);
"""


class Database:
    """Thin wrapper over :mod:`sqlite3` with an explicit transaction scope.

    ``isolation_level=None`` turns off Python's implicit transaction handling,
    so transactions are opened where the code says they are and nowhere else.
    That matters here: :mod:`payments.webhook` depends on the payment update
    and the access grant being inside one ``BEGIN IMMEDIATE``.
    """

    def __init__(self, path: str | Path = ":memory:") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)

        # check_same_thread=False because the connection is created at
        # startup and used from the event loop thread that serves requests -
        # a different thread, but only ever one of them, since every endpoint
        # here is async and the processing is synchronous. SQLite's default
        # build is thread-safe for this; the thing it does not survive is two
        # threads interleaving writes, which is why writes go through
        # BEGIN IMMEDIATE and why moving this to a thread pool or to several
        # worker processes means moving to PostgreSQL rather than loosening
        # this line.
        self.conn = sqlite3.connect(
            str(path), timeout=30.0, isolation_level=None, check_same_thread=False
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def transaction(self) -> _Transaction:
        return _Transaction(self.conn)

    # Convenience readers. Writes go through transaction() so that the call
    # site has to be explicit about what is atomic with what.

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def scalar(self, sql: str, params: tuple[Any, ...] = (), default: Any = None) -> Any:
        row = self.one(sql, params)
        if row is None:
            return default
        value = row[0]
        return default if value is None else value


class _Transaction:
    """``BEGIN IMMEDIATE`` context manager that rolls back on any exception."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type: object, *_: object) -> None:
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")


def rows_to_dicts(rows: Iterator[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]
