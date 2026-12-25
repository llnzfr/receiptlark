"""CSV reading and per-row validation for invoice and bank imports."""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from dataclasses import dataclass, field

from .dates import DateError, parse_date
from .errors import DomainError
from .money import MoneyError, parse_major, valid_currency

DELIMITERS = (",", ";", "\t")


@dataclass
class RowResult:
    row: int
    status: str
    code: str
    message: str
    data: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "row": self.row,
            "status": self.status,
            "code": self.code,
            "message": self.message,
        }


def normalize_name(name: str) -> str:
    cleaned = unicodedata.normalize("NFKC", name or "").strip().lower()
    cleaned = re.sub(r"[\s\-]+", "_", cleaned)
    return cleaned


def decode_csv(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DomainError(
            "BAD_ENCODING",
            "file is not valid UTF-8; save it as UTF-8 (with or without BOM)",
        ) from None


def sniff_delimiter(text: str) -> str:
    """Pick the delimiter that gives the same field count (>1) on every sampled row."""
    lines = [line for line in text.splitlines() if line.strip()][:20]
    if len(lines) < 2:
        raise DomainError("EMPTY_FILE", "file has no data rows")
    best: tuple[int, int, int] | None = None
    best_delim: str | None = None
    for index, delimiter in enumerate(DELIMITERS):
        counts = []
        for line in lines:
            try:
                counts.append(len(next(csv.reader([line], delimiter=delimiter))))
            except (csv.Error, StopIteration):
                counts = []
                break
        if not counts or counts[0] < 2:
            continue
        header_count = counts[0]
        matches = sum(1 for count in counts if count == header_count)
        candidate = (matches, header_count, -index)
        if best is None or candidate > best:
            best = candidate
            best_delim = delimiter
    if best_delim is None:
        raise DomainError(
            "BAD_DIALECT",
            "cannot detect a delimiter (, ; or tab) in the header line",
        )
    return best_delim


def _read_records(text: str) -> tuple[list[str], list[tuple[int, list[str]]]]:
    delimiter = sniff_delimiter(text)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    records: list[tuple[int, list[str]]] = []
    header: list[str] | None = None
    try:
        for record in reader:
            if not record or all(not cell.strip() for cell in record):
                continue
            if header is None:
                header = [normalize_name(cell) for cell in record]
            else:
                records.append((reader.line_num, record))
    except csv.Error as exc:
        raise DomainError("BAD_DIALECT", f"cannot read CSV: {exc}") from None
    if header is None:
        raise DomainError("EMPTY_FILE", "file is empty")
    if not records:
        raise DomainError("EMPTY_FILE", "file has no data rows")
    if len(set(header)) != len(header):
        raise DomainError("MISSING_COLUMN", "duplicate column names in the header")
    return header, records


def _row_dict(header: list[str], record: list[str]) -> dict[str, str] | None:
    if len(record) != len(header):
        return None
    return {key: (value or "").strip() for key, value in zip(header, record)}


def detect_currency(record: dict[str, str]) -> str:
    currency = record.get("currency") or ""
    if not currency:
        raise MoneyError("BAD_CURRENCY", "currency column is missing a value")
    return currency


def _parse_amount_field(record: dict[str, str], currency: str, allow_negative: bool) -> int:
    major = record.get("amount")
    minor = record.get("amount_minor")
    if major and minor:
        from_major = parse_major(major, currency, allow_negative=allow_negative)
        try:
            from_minor = int(minor)
        except ValueError:
            raise MoneyError("BAD_AMOUNT", f"invalid amount_minor: {minor!r}") from None
        if from_major != from_minor:
            raise MoneyError("BAD_AMOUNT", "amount and amount_minor disagree")
        return from_minor
    if minor:
        try:
            value = int(minor)
        except ValueError:
            raise MoneyError("BAD_AMOUNT", f"invalid amount_minor: {minor!r}") from None
        if value == 0:
            raise MoneyError("BAD_AMOUNT", "amount must not be zero")
        if value < 0 and not allow_negative:
            raise MoneyError("BAD_AMOUNT", "amount must not be negative")
        return value
    if major:
        return parse_major(major, currency, allow_negative=allow_negative)
    raise MoneyError("BAD_AMOUNT", "amount column is missing a value")


def parse_invoice_file(data: bytes, date_format: str = "auto") -> list[RowResult]:
    text = decode_csv(data)
    header, records = _read_records(text)
    required = ["number", "client", "currency", "issued_on", "due_on"]
    if not ("amount" in header or "amount_minor" in header):
        required.append("amount")
    missing = [name for name in required if name not in header]
    if missing:
        raise DomainError(
            "MISSING_COLUMN",
            "missing required column(s): " + ", ".join(missing),
            {"columns": missing},
        )
    results: list[RowResult] = []
    seen: dict[str, int] = {}
    for row_no, record in records:
        parsed = _row_dict(header, record)
        if parsed is None:
            results.append(
                RowResult(row_no, "rejected", "INVALID_ROW", "wrong number of fields")
            )
            continue
        try:
            number = parsed.get("number", "")
            client = parsed.get("client", "")
            if not number:
                raise DomainError("INVALID_ROW", "invoice number is empty")
            if not client:
                raise DomainError("INVALID_ROW", "client name is empty")
            currency = detect_currency(parsed)
            if not valid_currency(currency):
                raise MoneyError("BAD_CURRENCY", f"invalid currency code: {currency!r}")
            issued = parse_date(parsed.get("issued_on", ""), date_format)
            due = parse_date(parsed.get("due_on", ""), date_format)
            if due < issued:
                raise DateError("BAD_DATE", "due_on is before issued_on")
            amount = _parse_amount_field(parsed, currency, allow_negative=False)
            reference = parsed.get("reference") or None
            if number in seen:
                raise DomainError(
                    "DUPLICATE_INVOICE",
                    f"invoice {number} repeats row {seen[number]} in this file",
                )
            seen[number] = row_no
            data_row = {
                "number": number,
                "client": client,
                "currency": currency,
                "issued_on": issued,
                "due_on": due,
                "total_minor": amount,
                "reference": reference,
            }
            results.append(RowResult(row_no, "ok", "OK", "", data_row))
        except MoneyError as exc:
            results.append(RowResult(row_no, "rejected", exc.code, exc.message))
        except DateError as exc:
            results.append(RowResult(row_no, "rejected", exc.code, exc.message))
        except DomainError as exc:
            results.append(RowResult(row_no, "rejected", exc.code, exc.message))
    return results


def parse_bank_file(data: bytes, date_format: str = "auto") -> list[RowResult]:
    text = decode_csv(data)
    header, records = _read_records(text)
    required = ["booked_on", "description", "currency"]
    if not ("amount" in header or "amount_minor" in header):
        required.append("amount")
    missing = [name for name in required if name not in header]
    if missing:
        raise DomainError(
            "MISSING_COLUMN",
            "missing required column(s): " + ", ".join(missing),
            {"columns": missing},
        )
    results: list[RowResult] = []
    seen: set[str] = set()
    for row_no, record in records:
        parsed = _row_dict(header, record)
        if parsed is None:
            results.append(
                RowResult(row_no, "rejected", "INVALID_ROW", "wrong number of fields")
            )
            continue
        try:
            booked_raw = parsed.get("booked_on", "")
            if booked_raw.isdigit():
                raise DateError(
                    "BAD_DATE", "dates in CSV must use the expected text format"
                )
            booked = parse_date(booked_raw, date_format)
            description = parsed.get("description", "")
            if not description:
                raise DomainError("INVALID_ROW", "description is empty")
            currency = detect_currency(parsed)
            if not valid_currency(currency):
                raise MoneyError("BAD_CURRENCY", f"invalid currency code: {currency!r}")
            amount = _parse_amount_field(parsed, currency, allow_negative=True)
            reference = parsed.get("reference") or None
            external_id = parsed.get("external_id") or None
            key = external_id or ((reference or "") + "\x1f" + description)
            key = unicodedata.normalize("NFKC", key).strip().upper()
            key = re.sub(r"\s+", " ", key)
            if key in seen:
                raise DomainError(
                    "DUPLICATE_TXN", "bank transaction repeats an earlier row"
                )
            seen.add(key)
            data_row = {
                "booked_on": booked,
                "description": description,
                "reference": reference,
                "external_id": external_id,
                "amount_minor": amount,
                "currency": currency,
            }
            results.append(RowResult(row_no, "ok", "OK", "", data_row))
        except MoneyError as exc:
            results.append(RowResult(row_no, "rejected", exc.code, exc.message))
        except DateError as exc:
            results.append(RowResult(row_no, "rejected", exc.code, exc.message))
        except DomainError as exc:
            results.append(RowResult(row_no, "rejected", exc.code, exc.message))
    return results
