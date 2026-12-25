"""Domain operations for receiptlark."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

from . import SCHEMA_VERSION, WATERMARK
from .dates import days_between, today_iso
from .db import connect, init_db, require_initialised, utc_now
from .errors import DomainError, StorageError
from .importer import parse_bank_file, parse_invoice_file
from .money import format_minor

BUCKETS = ("0-30", "31-60", "61-90", "90+")


def bucket_for(days: int) -> str:
    if days <= 30:
        return "0-30"
    if days <= 60:
        return "31-60"
    if days <= 90:
        return "61-90"
    return "90+"


def _get_or_create_client(conn: sqlite3.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM client WHERE name = ?", (name,)).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute("INSERT INTO client(name) VALUES (?)", (name,))
    return int(cur.lastrowid)


def _client_name(conn: sqlite3.Connection, client_id: int) -> str:
    row = conn.execute("SELECT name FROM client WHERE id = ?", (client_id,)).fetchone()
    return row["name"] if row else ""


def _invoice_row(conn: sqlite3.Connection, number: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM invoice WHERE number = ?", (number,)).fetchone()
    if row is None:
        raise DomainError("NOT_FOUND", f"invoice not found: {number}")
    return row


def _allocated_minor(conn: sqlite3.Connection, invoice_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(a.amount_minor), 0) AS total FROM allocation a"
        " JOIN payment p ON p.id = a.payment_id"
        " WHERE a.invoice_id = ? AND p.state = 'active'",
        (invoice_id,),
    ).fetchone()
    return int(row["total"])


def _invoice_status(outstanding: int, paid: int, due_on: str, as_of: str) -> str:
    if outstanding == 0:
        return "paid"
    if due_on < as_of:
        return "overdue"
    if paid > 0:
        return "partial"
    return "open"


def invoice_summary(conn: sqlite3.Connection, row: sqlite3.Row, as_of: str) -> dict:
    allocated = _allocated_minor(conn, int(row["id"]))
    outstanding = int(row["total_minor"]) - allocated
    days = max(days_between(row["due_on"], as_of), 0)
    return {
        "id": int(row["id"]),
        "number": row["number"],
        "client": _client_name(conn, int(row["client_id"])),
        "currency": row["currency"],
        "issued_on": row["issued_on"],
        "due_on": row["due_on"],
        "reference": row["reference"],
        "total_minor": int(row["total_minor"]),
        "allocated_minor": allocated,
        "outstanding_minor": outstanding,
        "days_past_due": days if outstanding > 0 else 0,
        "status": _invoice_status(outstanding, allocated, row["due_on"], as_of),
    }


def add_invoice(
    conn: sqlite3.Connection,
    number: str,
    client: str,
    currency: str,
    issued_on: str,
    due_on: str,
    total_minor: int,
    reference: str | None,
    as_of: str,
) -> dict:
    require_initialised(conn)
    if due_on < issued_on:
        raise DomainError("BAD_DATE", "due date is before issue date")
    existing = conn.execute("SELECT id FROM invoice WHERE number = ?", (number,)).fetchone()
    if existing:
        raise DomainError("DUPLICATE_INVOICE", f"invoice already exists: {number}")
    now = utc_now()
    with conn:
        client_id = _get_or_create_client(conn, client)
        conn.execute(
            "INSERT INTO invoice(number, client_id, currency, issued_on, due_on,"
            " total_minor, reference, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (number, client_id, currency, issued_on, due_on, total_minor, reference, now),
        )
    return invoice_summary(conn, _invoice_row(conn, number), as_of)


def list_invoices(
    conn: sqlite3.Connection, as_of: str, status: str | None = None
) -> list[dict]:
    require_initialised(conn)
    rows = conn.execute("SELECT * FROM invoice ORDER BY due_on, number").fetchall()
    items = [invoice_summary(conn, row, as_of) for row in rows]
    if status:
        items = [item for item in items if item["status"] == status]
    return items


def import_invoices(
    conn: sqlite3.Connection,
    filename: str,
    data: bytes,
    confirm: bool,
    date_format: str,
) -> dict:
    require_initialised(conn)
    results = parse_invoice_file(data, date_format)
    digest = hashlib.sha256(data).hexdigest()
    for result in results:
        if result.status == "ok":
            exists = conn.execute(
                "SELECT id FROM invoice WHERE number = ?", (result.data["number"],)
            ).fetchone()
            if exists:
                result.status = "rejected"
                result.code = "DUPLICATE_INVOICE"
                result.message = f"invoice already exists: {result.data['number']}"
                result.data = {}
    accepted = [r for r in results if r.status == "ok"]
    rejected = [r for r in results if r.status != "ok"]
    summary = {
        "kind": "invoice",
        "filename": filename,
        "preview": not confirm,
        "rows_total": len(results),
        "rows_ok": len(accepted),
        "rows_rejected": len(rejected),
        "rows": [r.as_dict() for r in results],
    }
    if not confirm:
        return summary
    if rejected:
        raise DomainError(
            "IMPORT_REJECTED",
            f"{len(rejected)} row(s) rejected; nothing was imported",
            {"import": summary},
        )
    now = utc_now()
    with conn:
        batch_id = conn.execute(
            "INSERT INTO import_batch(kind, filename, sha256, created_at, confirmed_at,"
            " row_count, accepted, rejected) VALUES ('invoice', ?, ?, ?, ?, ?, ?, 0)",
            (filename, digest, now, now, len(results), len(accepted)),
        ).lastrowid
        for result in accepted:
            data_row = result.data
            client_id = _get_or_create_client(conn, data_row["client"])
            conn.execute(
                "INSERT INTO invoice(number, client_id, currency, issued_on, due_on,"
                " total_minor, reference, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    data_row["number"],
                    client_id,
                    data_row["currency"],
                    data_row["issued_on"],
                    data_row["due_on"],
                    data_row["total_minor"],
                    data_row["reference"],
                    now,
                ),
            )
    summary["import_id"] = int(batch_id)
    return summary


def bank_fingerprint(
    account: str,
    booked_on: str,
    amount_minor: int,
    currency: str,
    reference: str | None,
    description: str,
    external_id: str | None,
) -> str:
    fallback = ((reference or "") + " " + (description or "")).strip()
    tail = (external_id or fallback).strip().upper()
    payload = f"{account}|{booked_on}|{amount_minor}|{currency}|{tail}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def import_bank(
    conn: sqlite3.Connection,
    filename: str,
    data: bytes,
    account: str,
    confirm: bool,
    date_format: str,
) -> dict:
    require_initialised(conn)
    results = parse_bank_file(data, date_format)
    digest = hashlib.sha256(data).hexdigest()
    for result in results:
        if result.status != "ok":
            continue
        data_row = result.data
        fingerprint = bank_fingerprint(
            account,
            data_row["booked_on"],
            data_row["amount_minor"],
            data_row["currency"],
            data_row["reference"],
            data_row["description"],
            data_row["external_id"],
        )
        data_row["fingerprint"] = fingerprint
        exists = conn.execute(
            "SELECT id FROM bank_txn WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()
        if exists:
            result.status = "rejected"
            result.code = "DUPLICATE_TXN"
            result.message = "bank transaction already imported"
            result.data = {}
    accepted = [r for r in results if r.status == "ok"]
    rejected = [r for r in results if r.status != "ok"]
    summary = {
        "kind": "bank",
        "filename": filename,
        "account": account,
        "preview": not confirm,
        "rows_total": len(results),
        "rows_ok": len(accepted),
        "rows_rejected": len(rejected),
        "rows": [r.as_dict() for r in results],
    }
    if not confirm:
        return summary
    if rejected:
        raise DomainError(
            "IMPORT_REJECTED",
            f"{len(rejected)} row(s) rejected; nothing was imported",
            {"import": summary},
        )
    now = utc_now()
    with conn:
        batch_id = conn.execute(
            "INSERT INTO import_batch(kind, filename, sha256, created_at, confirmed_at,"
            " row_count, accepted, rejected) VALUES ('bank', ?, ?, ?, ?, ?, ?, 0)",
            (filename, digest, now, now, len(results), len(accepted)),
        ).lastrowid
        for result in accepted:
            data_row = result.data
            conn.execute(
                "INSERT INTO bank_txn(account, external_id, booked_on, description,"
                " reference, amount_minor, currency, fingerprint, state, import_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unmatched', ?)",
                (
                    account,
                    data_row["external_id"],
                    data_row["booked_on"],
                    data_row["description"],
                    data_row["reference"],
                    data_row["amount_minor"],
                    data_row["currency"],
                    data_row["fingerprint"],
                    int(batch_id),
                ),
            )
    summary["import_id"] = int(batch_id)
    return summary


def _txn_row(conn: sqlite3.Connection, txn_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM bank_txn WHERE id = ?", (txn_id,)).fetchone()
    if row is None:
        raise DomainError("NOT_FOUND", f"bank transaction not found: {txn_id}")
    return row


def _payment_row(conn: sqlite3.Connection, payment_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM payment WHERE id = ?", (payment_id,)).fetchone()
    if row is None:
        raise DomainError("NOT_FOUND", f"payment not found: {payment_id}")
    return row


def _payment_unallocated(conn: sqlite3.Connection, payment_id: int) -> int:
    amount = int(_payment_row(conn, payment_id)["amount_minor"])
    allocated = int(
        conn.execute(
            "SELECT COALESCE(SUM(amount_minor), 0) AS total FROM allocation WHERE payment_id = ?",
            (payment_id,),
        ).fetchone()["total"]
    )
    return amount - allocated


def payment_summary(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    allocated = int(
        conn.execute(
            "SELECT COALESCE(SUM(amount_minor), 0) AS total FROM allocation WHERE payment_id = ?",
            (int(row["id"]),),
        ).fetchone()["total"]
    )
    return {
        "id": int(row["id"]),
        "client": _client_name(conn, int(row["client_id"])),
        "currency": row["currency"],
        "amount_minor": int(row["amount_minor"]),
        "allocated_minor": allocated,
        "unallocated_minor": int(row["amount_minor"]) - allocated,
        "paid_on": row["paid_on"],
        "method": row["method"],
        "reference": row["reference"],
        "bank_txn_id": row["bank_txn_id"],
        "state": row["state"],
        "reversed_on": row["reversed_on"],
        "reverse_reason": row["reverse_reason"],
    }


def add_payment(
    conn: sqlite3.Connection,
    invoice_number: str,
    amount_minor: int,
    paid_on: str,
    method: str | None,
    reference: str | None,
) -> dict:
    require_initialised(conn)
    if amount_minor <= 0:
        raise DomainError("BAD_AMOUNT", "payment amount must be positive")
    invoice = _invoice_row(conn, invoice_number)
    outstanding = int(invoice["total_minor"]) - _allocated_minor(conn, int(invoice["id"]))
    if outstanding <= 0:
        raise DomainError("ALREADY_PAID", f"invoice {invoice_number} has no outstanding balance")
    if amount_minor > outstanding:
        raise DomainError(
            "OVERPAYMENT",
            f"payment {amount_minor} exceeds the outstanding balance {outstanding};"
            " record the exact balance and reconcile the rest from the bank statement",
        )
    now = utc_now()
    with conn:
        payment_id = conn.execute(
            "INSERT INTO payment(client_id, currency, amount_minor, paid_on, method,"
            " reference, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                int(invoice["client_id"]),
                invoice["currency"],
                amount_minor,
                paid_on,
                method,
                reference,
                now,
            ),
        ).lastrowid
        conn.execute(
            "INSERT INTO allocation(payment_id, invoice_id, amount_minor, created_at)"
            " VALUES (?, ?, ?, ?)",
            (int(payment_id), int(invoice["id"]), amount_minor, now),
        )
    return payment_summary(conn, _payment_row(conn, int(payment_id)))


def reverse_payment(conn: sqlite3.Connection, payment_id: int, reason: str) -> dict:
    require_initialised(conn)
    if not reason or not reason.strip():
        raise DomainError("INVALID_ROW", "a reversal needs a --reason")
    row = _payment_row(conn, payment_id)
    if row["state"] == "reversed":
        raise DomainError("ALREADY_REVERSED", f"payment {payment_id} is already reversed")
    now = utc_now()
    with conn:
        conn.execute(
            "UPDATE payment SET state = 'reversed', reversed_on = ?, reverse_reason = ?"
            " WHERE id = ?",
            (now, reason.strip(), payment_id),
        )
        if row["bank_txn_id"] is not None:
            conn.execute(
                "UPDATE bank_txn SET state = 'unmatched' WHERE id = ? AND state = 'reconciled'",
                (int(row["bank_txn_id"]),),
            )
    return payment_summary(conn, _payment_row(conn, payment_id))


def list_payments(conn: sqlite3.Connection, unapplied_only: bool = False) -> list[dict]:
    require_initialised(conn)
    rows = conn.execute("SELECT * FROM payment ORDER BY paid_on, id").fetchall()
    items = [payment_summary(conn, row) for row in rows]
    if unapplied_only:
        items = [
            item
            for item in items
            if item["state"] == "active" and item["unallocated_minor"] > 0
        ]
    return items


def apply_credit(
    conn: sqlite3.Connection, payment_id: int, invoice_number: str, amount_minor: int
) -> dict:
    require_initialised(conn)
    payment = _payment_row(conn, payment_id)
    if payment["state"] != "active":
        raise DomainError("INVALID_ROW", f"payment {payment_id} is reversed")
    if amount_minor <= 0:
        raise DomainError("BAD_AMOUNT", "credit amount must be positive")
    available = _payment_unallocated(conn, payment_id)
    if amount_minor > available:
        raise DomainError(
            "OVERPAYMENT",
            f"payment {payment_id} has only {available} unallocated minor units",
        )
    invoice = _invoice_row(conn, invoice_number)
    outstanding = int(invoice["total_minor"]) - _allocated_minor(conn, int(invoice["id"]))
    if amount_minor > outstanding:
        raise DomainError(
            "OVERPAYMENT",
            f"invoice {invoice_number} has only {outstanding} outstanding minor units",
        )
    existing = conn.execute(
        "SELECT id FROM allocation WHERE payment_id = ? AND invoice_id = ?",
        (payment_id, int(invoice["id"])),
    ).fetchone()
    if existing:
        raise DomainError(
            "ALREADY_ALLOCATED",
            f"payment {payment_id} already has an allocation on {invoice_number}",
        )
    try:
        with conn:
            conn.execute(
                "INSERT INTO allocation(payment_id, invoice_id, amount_minor, created_at)"
                " VALUES (?, ?, ?, ?)",
                (payment_id, int(invoice["id"]), amount_minor, utc_now()),
            )
    except sqlite3.IntegrityError as exc:
        raise DomainError("INVALID_ALLOCATION", str(exc)) from None
    return payment_summary(conn, _payment_row(conn, payment_id))


def _parse_targets(targets: list[str]) -> list[tuple[str, int]]:
    parsed: list[tuple[str, int]] = []
    for target in targets:
        if "=" not in target:
            raise DomainError(
                "INVALID_ROW", f"--to expects INVOICE=MINOR, got {target!r}"
            )
        number, _, raw = target.partition("=")
        number = number.strip()
        try:
            minor = int(raw)
        except ValueError:
            raise DomainError(
                "INVALID_ROW", f"--to amount must be an integer in minor units: {target!r}"
            ) from None
        if minor <= 0:
            raise DomainError("BAD_AMOUNT", f"--to amount must be positive: {target!r}")
        if any(existing == number for existing, _ in parsed):
            raise DomainError("INVALID_ROW", f"invoice {number} appears twice in --to")
        parsed.append((number, minor))
    return parsed


def reconcile(
    conn: sqlite3.Connection,
    txn_id: int,
    targets: list[str],
    ignore: bool = False,
    as_of: str | None = None,
) -> dict:
    require_initialised(conn)
    as_of = today_iso(as_of)
    txn = _txn_row(conn, txn_id)
    if ignore:
        if targets:
            raise DomainError("INVALID_ROW", "--ignore cannot be combined with --to")
        if txn["state"] == "reconciled":
            raise DomainError("ALREADY_RECONCILED", f"bank transaction {txn_id} is reconciled")
        with conn:
            conn.execute(
                "UPDATE bank_txn SET state = 'ignored' WHERE id = ?", (txn_id,)
            )
        return {"transaction_id": txn_id, "state": "ignored"}
    if not targets:
        raise DomainError("INVALID_ROW", "reconcile needs at least one --to INVOICE=MINOR")
    if int(txn["amount_minor"]) <= 0:
        raise DomainError(
            "INVALID_ROW", "only credit (positive) bank transactions can be reconciled"
        )
    parsed = _parse_targets(targets)
    if txn["state"] == "reconciled":
        payment = conn.execute(
            "SELECT id FROM payment WHERE bank_txn_id = ? AND state = 'active'"
            " ORDER BY id DESC LIMIT 1",
            (txn_id,),
        ).fetchone()
        if payment is None:
            raise DomainError("ALREADY_RECONCILED", f"bank transaction {txn_id} is reconciled")
        payment_id = int(payment["id"])
        current = {
            row["number"]: int(row["amount_minor"])
            for row in conn.execute(
                "SELECT i.number, a.amount_minor FROM allocation a"
                " JOIN invoice i ON i.id = a.invoice_id WHERE a.payment_id = ?",
                (payment_id,),
            ).fetchall()
        }
        requested = dict(parsed)
        state = _payment_row(conn, payment_id)["state"]
        if state == "active" and current == requested:
            return _reconcile_result(conn, txn_id, payment_id, as_of)
        raise DomainError(
            "ALREADY_RECONCILED",
            f"bank transaction {txn_id} is already reconciled;"
            " reverse the payment to change it",
        )
    if txn["state"] == "ignored":
        raise DomainError("INVALID_ROW", f"bank transaction {txn_id} is ignored")
    total = sum(minor for _, minor in parsed)
    if total > int(txn["amount_minor"]):
        raise DomainError(
            "OVERPAYMENT",
            f"allocations total {total} exceeds the bank transaction amount"
            f" {txn['amount_minor']}",
        )
    invoices = [_invoice_row(conn, number) for number, _ in parsed]
    for invoice in invoices:
        if invoice["currency"] != txn["currency"]:
            raise DomainError(
                "CURRENCY_MISMATCH",
                f"invoice {invoice['number']} is in {invoice['currency']},"
                f" the bank transaction is in {txn['currency']}",
            )
    clients = {int(invoice["client_id"]) for invoice in invoices}
    if len(clients) != 1:
        raise DomainError(
            "INVALID_ROW", "all invoices of one bank transaction must belong to one client"
        )
    now = utc_now()
    try:
        with conn:
            payment_id = conn.execute(
                "INSERT INTO payment(client_id, currency, amount_minor, paid_on, method,"
                " reference, bank_txn_id, created_at)"
                " VALUES (?, ?, ?, ?, 'bank', ?, ?, ?)",
                (
                    int(invoices[0]["client_id"]),
                    txn["currency"],
                    int(txn["amount_minor"]),
                    txn["booked_on"],
                    txn["reference"],
                    txn_id,
                    now,
                ),
            ).lastrowid
            for invoice, (_, minor) in zip(invoices, parsed):
                conn.execute(
                    "INSERT INTO allocation(payment_id, invoice_id, amount_minor, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (int(payment_id), int(invoice["id"]), minor, now),
                )
            conn.execute(
                "UPDATE bank_txn SET state = 'reconciled' WHERE id = ?", (txn_id,)
            )
    except sqlite3.IntegrityError as exc:
        raise DomainError("INVALID_ALLOCATION", str(exc)) from None
    return _reconcile_result(conn, txn_id, int(payment_id), as_of)


def _reconcile_result(
    conn: sqlite3.Connection, txn_id: int, payment_id: int, as_of: str
) -> dict:
    allocations = [
        {
            "invoice": row["number"],
            "invoice_id": int(row["invoice_id"]),
            "amount_minor": int(row["amount_minor"]),
        }
        for row in conn.execute(
            "SELECT a.invoice_id, a.amount_minor, i.number FROM allocation a"
            " JOIN invoice i ON i.id = a.invoice_id WHERE a.payment_id = ?"
            " ORDER BY i.number",
            (payment_id,),
        ).fetchall()
    ]
    return {
        "transaction_id": txn_id,
        "payment_id": payment_id,
        "state": "reconciled",
        "allocations": allocations,
        "unallocated_minor": _payment_unallocated(conn, payment_id),
    }


def match_suggest(
    conn: sqlite3.Connection, window_days: int, as_of: str
) -> list[dict]:
    require_initialised(conn)
    txns = conn.execute(
        "SELECT * FROM bank_txn WHERE state = 'unmatched' AND amount_minor > 0"
        " ORDER BY booked_on, id"
    ).fetchall()
    invoices = [
        invoice_summary(conn, row, as_of)
        for row in conn.execute("SELECT * FROM invoice ORDER BY due_on, number").fetchall()
    ]
    open_invoices = [inv for inv in invoices if inv["outstanding_minor"] > 0]
    suggestions = []
    for txn in txns:
        description = (txn["description"] or "").upper()
        reference = (txn["reference"] or "").upper()
        haystack = reference + " " + description
        candidates = []
        for inv in open_invoices:
            if inv["currency"] != txn["currency"]:
                continue
            reasons: list[str] = []
            score = 0
            if inv["outstanding_minor"] == int(txn["amount_minor"]):
                score += 50
                reasons.append("exact outstanding amount")
            if inv["number"].upper() in haystack:
                score += 25
                reasons.append("invoice number in description")
            tokens = [token for token in inv["client"].upper().split() if len(token) >= 3]
            if tokens and all(token in haystack for token in tokens):
                score += 15
                reasons.append("client name in description")
            if abs(days_between(inv["due_on"], txn["booked_on"])) <= window_days:
                score += 10
                reasons.append("date within window of due date")
            if score > 0:
                candidates.append(
                    {
                        "invoice": inv["number"],
                        "invoice_id": inv["id"],
                        "client": inv["client"],
                        "outstanding_minor": inv["outstanding_minor"],
                        "days_past_due": inv["days_past_due"],
                        "score": score,
                        "reasons": reasons,
                    }
                )
        candidates.sort(key=lambda item: (-item["score"], item["invoice"]))
        suggestions.append(
            {
                "transaction_id": int(txn["id"]),
                "booked_on": txn["booked_on"],
                "description": txn["description"],
                "amount_minor": int(txn["amount_minor"]),
                "currency": txn["currency"],
                "candidates": candidates,
            }
        )
    return suggestions


def promise_add(
    conn: sqlite3.Connection,
    invoice_number: str,
    amount_minor: int,
    promised_on: str,
    note: str | None,
) -> dict:
    require_initialised(conn)
    if amount_minor <= 0:
        raise DomainError("BAD_AMOUNT", "promise amount must be positive")
    invoice = _invoice_row(conn, invoice_number)
    now = utc_now()
    with conn:
        promise_id = conn.execute(
            "INSERT INTO promise(invoice_id, currency, amount_minor, promised_on, note,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (int(invoice["id"]), invoice["currency"], amount_minor, promised_on, note, now),
        ).lastrowid
    return {
        "id": int(promise_id),
        "invoice": invoice_number,
        "currency": invoice["currency"],
        "amount_minor": amount_minor,
        "promised_on": promised_on,
        "note": note,
        "state": "open",
    }


def promise_close(conn: sqlite3.Connection, promise_id: int, state: str) -> dict:
    require_initialised(conn)
    row = conn.execute("SELECT * FROM promise WHERE id = ?", (promise_id,)).fetchone()
    if row is None:
        raise DomainError("NOT_FOUND", f"promise not found: {promise_id}")
    if row["state"] != "open":
        raise DomainError("ALREADY_CLOSED", f"promise {promise_id} is already {row['state']}")
    with conn:
        conn.execute("UPDATE promise SET state = ? WHERE id = ?", (state, promise_id))
    return {
        "id": promise_id,
        "invoice": conn.execute(
            "SELECT number FROM invoice WHERE id = ?", (int(row["invoice_id"]),)
        ).fetchone()["number"],
        "currency": row["currency"],
        "amount_minor": int(row["amount_minor"]),
        "promised_on": row["promised_on"],
        "note": row["note"],
        "state": state,
    }


def promise_list(
    conn: sqlite3.Connection, as_of: str, overdue_only: bool = False
) -> list[dict]:
    require_initialised(conn)
    rows = conn.execute(
        "SELECT p.*, i.number AS invoice_number FROM promise p"
        " JOIN invoice i ON i.id = p.invoice_id ORDER BY p.promised_on, p.id"
    ).fetchall()
    items = []
    for row in rows:
        overdue = row["state"] == "open" and row["promised_on"] < as_of
        if overdue_only and not overdue:
            continue
        days = max(days_between(row["promised_on"], as_of), 0) if overdue else 0
        items.append(
            {
                "id": int(row["id"]),
                "invoice": row["invoice_number"],
                "currency": row["currency"],
                "amount_minor": int(row["amount_minor"]),
                "promised_on": row["promised_on"],
                "note": row["note"],
                "state": row["state"],
                "overdue": overdue,
                "days_overdue": days,
            }
        )
    return items


def followup_add(
    conn: sqlite3.Connection,
    invoice_number: str,
    contact_on: str,
    note: str,
    next_on: str | None = None,
) -> dict:
    require_initialised(conn)
    invoice = _invoice_row(conn, invoice_number)
    with conn:
        followup_id = conn.execute(
            "INSERT INTO followup(invoice_id, contact_on, note, next_on, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (int(invoice["id"]), contact_on, note, next_on, utc_now()),
        ).lastrowid
    return {
        "id": int(followup_id),
        "invoice": invoice_number,
        "contact_on": contact_on,
        "note": note,
        "next_on": next_on,
        "done": False,
    }


def followup_close(conn: sqlite3.Connection, followup_id: int) -> dict:
    require_initialised(conn)
    row = conn.execute(
        "SELECT f.*, i.number AS invoice_number FROM followup f"
        " JOIN invoice i ON i.id = f.invoice_id WHERE f.id = ?",
        (followup_id,),
    ).fetchone()
    if row is None:
        raise DomainError("NOT_FOUND", f"follow-up not found: {followup_id}")
    if row["done_at"]:
        raise DomainError("ALREADY_CLOSED", f"follow-up {followup_id} is already done")
    with conn:
        conn.execute(
            "UPDATE followup SET done_at = ? WHERE id = ?", (utc_now(), followup_id)
        )
    return {
        "id": followup_id,
        "invoice": row["invoice_number"],
        "contact_on": row["contact_on"],
        "note": row["note"],
        "next_on": row["next_on"],
        "done": True,
    }


def followup_list(
    conn: sqlite3.Connection, as_of: str, pending_only: bool = False
) -> list[dict]:
    require_initialised(conn)
    rows = conn.execute(
        "SELECT f.*, i.number AS invoice_number, i.due_on, i.total_minor,"
        " i.currency AS invoice_currency FROM followup f"
        " JOIN invoice i ON i.id = f.invoice_id ORDER BY f.contact_on, f.id"
    ).fetchall()
    items = []
    for row in rows:
        done = bool(row["done_at"])
        reason = ""
        if not done:
            if row["next_on"] is not None and row["next_on"] <= as_of:
                reason = "next contact date reached"
            elif (row["next_on"] is None or row["next_on"] > as_of) and row["due_on"] < as_of:
                outstanding = int(row["total_minor"]) - _allocated_minor(
                    conn, int(row["invoice_id"])
                )
                committed = conn.execute(
                    "SELECT 1 FROM promise WHERE invoice_id = ? AND state = 'open'"
                    " AND promised_on >= ?",
                    (int(row["invoice_id"]), as_of),
                ).fetchone()
                if outstanding > 0 and row["next_on"] is None and committed is None:
                    reason = "invoice is overdue and no promise or next date"
        if pending_only and (done or not reason):
            continue
        items.append(
            {
                "id": int(row["id"]),
                "invoice": row["invoice_number"],
                "contact_on": row["contact_on"],
                "note": row["note"],
                "next_on": row["next_on"],
                "done": done,
                "reason": reason,
            }
        )
    return items


def aging(conn: sqlite3.Connection, as_of: str) -> dict:
    require_initialised(conn)
    summaries = list_invoices(conn, as_of)
    by_currency: dict[str, dict] = {}
    for inv in summaries:
        if inv["outstanding_minor"] <= 0 or inv["due_on"] >= as_of:
            continue
        days = inv["days_past_due"]
        bucket = bucket_for(days)
        group = by_currency.setdefault(
            inv["currency"],
            {"currency": inv["currency"], "total_minor": 0, "invoices": [], "buckets": {}},
        )
        group["total_minor"] += inv["outstanding_minor"]
        entry = dict(inv)
        entry["bucket"] = bucket
        group["invoices"].append(entry)
    currencies = []
    for currency in sorted(by_currency):
        group = by_currency[currency]
        buckets = []
        for name in BUCKETS:
            members = [item for item in group["invoices"] if item["bucket"] == name]
            buckets.append(
                {
                    "name": name,
                    "invoice_count": len(members),
                    "amount_minor": sum(item["outstanding_minor"] for item in members),
                }
            )
        group["buckets"] = buckets
        group["invoices"].sort(key=lambda item: (item["due_on"], item["number"]))
        currencies.append(group)
    return {"as_of": as_of, "currencies": currencies}


def backup_export(conn: sqlite3.Connection, target: str | Path) -> dict:
    require_initialised(conn)
    target_path = Path(target)
    if target_path.exists() and target_path.is_dir():
        raise StorageError("BACKUP_FAILED", f"backup target is a directory: {target_path}")
    source_bytes = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    temp = target_path.with_name(target_path.name + ".tmp")
    try:
        destination = sqlite3.connect(str(temp))
        try:
            conn.backup(destination)
        finally:
            destination.close()
        os.replace(temp, target_path)
    except (OSError, sqlite3.Error) as exc:
        try:
            temp.unlink()
        except OSError:
            pass
        raise StorageError("BACKUP_FAILED", f"cannot write backup {target_path}: {exc}") from None
    digest = hashlib.sha256(target_path.read_bytes()).hexdigest()
    return {
        "path": str(target_path),
        "bytes": target_path.stat().st_size,
        "sha256": digest,
        "source": str(source_bytes),
    }


def backup_import(db_path: str | Path, source: str | Path, force: bool) -> dict:
    source_path = Path(source)
    target_path = Path(db_path)
    if not source_path.is_file():
        raise StorageError("BACKUP_FAILED", f"backup file not found: {source_path}")
    if target_path.exists() and not force:
        raise DomainError(
            "BACKUP_EXISTS",
            f"database already exists: {target_path}; pass --force to replace it",
        )
    temp = target_path.with_name(target_path.name + ".restore")
    try:
        source_bytes = source_path.read_bytes()
        temp.write_bytes(source_bytes)
        check = connect(temp)
        try:
            require_initialised(check)
            row = check.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None or row["value"] != SCHEMA_VERSION:
                raise StorageError("DB_SCHEMA", "backup schema version is not supported")
            check.execute("SELECT count(*) FROM invoice").fetchone()
        finally:
            check.close()
        for suffix in ("-wal", "-shm"):
            sidecar = target_path.with_name(target_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
        os.replace(temp, target_path)
    except (OSError, sqlite3.Error) as exc:
        try:
            temp.unlink()
        except OSError:
            pass
        raise StorageError("BACKUP_FAILED", f"cannot restore backup: {exc}") from None
    digest = hashlib.sha256(Path(target_path).read_bytes()).hexdigest()
    return {
        "path": str(target_path),
        "source": str(source_path),
        "bytes": target_path.stat().st_size,
        "sha256": digest,
        "watermark": WATERMARK,
    }


def init(path: str | Path) -> dict:
    conn = connect(path)
    try:
        created = init_db(conn)
    finally:
        conn.close()
    return {"database": str(path), "created": created, "schema_version": SCHEMA_VERSION}


__all__ = [
    "format_minor",
    "init",
]
