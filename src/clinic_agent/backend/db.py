"""SQLite schema, connections and transactions.

Integrity rules that must hold even if application code is buggy live in the
schema itself, most importantly the partial unique index that allows at most
one *booked* appointment per slot.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS providers (
    id            INTEGER PRIMARY KEY,
    first_name    TEXT NOT NULL,
    last_name     TEXT NOT NULL,
    display_name  TEXT NOT NULL,
    specialty     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS patients (
    id          INTEGER PRIMARY KEY,
    first_name  TEXT NOT NULL,
    last_name   TEXT NOT NULL,
    dob         TEXT NOT NULL,              -- ISO date
    phone       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS patients_identity
    ON patients (lower(first_name), lower(last_name), dob);

CREATE TABLE IF NOT EXISTS slots (
    id           INTEGER PRIMARY KEY,
    provider_id  INTEGER NOT NULL REFERENCES providers(id),
    start_utc    TEXT NOT NULL,
    end_utc      TEXT NOT NULL,
    is_blocked   INTEGER NOT NULL DEFAULT 0,  -- provider unavailable (admin time etc.)
    UNIQUE (provider_id, start_utc)
);

CREATE TABLE IF NOT EXISTS appointments (
    id           INTEGER PRIMARY KEY,
    patient_id   INTEGER NOT NULL REFERENCES patients(id),
    slot_id      INTEGER NOT NULL REFERENCES slots(id),
    visit_type   TEXT NOT NULL
                 CHECK (visit_type IN ('new_patient','follow_up','annual_physical','sick_visit')),
    status       TEXT NOT NULL CHECK (status IN ('booked','cancelled','rescheduled')),
    replaced_by  INTEGER REFERENCES appointments(id),
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
-- Last line of defence against double booking: enforced by the database,
-- independent of any check in application code.
CREATE UNIQUE INDEX IF NOT EXISTS one_booking_per_slot
    ON appointments (slot_id) WHERE status = 'booked';

-- Idempotency ledger: one row per successfully executed mutation.
CREATE TABLE IF NOT EXISTS operations (
    idempotency_key  TEXT PRIMARY KEY,
    kind             TEXT NOT NULL,
    patient_id       INTEGER NOT NULL,
    request_hash     TEXT NOT NULL,
    result_json      TEXT NOT NULL,
    created_at       TEXT NOT NULL
);

-- Likely duplicate records, for staff to review (CP8). Registration never
-- merges records and never tells the caller about a match: it creates the
-- record (or, for an exact match, uses the existing one) and leaves a row here.
CREATE TABLE IF NOT EXISTS duplicate_reviews (
    id                 INTEGER PRIMARY KEY,
    patient_id         INTEGER NOT NULL REFERENCES patients(id),
    candidate_ids_json TEXT NOT NULL,   -- existing records it may duplicate
    reasons_json       TEXT NOT NULL,   -- {candidate id: [same_dob | near_dob | same_phone | phone_differs]}
    phone_given        TEXT NOT NULL,
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handoffs (
    id            INTEGER PRIMARY KEY,
    session_id    TEXT NOT NULL,
    reason        TEXT NOT NULL,
    summary_json  TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
"""

TABLES = ("handoffs", "duplicate_reviews", "operations", "appointments", "slots", "patients", "providers")


def connect(path: Path | str) -> sqlite3.Connection:
    """Open a connection in autocommit mode; writes use `transaction()`.

    WAL lets readers proceed while a writer holds the lock, and the busy
    timeout makes concurrent writers wait instead of failing immediately.
    """
    conn = sqlite3.connect(path, isolation_level=None, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Write transaction that takes SQLite's write lock up front.

    BEGIN IMMEDIATE serialises writers at the start of the transaction, so a
    read-check-then-write sequence (e.g. "is this slot free? then book it")
    cannot interleave with another writer. Any exception rolls back.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def drop_all(conn: sqlite3.Connection) -> None:
    for table in TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
