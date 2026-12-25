"""Command line interface for receiptlark."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import FOOTER, SCHEMA_VERSION, WATERMARK, __version__
from . import core
from .dates import DATE_FORMATS, DateError, parse_date, today_iso
from .db import connect, init_db, require_initialised
from .errors import DomainError, ReceiptlarkError, StorageError
from .money import MoneyError, format_minor, parse_major

DEFAULT_DB = "receiptlark.db"


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    # SUPPRESS keeps a subcommand parser from overwriting a value given before it.
    common.add_argument(
        "--db", default=argparse.SUPPRESS, help=f"SQLite database (default {DEFAULT_DB})"
    )
    common.add_argument(
        "--format",
        choices=("text", "json"),
        default=argparse.SUPPRESS,
        help="output format",
    )

    parser = argparse.ArgumentParser(
        prog="receiptlark",
        description=(
            f"receiptlark {__version__} — local, offline receivables desk ({WATERMARK})"
        ),
        parents=[common],
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"receiptlark {__version__} ({WATERMARK})",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add(name: str, **kwargs) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[common], **kwargs)

    add("init", help="create a new receipts database")

    invoice = add("invoice", help="manage invoices")
    invoice_sub = invoice.add_subparsers(dest="action", metavar="ACTION")
    inv_add = invoice_sub.add_parser("add", parents=[common], help="record one invoice")
    inv_add.add_argument("--number", required=True)
    inv_add.add_argument("--client", required=True)
    inv_add.add_argument("--currency", required=True)
    inv_add.add_argument("--issued", required=True)
    inv_add.add_argument("--due", required=True)
    inv_add.add_argument("--amount-minor", required=True)
    inv_add.add_argument("--reference", default=None)
    inv_add.add_argument("--as-of", default=None)

    inv_import = invoice_sub.add_parser(
        "import", parents=[common], help="validate and import an invoice CSV"
    )
    inv_import.add_argument("file")
    inv_import.add_argument("--confirm", action="store_true")
    inv_import.add_argument("--date-format", choices=DATE_FORMATS, default="auto")

    inv_list = invoice_sub.add_parser("list", parents=[common], help="list invoices")
    inv_list.add_argument(
        "--status", choices=("open", "partial", "paid", "overdue"), default=None
    )
    inv_list.add_argument("--as-of", default=None)

    bank = add("bank", help="manage bank transactions")
    bank_sub = bank.add_subparsers(dest="action", metavar="ACTION")
    bank_import = bank_sub.add_parser(
        "import", parents=[common], help="validate and import a bank statement CSV"
    )
    bank_import.add_argument("file")
    bank_import.add_argument("--account", required=True)
    bank_import.add_argument("--confirm", action="store_true")
    bank_import.add_argument("--date-format", choices=DATE_FORMATS, default="auto")

    match = add("match", help="suggest matches between bank transactions and invoices")
    match_sub = match.add_subparsers(dest="action", metavar="ACTION")
    match_suggest = match_sub.add_parser("suggest", parents=[common])
    match_suggest.add_argument("--window-days", type=int, default=3)
    match_suggest.add_argument("--as-of", default=None)

    reconcile = add("reconcile", help="apply one bank transaction to invoices")
    reconcile.add_argument("txn", type=int)
    reconcile.add_argument(
        "--to", action="append", default=[], metavar="INVOICE=MINOR", help="repetable"
    )
    reconcile.add_argument("--ignore", action="store_true")
    reconcile.add_argument("--as-of", default=None)

    payment = add("payment", help="manage payments")
    payment_sub = payment.add_subparsers(dest="action", metavar="ACTION")
    pay_add = payment_sub.add_parser("add", parents=[common])
    pay_add.add_argument("--invoice", required=True)
    pay_add.add_argument("--amount-minor", required=True)
    pay_add.add_argument("--date", required=True)
    pay_add.add_argument("--method", default=None)
    pay_add.add_argument("--reference", default=None)
    pay_reverse = payment_sub.add_parser("reverse", parents=[common])
    pay_reverse.add_argument("payment", type=int)
    pay_reverse.add_argument("--reason", required=True)
    pay_list = payment_sub.add_parser("list", parents=[common])
    pay_list.add_argument("--unapplied", action="store_true")

    credit = add("credit", help="manage unallocated payment credits")
    credit_sub = credit.add_subparsers(dest="action", metavar="ACTION")
    credit_list = credit_sub.add_parser("list", parents=[common])
    credit_apply = credit_sub.add_parser("apply", parents=[common])
    credit_apply.add_argument("--payment", type=int, required=True)
    credit_apply.add_argument("--invoice", required=True)
    credit_apply.add_argument("--amount-minor", required=True)

    promise = add("promise", help="manage promises to pay")
    promise_sub = promise.add_subparsers(dest="action", metavar="ACTION")
    prom_add = promise_sub.add_parser("add", parents=[common])
    prom_add.add_argument("--invoice", required=True)
    prom_add.add_argument("--amount-minor", required=True)
    prom_add.add_argument("--due", required=True)
    prom_add.add_argument("--note", default=None)
    prom_close = promise_sub.add_parser("close", parents=[common])
    prom_close.add_argument("promise", type=int)
    prom_close.add_argument("--state", required=True, choices=("kept", "broken", "cancelled"))
    prom_list = promise_sub.add_parser("list", parents=[common])
    prom_list.add_argument("--overdue", action="store_true")
    prom_list.add_argument("--as-of", default=None)

    followup = add("followup", help="manage follow-up contacts")
    followup_sub = followup.add_subparsers(dest="action", metavar="ACTION")
    fol_add = followup_sub.add_parser("add", parents=[common])
    fol_add.add_argument("--invoice", required=True)
    fol_add.add_argument("--date", required=True)
    fol_add.add_argument("--note", required=True)
    fol_add.add_argument("--next", dest="next_on", default=None)
    fol_close = followup_sub.add_parser("close", parents=[common])
    fol_close.add_argument("followup", type=int)
    fol_list = followup_sub.add_parser("list", parents=[common])
    fol_list.add_argument("--pending", action="store_true")
    fol_list.add_argument("--as-of", default=None)

    aging = add("aging", help="outstanding balances grouped by age")
    aging.add_argument("--as-of", default=None)

    backup = add("backup", help="export or restore the database")
    backup_sub = backup.add_subparsers(dest="action", metavar="ACTION")
    bck_export = backup_sub.add_parser("export", parents=[common])
    bck_export.add_argument("file")
    bck_restore = backup_sub.add_parser("import", parents=[common])
    bck_restore.add_argument("file")
    bck_restore.add_argument("--force", action="store_true")

    return parser


# --------------------------------------------------------------------------- output


class Printer:
    def __init__(self, fmt: str) -> None:
        self.fmt = fmt

    def success(self, command: str, data, text: str, warnings: list[str] | None = None) -> None:
        warnings = warnings or []
        if self.fmt == "json":
            payload = {
                "schema_version": SCHEMA_VERSION,
                "watermark": WATERMARK,
                "command": command,
                "ok": True,
                "data": data,
                "warnings": warnings,
                "errors": [],
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            if text:
                print(text)
            for warning in warnings:
                print(f"warning: {warning}")
            print(FOOTER)

    def failure(self, command: str, exc: ReceiptlarkError) -> None:
        if self.fmt == "json":
            payload = {
                "schema_version": SCHEMA_VERSION,
                "watermark": WATERMARK,
                "command": command,
                "ok": False,
                "data": {},
                "warnings": [],
                "errors": [
                    {"code": exc.code, "message": exc.message, "details": exc.details}
                ],
            }
            stream = sys.stdout if isinstance(exc, DomainError) else sys.stderr
            print(json.dumps(payload, indent=2, ensure_ascii=False), file=stream)
        else:
            print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
            if "import" in exc.details:
                print(render_import_text(exc.details["import"]), file=sys.stderr)
            print(FOOTER, file=sys.stderr)


def table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


def render_import_text(summary: dict) -> str:
    mode = "preview" if summary.get("preview") else "confirmed"
    lines = [
        f"{summary['kind']} import ({mode}): {summary['filename']}",
        f"rows: {summary['rows_total']}  ok: {summary['rows_ok']}"
        f"  rejected: {summary['rows_rejected']}",
    ]
    bad = [row for row in summary["rows"] if row["status"] != "ok"]
    if bad:
        lines.append("")
        lines.append(
            table(
                ["row", "code", "message"],
                [[str(row["row"]), row["code"], row["message"]] for row in bad],
            )
        )
    if summary.get("preview") and summary["rows_rejected"] == 0:
        lines.append("")
        lines.append("re-run with --confirm to import these rows")
    return "\n".join(lines)


def render_invoices(items: list[dict]) -> str:
    if not items:
        return "no invoices"
    headers = [
        "number",
        "client",
        "currency",
        "due_on",
        "total",
        "outstanding",
        "days_past_due",
        "status",
    ]
    rows = []
    for item in items:
        rows.append(
            [
                item["number"],
                item["client"],
                item["currency"],
                item["due_on"],
                format_minor(item["total_minor"], item["currency"]),
                format_minor(item["outstanding_minor"], item["currency"]),
                str(item["days_past_due"]),
                item["status"],
            ]
        )
    return table(headers, rows)


def render_payments(items: list[dict]) -> str:
    if not items:
        return "no payments"
    headers = [
        "id",
        "client",
        "paid_on",
        "amount",
        "allocated",
        "unallocated",
        "method",
        "state",
        "bank_txn",
    ]
    rows = []
    for item in items:
        rows.append(
            [
                str(item["id"]),
                item["client"],
                item["paid_on"],
                format_minor(item["amount_minor"], item["currency"]),
                format_minor(item["allocated_minor"], item["currency"]),
                format_minor(item["unallocated_minor"], item["currency"]),
                item["method"] or "",
                item["state"],
                str(item["bank_txn_id"]) if item["bank_txn_id"] is not None else "",
            ]
        )
    return table(headers, rows)


def render_suggestions(items: list[dict]) -> str:
    if not items:
        return "no unmatched credit bank transactions"
    blocks = []
    for item in items:
        lines = [
            f"txn {item['transaction_id']}  {item['booked_on']}"
            f"  {format_minor(item['amount_minor'], item['currency'])}"
            f"  {item['description']}"
        ]
        if not item["candidates"]:
            lines.append("  no candidate invoice")
        else:
            rows = [
                [
                    cand["invoice"],
                    cand["client"],
                    format_minor(cand["outstanding_minor"], item["currency"]),
                    str(cand["score"]),
                    ", ".join(cand["reasons"]),
                ]
                for cand in item["candidates"]
            ]
            lines.append(
                table(["invoice", "client", "outstanding", "score", "reasons"], rows)
            )
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def render_aging(data: dict) -> str:
    if not data["currencies"]:
        return f"nothing overdue as of {data['as_of']}"
    blocks = [f"as of {data['as_of']}"]
    for group in data["currencies"]:
        rows = []
        for bucket in group["buckets"]:
            rows.append(
                [
                    bucket["name"],
                    str(bucket["invoice_count"]),
                    format_minor(bucket["amount_minor"], group["currency"]),
                ]
            )
        rows.append(
            [
                "total",
                str(len(group["invoices"])),
                format_minor(group["total_minor"], group["currency"]),
            ]
        )
        blocks.append("")
        blocks.append(
            table(["bucket", "invoices", f"balance ({group['currency']})"], rows)
        )
    return "\n".join(blocks)


# --------------------------------------------------------------------------- helpers


def _int_arg(value: str, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise DomainError("BAD_AMOUNT", f"{name} must be an integer in minor units") from None


def _positive_int(value: str, name: str) -> int:
    number = _int_arg(value, name)
    if number <= 0:
        raise DomainError("BAD_AMOUNT", f"{name} must be positive")
    return number


def _date_arg(value: str, option: str) -> str:
    try:
        return parse_date(value, "iso")
    except DateError as exc:
        raise DomainError(exc.code, f"{option}: {exc.message}") from None


def _read_file(path: str) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        raise DomainError("FILE_NOT_FOUND", f"cannot read {path}: {exc}") from None


def _as_of(value: str | None) -> str:
    try:
        return today_iso(value)
    except DateError as exc:
        raise DomainError(exc.code, exc.message) from None


def resolve_options(args: argparse.Namespace) -> tuple[str, str]:
    db = getattr(args, "db", None) or DEFAULT_DB
    fmt = getattr(args, "format", None) or "text"
    return db, fmt


def run(args: argparse.Namespace, out: Printer) -> None:
    command = args.command
    db_arg = getattr(args, "db", None) or DEFAULT_DB
    if command == "init":
        data = core.init(db_arg)
        text = (
            f"initialised {data['database']}"
            if data["created"]
            else f"database already initialised: {data['database']}"
        )
        out.success("init", data, text)
        return
    if command == "backup" and args.action == "import":
        data = core.backup_import(db_arg, args.file, args.force)
        out.success("backup import", data, f"restored {data['path']} from {data['source']}")
        return

    conn = connect(db_arg)
    try:
        require_initialised(conn)
        if command == "invoice":
            if args.action == "add":
                as_of = _as_of(args.as_of)
                data = core.add_invoice(
                    conn,
                    number=args.number,
                    client=args.client,
                    currency=args.currency,
                    issued_on=_date_arg(args.issued, "--issued"),
                    due_on=_date_arg(args.due, "--due"),
                    total_minor=_positive_int(args.amount_minor, "--amount-minor"),
                    reference=args.reference,
                    as_of=as_of,
                )
                out.success("invoice add", data, render_invoices([data]))
            elif args.action == "import":
                try:
                    summary = core.import_invoices(
                        conn, args.file, _read_file(args.file), args.confirm, args.date_format
                    )
                except (MoneyError, DateError) as exc:
                    raise DomainError(exc.code, exc.message) from None
                text = render_import_text(summary)
                if summary["rows_rejected"]:
                    raise DomainError(
                        "IMPORT_REJECTED",
                        f"{summary['rows_rejected']} row(s) rejected in {args.file}"
                        + ("" if args.confirm else " (preview)"),
                        {"import": summary},
                    )
                out.success("invoice import", summary, text)
            elif args.action == "list":
                as_of = _as_of(args.as_of)
                items = core.list_invoices(conn, as_of, args.status)
                out.success("invoice list", {"as_of": as_of, "invoices": items}, render_invoices(items))
            else:
                raise DomainError("USAGE", "usage: receiptlark invoice {add,import,list}")
        elif command == "bank":
            if args.action == "import":
                try:
                    summary = core.import_bank(
                        conn,
                        args.file,
                        _read_file(args.file),
                        args.account,
                        args.confirm,
                        args.date_format,
                    )
                except (MoneyError, DateError) as exc:
                    raise DomainError(exc.code, exc.message) from None
                text = render_import_text(summary)
                if summary["rows_rejected"]:
                    raise DomainError(
                        "IMPORT_REJECTED",
                        f"{summary['rows_rejected']} row(s) rejected in {args.file}"
                        + ("" if args.confirm else " (preview)"),
                        {"import": summary},
                    )
                out.success("bank import", summary, text)
            else:
                raise DomainError("USAGE", "usage: receiptlark bank import FILE --account A")
        elif command == "match":
            if args.window_days < 0:
                raise DomainError("USAGE", "--window-days must not be negative")
            as_of = _as_of(args.as_of)
            items = core.match_suggest(conn, args.window_days, as_of)
            out.success(
                "match suggest",
                {"as_of": as_of, "suggestions": items},
                render_suggestions(items),
            )
        elif command == "reconcile":
            data = core.reconcile(conn, args.txn, args.to, args.ignore, args.as_of)
            if data.get("state") == "ignored":
                out.success("reconcile", data, f"transaction {args.txn} marked as ignored")
            else:
                rows = [
                    [item["invoice"], str(item["amount_minor"])]
                    for item in data["allocations"]
                ]
                text = (
                    f"transaction {data['transaction_id']} -> payment {data['payment_id']}\n"
                    + table(["invoice", "allocated (minor units)"], rows)
                    + f"\nunallocated credit (minor units): {data['unallocated_minor']}"
                )
                out.success("reconcile", data, text)
        elif command == "payment":
            if args.action == "add":
                data = core.add_payment(
                    conn,
                    args.invoice,
                    _positive_int(args.amount_minor, "--amount-minor"),
                    _date_arg(args.date, "--date"),
                    args.method,
                    args.reference,
                )
                out.success("payment add", data, render_payments([data]))
            elif args.action == "reverse":
                data = core.reverse_payment(conn, args.payment, args.reason)
                out.success("payment reverse", data, render_payments([data]))
            elif args.action == "list":
                items = core.list_payments(conn, args.unapplied)
                out.success("payment list", {"payments": items}, render_payments(items))
            else:
                raise DomainError("USAGE", "usage: receiptlark payment {add,reverse,list}")
        elif command == "credit":
            if args.action == "list":
                items = core.list_payments(conn, unapplied_only=True)
                out.success("credit list", {"credits": items}, render_payments(items))
            elif args.action == "apply":
                data = core.apply_credit(
                    conn,
                    args.payment,
                    args.invoice,
                    _positive_int(args.amount_minor, "--amount-minor"),
                )
                out.success("credit apply", data, render_payments([data]))
            else:
                raise DomainError("USAGE", "usage: receiptlark credit {list,apply}")
        elif command == "promise":
            if args.action == "add":
                data = core.promise_add(
                    conn,
                    args.invoice,
                    _positive_int(args.amount_minor, "--amount-minor"),
                    _date_arg(args.due, "--due"),
                    args.note,
                )
                out.success("promise add", data, render_promise(data))
            elif args.action == "close":
                data = core.promise_close(conn, args.promise, args.state)
                out.success("promise close", data, render_promise(data))
            elif args.action == "list":
                as_of = _as_of(args.as_of)
                items = core.promise_list(conn, as_of, args.overdue)
                out.success(
                    "promise list",
                    {"as_of": as_of, "promises": items},
                    render_promises(items),
                )
            else:
                raise DomainError("USAGE", "usage: receiptlark promise {add,close,list}")
        elif command == "followup":
            if args.action == "add":
                data = core.followup_add(
                    conn,
                    args.invoice,
                    _date_arg(args.date, "--date"),
                    args.note,
                    _date_arg(args.next_on, "--next") if args.next_on else None,
                )
                out.success("followup add", data, render_followups([data]))
            elif args.action == "close":
                data = core.followup_close(conn, args.followup)
                out.success("followup close", data, render_followups([data]))
            elif args.action == "list":
                as_of = _as_of(args.as_of)
                items = core.followup_list(conn, as_of, args.pending)
                out.success(
                    "followup list",
                    {"as_of": as_of, "followups": items},
                    render_followups(items),
                )
            else:
                raise DomainError("USAGE", "usage: receiptlark followup {add,close,list}")
        elif command == "aging":
            as_of = _as_of(args.as_of)
            data = core.aging(conn, as_of)
            out.success("aging", data, render_aging(data))
        elif command == "backup":
            if args.action == "export":
                data = core.backup_export(conn, args.file)
                out.success("backup export", data, f"exported {data['path']} ({data['bytes']} bytes)")
            else:
                raise DomainError("USAGE", "usage: receiptlark backup {export,import}")
        else:
            raise DomainError("USAGE", "no command given; try receiptlark --help")
    finally:
        conn.close()


def render_promise(item: dict) -> str:
    return table(
        ["id", "invoice", "amount", "promised_on", "state", "note"],
        [
            [
                str(item["id"]),
                item["invoice"],
                format_minor(item["amount_minor"], item["currency"]),
                item["promised_on"],
                item["state"],
                item.get("note") or "",
            ]
        ],
    )


def render_promises(items: list[dict]) -> str:
    if not items:
        return "no promises"
    rows = []
    for item in items:
        rows.append(
            [
                str(item["id"]),
                item["invoice"],
                format_minor(item["amount_minor"], item["currency"]),
                item["promised_on"],
                item["state"],
                "yes" if item["overdue"] else "no",
                str(item["days_overdue"]),
                item.get("note") or "",
            ]
        )
    return table(
        [
            "id",
            "invoice",
            "amount",
            "promised_on",
            "state",
            "overdue",
            "days_overdue",
            "note",
        ],
        rows,
    )


def render_followups(items: list[dict]) -> str:
    if not items:
        return "no follow-ups"
    rows = []
    for item in items:
        rows.append(
            [
                str(item["id"]),
                item["invoice"],
                item["contact_on"],
                item["next_on"] or "",
                "yes" if item["done"] else "no",
                item.get("reason") or item["note"],
            ]
        )
    return table(["id", "invoice", "contact_on", "next_on", "done", "note/reason"], rows)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        print(FOOTER, file=sys.stderr)
        return 2
    _, fmt = resolve_options(args)
    out = Printer(fmt)
    try:
        run(args, out)
    except ReceiptlarkError as exc:
        out.failure(args.command, exc)
        return exc.exit_code
    except (MoneyError, DateError) as exc:
        wrapped = DomainError(exc.code, exc.message)
        out.failure(args.command, wrapped)
        return wrapped.exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main())
