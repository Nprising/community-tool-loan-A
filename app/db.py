from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity >= 0),
    deposit_cents INTEGER NOT NULL DEFAULT 0 CHECK (deposit_cents >= 0),
    requires_review INTEGER NOT NULL DEFAULT 1 CHECK (requires_review IN (0, 1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS loans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    requester_name TEXT NOT NULL,
    requester_phone TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    deposit_cents INTEGER NOT NULL DEFAULT 0 CHECK (deposit_cents >= 0),
    expected_return_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'borrowed', 'returned', 'rejected')
    ),
    requested_at TEXT NOT NULL,
    reviewed_at TEXT,
    borrowed_at TEXT,
    returned_at TEXT,
    rejection_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_loans_item_status
    ON loans(item_id, status);
CREATE INDEX IF NOT EXISTS idx_loans_status_due
    ON loans(status, expected_return_at);
CREATE INDEX IF NOT EXISTS idx_loans_requested_at
    ON loans(requested_at DESC);
CREATE INDEX IF NOT EXISTS idx_loans_requester_phone
    ON loans(requester_phone);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.executescript(SCHEMA)

    @contextmanager
    def read(self):
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def write(self):
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

