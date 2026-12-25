"""SQLite schema, connection helpers and integrity triggers."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import SCHEMA_VERSION, WATERMARK
from .errors import DomainError, StorageError

SCHEMA = """
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE client (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE import_batch (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('invoice', 'bank')),
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    row_count INTEGER NOT NULL,
    accepted INTEGER NOT NULL,
    rejected INTEGER NOT NULL
);
CREATE TABLE bank_txn (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    external_id TEXT,
    booked_on TEXT NOT NULL,
    description TEXT NOT NULL,
    reference TEXT,
    amount_minor INTEGER NOT NULL CHECK (typeof(amount_minor) = 'integer' AND amount_minor <> 0),
    currency TEXT NOT NULL CHECK (length(currency) = 3),
    fingerprint TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL DEFAULT 'unmatched' CHECK (state IN ('unmatched', 'reconciled', 'ignored')),
    import_id INTEGER REFERENCES import_batch(id)
);
CREATE TABLE invoice (
    id INTEGER PRIMARY KEY,
    number TEXT NOT NULL UNIQUE,
    client_id INTEGER NOT NULL REFERENCES client(id),
    currency TEXT NOT NULL CHECK (length(currency) = 3),
    issued_on TEXT NOT NULL,
    due_on TEXT NOT NULL,
    total_minor INTEGER NOT NULL CHECK (typeof(total_minor) = 'integer' AND total_minor > 0),
    reference TEXT,
    created_at TEXT NOT NULL,
    CHECK (due_on >= issued_on)
);
CREATE TABLE payment (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES client(id),
    currency TEXT NOT NULL CHECK (length(currency) = 3),
    amount_minor INTEGER NOT NULL CHECK (typeof(amount_minor) = 'integer' AND amount_minor > 0),
    paid_on TEXT NOT NULL,
    method TEXT,
    reference TEXT,
    bank_txn_id INTEGER REFERENCES bank_txn(id),
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'reversed')),
    reversed_on TEXT,
    reverse_reason TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE allocation (
    id INTEGER PRIMARY KEY,
    payment_id INTEGER NOT NULL REFERENCES payment(id),
    invoice_id INTEGER NOT NULL REFERENCES invoice(id),
    amount_minor INTEGER NOT NULL CHECK (typeof(amount_minor) = 'integer' AND amount_minor > 0),
    created_at TEXT NOT NULL,
    UNIQUE (payment_id, invoice_id)
);
CREATE TABLE promise (
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoice(id),
    currency TEXT NOT NULL CHECK (length(currency) = 3),
    amount_minor INTEGER NOT NULL CHECK (typeof(amount_minor) = 'integer' AND amount_minor > 0),
    promised_on TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'kept', 'broken', 'cancelled')),
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE followup (
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoice(id),
    contact_on TEXT NOT NULL,
    channel TEXT,
    note TEXT NOT NULL,
    next_on TEXT,
    done_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TRIGGER payment_guard BEFORE INSERT ON payment
BEGIN
    SELECT RAISE(ABORT, 'INVALID_ALLOCATION: bank transaction already has an active payment')
    WHERE NEW.bank_txn_id IS NOT NULL
      AND EXISTS (
          SELECT 1 FROM payment
          WHERE bank_txn_id = NEW.bank_txn_id AND state = 'active'
      );
END;

CREATE TRIGGER allocation_guard BEFORE INSERT ON allocation
BEGIN
    SELECT RAISE(ABORT, 'INVALID_ALLOCATION: payment is not active')
    WHERE (SELECT state FROM payment WHERE id = NEW.payment_id) <> 'active';
    SELECT RAISE(ABORT, 'INVALID_ALLOCATION: payment and invoice currencies differ')
    WHERE (SELECT currency FROM payment WHERE id = NEW.payment_id)
          <> (SELECT currency FROM invoice WHERE id = NEW.invoice_id);
    SELECT RAISE(ABORT, 'INVALID_ALLOCATION: payment and invoice clients differ')
    WHERE (SELECT client_id FROM payment WHERE id = NEW.payment_id)
          <> (SELECT client_id FROM invoice WHERE id = NEW.invoice_id);
    SELECT RAISE(ABORT, 'OVERPAYMENT: allocations exceed the payment amount')
    WHERE (SELECT COALESCE(SUM(amount_minor), 0) FROM allocation WHERE payment_id = NEW.payment_id)
          + NEW.amount_minor
          > (SELECT amount_minor FROM payment WHERE id = NEW.payment_id);
    SELECT RAISE(ABORT, 'OVERPAYMENT: allocations exceed the invoice total')
    WHERE (SELECT COALESCE(SUM(a.amount_minor), 0)
           FROM allocation a JOIN payment p ON p.id = a.payment_id
           WHERE a.invoice_id = NEW.invoice_id AND p.state = 'active')
          + NEW.amount_minor
          > (SELECT total_minor FROM invoice WHERE id = NEW.invoice_id);
END;

CREATE TRIGGER allocation_no_update BEFORE UPDATE ON allocation
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE: allocations cannot be updated; reverse the payment instead');
END;

CREATE TRIGGER allocation_no_delete BEFORE DELETE ON allocation
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE: allocations cannot be deleted; reverse the payment instead');
END;

CREATE TRIGGER payment_immutable BEFORE UPDATE OF client_id, currency, amount_minor, bank_txn_id, paid_on ON payment
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE: payment amounts, currency and links cannot change; reverse and record again');
END;

CREATE TRIGGER payment_no_delete BEFORE DELETE ON payment
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE: payments cannot be deleted; reverse them instead');
END;

CREATE TRIGGER invoice_immutable BEFORE UPDATE OF number, client_id, currency, issued_on, due_on, total_minor ON invoice
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE: invoices cannot be edited in place');
END;

CREATE TRIGGER invoice_no_delete BEFORE DELETE ON invoice
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE: invoices cannot be deleted');
END;

CREATE TRIGGER bank_txn_immutable BEFORE UPDATE OF account, booked_on, description, reference, amount_minor, currency, fingerprint ON bank_txn
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE: bank transactions cannot be edited in place');
END;

CREATE TRIGGER bank_txn_no_delete BEFORE DELETE ON bank_txn
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE: bank transactions cannot be deleted');
END;
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    parent = path.parent
    if parent and not parent.exists():
        raise StorageError("DB_PATH", f"database directory does not exist: {parent}")
    try:
        conn = sqlite3.connect(str(path))
    except sqlite3.Error as exc:
        raise StorageError("DB_OPEN", f"cannot open database {path}: {exc}") from None
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        if path.exists() and path.stat().st_size > 0:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            _check_schema(conn)
        else:
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise StorageError("DB_CORRUPT", f"database {path} is not readable: {exc}") from None
    return conn


def _check_schema(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if row is None:
        return
    version = conn.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()
    if version is None:
        raise StorageError("DB_SCHEMA", "database has no schema_version; run init")
    if version["value"] != SCHEMA_VERSION:
        raise StorageError(
            "DB_SCHEMA",
            f"database schema {version['value']} is not supported (expected {SCHEMA_VERSION})",
        )


def require_initialised(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if row is None:
        raise DomainError("NOT_INITIALISED", "database is not initialised; run `receiptlark init`")


def init_db(conn: sqlite3.Connection) -> bool:
    """Create the schema. Returns False if the database was already initialised."""
    require = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if require is not None:
        _check_schema(conn)
        return False
    conn.executescript(SCHEMA)
    now = utc_now()
    with conn:
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [
                ("schema_version", SCHEMA_VERSION),
                ("watermark", WATERMARK),
                ("created_at", now),
            ],
        )
    return True
