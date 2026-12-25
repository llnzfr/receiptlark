import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from receiptlark import __version__, cli, core
from receiptlark.dates import DateError, parse_date
from receiptlark.db import connect, init_db
from receiptlark.errors import DomainError, StorageError
from receiptlark.money import MoneyError, format_minor, parse_major


class MoneyTests(unittest.TestCase):
    def test_parse_major_two_decimals(self):
        self.assertEqual(parse_major("1200.00", "EUR"), 120000)
        self.assertEqual(parse_major("0.5", "USD"), 50)
        self.assertEqual(parse_major("7", "USD"), 700)

    def test_zero_decimal_currency(self):
        self.assertEqual(parse_major("1500", "JPY"), 1500)
        with self.assertRaises(MoneyError) as ctx:
            parse_major("1500.5", "JPY")
        self.assertEqual(ctx.exception.code, "TOO_MANY_DECIMALS")

    def test_three_decimal_currency(self):
        self.assertEqual(parse_major("1.234", "KWD"), 1234)
        self.assertEqual(format_minor(1234, "KWD"), "KWD 1.234")

    def test_rejects_thousands_separator(self):
        with self.assertRaises(MoneyError) as ctx:
            parse_major("1,200.00", "EUR")
        self.assertEqual(ctx.exception.code, "BAD_AMOUNT")

    def test_rejects_exponent_and_nan(self):
        for text in ("1e2", "NaN", "inf", "1.2.3", "abc"):
            with self.subTest(text=text), self.assertRaises(MoneyError):
                parse_major(text, "EUR")

    def test_rejects_too_many_decimals(self):
        with self.assertRaises(MoneyError) as ctx:
            parse_major("10.999", "EUR")
        self.assertEqual(ctx.exception.code, "TOO_MANY_DECIMALS")

    def test_rejects_zero_and_negative_by_default(self):
        with self.assertRaises(MoneyError):
            parse_major("0", "EUR")
        with self.assertRaises(MoneyError):
            parse_major("-5.00", "EUR")
        self.assertEqual(parse_major("-5.00", "EUR", allow_negative=True), -500)

    def test_invalid_currency(self):
        with self.assertRaises(MoneyError) as ctx:
            parse_major("10.00", "eur")
        self.assertEqual(ctx.exception.code, "BAD_CURRENCY")

    def test_format_minor(self):
        self.assertEqual(format_minor(123456, "EUR"), "EUR 1,234.56")
        self.assertEqual(format_minor(-5, "USD"), "USD -0.05")
        self.assertEqual(format_minor(1500, "JPY"), "JPY 1,500")


class DateTests(unittest.TestCase):
    def test_iso(self):
        self.assertEqual(parse_date("2026-02-28"), "2026-02-28")
        self.assertEqual(parse_date("2026/02/28"), "2026-02-28")
        self.assertEqual(parse_date("2024-02-29"), "2024-02-29")

    def test_invalid_calendar_date(self):
        for text in ("2025-02-29", "2026-13-01", "2026-04-31"):
            with self.subTest(text=text), self.assertRaises(DateError) as ctx:
                parse_date(text)
            self.assertEqual(ctx.exception.code, "BAD_DATE")

    def test_local_dates_are_ambiguous_in_auto(self):
        with self.assertRaises(DateError) as ctx:
            parse_date("05/06/2026")
        self.assertEqual(ctx.exception.code, "AMBIGUOUS_DATE")

    def test_explicit_orders(self):
        self.assertEqual(parse_date("05/06/2026", "dmy"), "2026-06-05")
        self.assertEqual(parse_date("05/06/2026", "mdy"), "2026-05-06")
        self.assertEqual(parse_date("5.6.2026", "dmy"), "2026-06-05")

    def test_iso_only_rejects_local(self):
        with self.assertRaises(DateError):
            parse_date("05/06/2026", "iso")


INVOICE_HEADER = "number,client,currency,issued_on,due_on,amount"
INVOICE_HEADER_MINOR = "number,client,currency,issued_on,due_on,amount_minor"
BANK_HEADER = "booked_on,description,amount,currency,reference,external_id"


def invoice_csv(*rows, header=INVOICE_HEADER):
    return ("\n".join([header, *rows]) + "\n").encode("utf-8")


def bank_csv(*rows, header=BANK_HEADER):
    return ("\n".join([header, *rows]) + "\n").encode("utf-8")


class CsvTests(unittest.TestCase):
    def test_semicolon_and_bom_and_header_normalisation(self):
        data = (
            "\ufeffNumber;Client;Currency;Issued On;Due On;Amount\n"
            "INV-1;Acme;EUR;2026-01-01;2026-02-01;10.00\n"
        ).encode("utf-8")
        results = core.parse_invoice_file(data)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(results[0].data["total_minor"], 1000)

    def test_tab_delimiter(self):
        data = invoice_csv(
            "INV-1\tAcme\tEUR\t2026-01-01\t2026-02-01\t10.00", header=INVOICE_HEADER.replace(",", "\t")
        )
        self.assertEqual(core.parse_invoice_file(data)[0].status, "ok")

    def test_bad_dialect(self):
        data = b"single_column_header\nINV-1\n"
        with self.assertRaises(DomainError) as ctx:
            core.parse_invoice_file(data)
        self.assertEqual(ctx.exception.code, "BAD_DIALECT")

    def test_missing_column(self):
        data = b"number,client,currency,issued_on,amount\nINV-1,Acme,EUR,2026-01-01,10.00\n"
        with self.assertRaises(DomainError) as ctx:
            core.parse_invoice_file(data)
        self.assertEqual(ctx.exception.code, "MISSING_COLUMN")

    def test_bad_encoding(self):
        with self.assertRaises(DomainError) as ctx:
            core.parse_invoice_file("número,client\n".encode("latin-1") + b"\xff")
        self.assertEqual(ctx.exception.code, "BAD_ENCODING")

    def test_row_errors_report_line_numbers(self):
        data = invoice_csv(
            "INV-1,Acme,EUR,2026-01-01,2026-02-01,10.00",
            "INV-2,Acme,EUR,2026-01-01,2025-01-01,10.00",
            "INV-3,Acme,EUR,2026-01-01,2026-02-01,1.005",
            "INV-4,Acme,EUR,2026-01-01,2026-02-01,-1.00",
            "INV-1,Acme,EUR,2026-01-01,2026-02-01,5.00",
            "INV-6,Acme,EUR,05/06/2026,2026-07-01,5.00",
        )
        results = core.parse_invoice_file(data)
        codes = [(r.row, r.status, r.code) for r in results]
        self.assertEqual(
            codes,
            [
                (2, "ok", "OK"),
                (3, "rejected", "BAD_DATE"),
                (4, "rejected", "TOO_MANY_DECIMALS"),
                (5, "rejected", "BAD_AMOUNT"),
                (6, "rejected", "DUPLICATE_INVOICE"),
                (7, "rejected", "AMBIGUOUS_DATE"),
            ],
        )

    def test_wrong_field_count(self):
        data = invoice_csv("INV-1,Acme,EUR,2026-01-01,2026-02-01")
        self.assertEqual(core.parse_invoice_file(data)[0].code, "INVALID_ROW")
        messy = invoice_csv(
            "INV-1,Acme,EUR,2026-01-01,2026-02-01,10.00",
            "INV-2,Acme",
            "INV-3,Acme,EUR,2026-01-01,2026-02-01,10.00",
        )
        codes = [r.code for r in core.parse_invoice_file(messy)]
        self.assertEqual(codes, ["OK", "INVALID_ROW", "OK"])

    def test_amount_and_amount_minor_must_agree(self):
        data = invoice_csv(
            "INV-1,Acme,EUR,2026-01-01,2026-02-01,10.00,999",
            header=INVOICE_HEADER + ",amount_minor",
        )
        self.assertEqual(core.parse_invoice_file(data)[0].code, "BAD_AMOUNT")

    def test_amount_minor_only(self):
        data = invoice_csv(
            "INV-1,Acme,EUR,2026-01-01,2026-02-01,1000", header=INVOICE_HEADER_MINOR
        )
        results = core.parse_invoice_file(data)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(results[0].data["total_minor"], 1000)

    def test_dates_with_explicit_dmy(self):
        data = invoice_csv(
            "INV-1,Acme,EUR,05/06/2026,01/07/2026,10.00"
        )
        results = core.parse_invoice_file(data, "dmy")
        self.assertEqual(results[0].data["issued_on"], "2026-06-05")
        self.assertEqual(results[0].data["due_on"], "2026-07-01")

    def test_bank_row_validation(self):
        data = bank_csv(
            "2026-02-01,ACME PAYMENT,1200.00,EUR,WIRE-1,EXT-1",
            "2026-02-02,OFFICE RENT,-900.00,EUR,RENT-1,EXT-2",
            "2026-02-03,BROKEN,abc,EUR,REF-3,EXT-3",
            "2026-02-04,BROKEN,0.00,EUR,REF-4,EXT-4",
            "2026-02-05,ACME PAYMENT,1200.00,EUR,WIRE-1,EXT-1",
        )
        results = core.parse_bank_file(data)
        self.assertEqual(
            [(r.row, r.code) for r in results],
            [(2, "OK"), (3, "OK"), (4, "BAD_AMOUNT"), (5, "BAD_AMOUNT"), (6, "DUPLICATE_TXN")],
        )
        self.assertEqual(results[0].data["amount_minor"], 120000)
        self.assertEqual(results[1].data["amount_minor"], -90000)


class DbTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "test.db")
        self.conn = connect(self.db)
        init_db(self.conn)

    def tearDown(self):
        self.conn.close()

    def add_invoice(self, number="INV-1", client="Acme", currency="EUR",
                    issued="2026-01-01", due="2026-02-01", minor=10000, as_of="2026-01-15"):
        return core.add_invoice(self.conn, number, client, currency, issued, due, minor, None, as_of)

    def add_bank(self, amount_minor=10000, currency="EUR", booked="2026-02-05",
                 description="ACME PAYMENT INV-1", reference="WIRE-1", external_id=None):
        data = bank_csv(
            f"{booked},{description},{amount_minor / 100:.2f},{currency},{reference},{external_id or ''}"
        )
        summary = core.import_bank(self.conn, "bank.csv", data, "CHECKING", True, "auto")
        self.assertEqual(summary["rows_ok"], 1)
        return self.conn.execute("SELECT * FROM bank_txn ORDER BY id DESC LIMIT 1").fetchone()


class InvoiceTests(DbTestCase):
    def test_add_and_duplicate(self):
        item = self.add_invoice()
        self.assertEqual(item["outstanding_minor"], 10000)
        self.assertEqual(item["status"], "open")
        with self.assertRaises(DomainError) as ctx:
            self.add_invoice()
        self.assertEqual(ctx.exception.code, "DUPLICATE_INVOICE")

    def test_import_preview_does_not_write(self):
        data = invoice_csv("INV-1,Acme,EUR,2026-01-01,2026-02-01,10.00")
        summary = core.import_invoices(self.conn, "i.csv", data, False, "auto")
        self.assertTrue(summary["preview"])
        self.assertEqual(summary["rows_ok"], 1)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM invoice").fetchone())

    def test_import_confirm_is_atomic(self):
        data = invoice_csv(
            "INV-1,Acme,EUR,2026-01-01,2026-02-01,10.00",
            "INV-2,Acme,EUR,2026-01-01,2026-02-01,broken",
        )
        with self.assertRaises(DomainError) as ctx:
            core.import_invoices(self.conn, "i.csv", data, True, "auto")
        self.assertEqual(ctx.exception.code, "IMPORT_REJECTED")
        self.assertIsNone(self.conn.execute("SELECT 1 FROM invoice").fetchone())
        data_ok = invoice_csv("INV-1,Acme,EUR,2026-01-01,2026-02-01,10.00")
        summary = core.import_invoices(self.conn, "i.csv", data_ok, True, "auto")
        self.assertEqual(summary["import_id"], 1)
        self.assertEqual(summary["rows_ok"], 1)

    def test_import_rejects_duplicate_existing_invoice(self):
        self.add_invoice()
        data = invoice_csv("INV-1,Acme,EUR,2026-01-01,2026-02-01,10.00")
        summary = core.import_invoices(self.conn, "i.csv", data, False, "auto")
        self.assertEqual(summary["rows"][0]["code"], "DUPLICATE_INVOICE")

    def test_list_status_filter(self):
        self.add_invoice("INV-1", due="2026-02-01")
        self.add_invoice("INV-2", due="2026-12-01")
        overdue = core.list_invoices(self.conn, "2026-03-01", "overdue")
        self.assertEqual([i["number"] for i in overdue], ["INV-1"])
        current = core.list_invoices(self.conn, "2026-03-01", "open")
        self.assertEqual([i["number"] for i in current], ["INV-2"])


class BankAndReconcileTests(DbTestCase):
    def test_bank_import_deduplicates_fingerprint(self):
        data = bank_csv("2026-02-05,ACME PAYMENT,100.00,EUR,WIRE-1,EXT-1")
        first = core.import_bank(self.conn, "b.csv", data, "CHECKING", True, "auto")
        second = core.import_bank(self.conn, "b.csv", data, "CHECKING", False, "auto")
        self.assertEqual(first["rows_ok"], 1)
        self.assertEqual(second["rows"][0]["code"], "DUPLICATE_TXN")

    def test_fingerprint_differs_by_account(self):
        data = bank_csv("2026-02-05,ACME PAYMENT,100.00,EUR,WIRE-1,EXT-1")
        core.import_bank(self.conn, "b.csv", data, "CHECKING", True, "auto")
        other = core.import_bank(self.conn, "b.csv", data, "SAVINGS", True, "auto")
        self.assertEqual(other["rows_ok"], 1)

    def test_reconcile_multi_invoice_and_idempotent(self):
        self.add_invoice("INV-1", minor=60000, due="2026-02-01")
        self.add_invoice("INV-2", minor=40000, due="2026-02-01")
        txn = self.add_bank(amount_minor=100000)
        result = core.reconcile(self.conn, int(txn["id"]), ["INV-1=60000", "INV-2=10000"])
        self.assertEqual(result["unallocated_minor"], 30000)
        self.assertEqual(len(result["allocations"]), 2)
        again = core.reconcile(self.conn, int(txn["id"]), ["INV-1=60000", "INV-2=10000"])
        self.assertEqual(again, result)
        with self.assertRaises(DomainError) as ctx:
            core.reconcile(self.conn, int(txn["id"]), ["INV-2=30000"])
        self.assertEqual(ctx.exception.code, "ALREADY_RECONCILED")
        inv1 = core.list_invoices(self.conn, "2026-03-01")[0]
        self.assertEqual(inv1["status"], "paid")

    def test_reconcile_partial_leaves_credit_and_credit_apply(self):
        self.add_invoice("INV-1", minor=50000, due="2026-02-01")
        self.add_invoice("INV-2", minor=25000, due="2026-02-01")
        txn = self.add_bank(amount_minor=100000)
        result = core.reconcile(self.conn, int(txn["id"]), ["INV-1=50000"])
        self.assertEqual(result["unallocated_minor"], 50000)
        payment = core.apply_credit(self.conn, result["payment_id"], "INV-2", 25000)
        self.assertEqual(payment["unallocated_minor"], 25000)
        credits = core.list_payments(self.conn, unapplied_only=True)
        self.assertEqual([c["id"] for c in credits], [result["payment_id"]])
        with self.assertRaises(DomainError) as ctx:
            core.apply_credit(self.conn, result["payment_id"], "INV-2", 1)
        self.assertEqual(ctx.exception.code, "OVERPAYMENT")

    def test_reconcile_rejects_over_allocation_and_currency_and_client(self):
        self.add_invoice("INV-1", minor=50000, due="2026-02-01")
        self.add_invoice("INV-2", client="Other", minor=50000, due="2026-02-01")
        self.add_invoice("INV-3", currency="USD", minor=50000, due="2026-02-01")
        txn = self.add_bank(amount_minor=40000)
        with self.assertRaises(DomainError) as ctx:
            core.reconcile(self.conn, int(txn["id"]), ["INV-1=50000"])
        self.assertEqual(ctx.exception.code, "OVERPAYMENT")
        with self.assertRaises(DomainError) as ctx:
            core.reconcile(self.conn, int(txn["id"]), ["INV-1=10000", "INV-3=10000"])
        self.assertEqual(ctx.exception.code, "CURRENCY_MISMATCH")
        with self.assertRaises(DomainError) as ctx:
            core.reconcile(self.conn, int(txn["id"]), ["INV-1=10000", "INV-2=10000"])
        self.assertEqual(ctx.exception.code, "INVALID_ROW")
        state = self.conn.execute("SELECT state FROM bank_txn WHERE id = ?", (txn["id"],)).fetchone()
        self.assertEqual(state["state"], "unmatched")

    def test_reconcile_ignore_and_debit_rejection(self):
        self.add_invoice()
        debit = self.add_bank(amount_minor=-90000, description="OFFICE RENT")
        with self.assertRaises(DomainError) as ctx:
            core.reconcile(self.conn, int(debit["id"]), ["INV-1=1000"])
        self.assertEqual(ctx.exception.code, "INVALID_ROW")
        result = core.reconcile(self.conn, int(debit["id"]), [], ignore=True)
        self.assertEqual(result["state"], "ignored")
        with self.assertRaises(DomainError):
            core.reconcile(self.conn, int(debit["id"]), ["INV-1=1000"])

    def test_reverse_payment_frees_balance_and_bank_txn(self):
        self.add_invoice(minor=50000, due="2026-02-01")
        txn = self.add_bank(amount_minor=50000)
        result = core.reconcile(self.conn, int(txn["id"]), ["INV-1=50000"])
        reversed_payment = core.reverse_payment(self.conn, result["payment_id"], "duplicate")
        self.assertEqual(reversed_payment["state"], "reversed")
        self.assertEqual(reversed_payment["reverse_reason"], "duplicate")
        inv = core.list_invoices(self.conn, "2026-03-01")[0]
        self.assertEqual(inv["outstanding_minor"], 50000)
        state = self.conn.execute("SELECT state FROM bank_txn WHERE id = ?", (txn["id"],)).fetchone()
        self.assertEqual(state["state"], "unmatched")
        with self.assertRaises(DomainError) as ctx:
            core.reverse_payment(self.conn, result["payment_id"], "again")
        self.assertEqual(ctx.exception.code, "ALREADY_REVERSED")
        # The bank transaction can now be reconciled again.
        again = core.reconcile(self.conn, int(txn["id"]), ["INV-1=50000"])
        self.assertNotEqual(again["payment_id"], result["payment_id"])

    def test_payment_add_partial_and_overpayment(self):
        self.add_invoice(minor=50000, due="2026-02-01")
        payment = core.add_payment(self.conn, "INV-1", 20000, "2026-02-02", "cash", None)
        self.assertEqual(payment["allocated_minor"], 20000)
        inv = core.list_invoices(self.conn, "2026-03-01")[0]
        self.assertEqual(inv["status"], "overdue")
        with self.assertRaises(DomainError) as ctx:
            core.add_payment(self.conn, "INV-1", 40000, "2026-02-03", None, None)
        self.assertEqual(ctx.exception.code, "OVERPAYMENT")
        core.add_payment(self.conn, "INV-1", 30000, "2026-02-03", None, None)
        inv = core.list_invoices(self.conn, "2026-03-01")[0]
        self.assertEqual(inv["status"], "paid")
        with self.assertRaises(DomainError) as ctx:
            core.add_payment(self.conn, "INV-1", 100, "2026-02-04", None, None)
        self.assertEqual(ctx.exception.code, "ALREADY_PAID")

    def test_triggers_block_mutation(self):
        self.add_invoice(minor=10000)
        core.add_payment(self.conn, "INV-1", 5000, "2026-02-01", None, None)
        for statement in (
            "UPDATE allocation SET amount_minor = 1",
            "DELETE FROM allocation",
            "DELETE FROM payment",
            "UPDATE payment SET amount_minor = 1",
            "UPDATE payment SET currency = 'USD'",
            "UPDATE invoice SET total_minor = 1",
            "DELETE FROM invoice",
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.DatabaseError):
                    self.conn.execute(statement)

    def test_trigger_blocks_over_allocation_directly(self):
        self.add_invoice(minor=10000)
        payment = core.add_payment(self.conn, "INV-1", 5000, "2026-02-01", None, None)
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute(
                "INSERT INTO allocation(payment_id, invoice_id, amount_minor, created_at)"
                " VALUES (?, 1, 6000, 'x')",
                (payment["id"],),
            )

    def test_match_suggest_scoring(self):
        self.add_invoice("INV-1", "Acme", minor=120000, due="2026-02-04")
        self.add_invoice("INV-2", "Acme", minor=999, due="2026-02-04")
        self.add_bank(amount_minor=120000, booked="2026-02-05",
                      description="ACME STUDIO PAYMENT INV-1")
        suggestions = core.match_suggest(self.conn, 3, "2026-02-10")
        self.assertEqual(len(suggestions), 1)
        candidates = suggestions[0]["candidates"]
        self.assertEqual(candidates[0]["invoice"], "INV-1")
        self.assertEqual(candidates[0]["score"], 100)
        self.assertIn("exact outstanding amount", candidates[0]["reasons"])

    def test_match_suggest_skips_reconciled_and_debits(self):
        self.add_invoice("INV-1")
        txn = self.add_bank(amount_minor=10000)
        core.reconcile(self.conn, int(txn["id"]), ["INV-1=10000"])
        self.add_bank(amount_minor=-10000, description="FEE")
        self.assertEqual(core.match_suggest(self.conn, 3, "2026-02-10"), [])


class PromiseAndFollowupTests(DbTestCase):
    def test_promise_lifecycle(self):
        self.add_invoice(due="2026-02-01")
        promise = core.promise_add(self.conn, "INV-1", 5000, "2026-02-10", "pays friday")
        self.assertEqual(promise["state"], "open")
        self.assertEqual(len(core.promise_list(self.conn, "2026-02-09", overdue_only=True)), 0)
        overdue = core.promise_list(self.conn, "2026-02-11", overdue_only=True)
        self.assertEqual(len(overdue), 1)
        self.assertEqual(overdue[0]["days_overdue"], 1)
        closed = core.promise_close(self.conn, promise["id"], "kept")
        self.assertEqual(closed["state"], "kept")
        self.assertEqual(core.promise_list(self.conn, "2026-02-11", overdue_only=True), [])
        with self.assertRaises(DomainError) as ctx:
            core.promise_close(self.conn, promise["id"], "broken")
        self.assertEqual(ctx.exception.code, "ALREADY_CLOSED")

    def test_followup_pending_rules(self):
        self.add_invoice(due="2026-02-01")
        followup = core.followup_add(
            self.conn, "INV-1", "2026-02-05", "called", "2026-02-12"
        )
        self.assertIsNotNone(followup["id"])
        self.assertEqual(core.followup_list(self.conn, "2026-02-11", pending_only=True), [])
        pending = core.followup_list(self.conn, "2026-02-12", pending_only=True)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["reason"], "next contact date reached")
        core.followup_close(self.conn, followup["id"])
        self.assertEqual(core.followup_list(self.conn, "2026-02-12", pending_only=True), [])

    def test_followup_pending_overdue_without_promise(self):
        self.add_invoice(due="2026-02-01")
        core.followup_add(self.conn, "INV-1", "2026-02-05", "called")
        pending = core.followup_list(self.conn, "2026-03-01", pending_only=True)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["reason"], "invoice is overdue and no promise or next date")
        core.promise_add(self.conn, "INV-1", 10000, "2026-03-15", None)
        self.assertEqual(core.followup_list(self.conn, "2026-03-01", pending_only=True), [])


class AgingTests(DbTestCase):
    def test_buckets_boundaries(self):
        as_of = "2026-04-01"
        dates = {
            "B0": "2026-04-01",  # due today: not overdue
            "B30": "2026-03-02",
            "B31": "2026-03-01",
            "B60": "2026-02-01",
            "B61": "2026-01-30",
            "B90": "2026-01-01",
            "B91": "2025-12-31",
        }
        for number, due in dates.items():
            self.add_invoice(number, minor=100, issued="2025-01-01", due=due)
        data = core.aging(self.conn, as_of)
        self.assertEqual(len(data["currencies"]), 1)
        buckets = {b["name"]: b for b in data["currencies"][0]["buckets"]}
        self.assertEqual(buckets["0-30"]["invoice_count"], 1)
        self.assertEqual(buckets["31-60"]["invoice_count"], 2)
        self.assertEqual(buckets["61-90"]["invoice_count"], 2)
        self.assertEqual(buckets["90+"]["invoice_count"], 1)
        numbers = [inv["number"] for inv in data["currencies"][0]["invoices"]]
        self.assertNotIn("B0", numbers)

    def test_paid_invoices_are_excluded(self):
        self.add_invoice("INV-1", minor=100, due="2026-01-01")
        core.add_payment(self.conn, "INV-1", 100, "2026-01-15", None, None)
        data = core.aging(self.conn, "2026-03-01")
        self.assertEqual(data["currencies"], [])

    def test_currencies_are_never_summed(self):
        self.add_invoice("INV-EUR", currency="EUR", minor=100, due="2026-01-01")
        self.add_invoice("INV-USD", currency="USD", minor=200, due="2026-01-01")
        data = core.aging(self.conn, "2026-03-01")
        totals = {group["currency"]: group["total_minor"] for group in data["currencies"]}
        self.assertEqual(totals, {"EUR": 100, "USD": 200})

    def test_leap_year_days(self):
        self.add_invoice("INV-1", minor=100, issued="2024-01-01", due="2024-02-28")
        data = core.aging(self.conn, "2024-03-01")
        inv = data["currencies"][0]["invoices"][0]
        self.assertEqual(inv["days_past_due"], 2)
        self.assertEqual(inv["bucket"], "0-30")


class BackupTests(DbTestCase):
    def test_export_and_import_roundtrip(self):
        self.add_invoice()
        target = str(Path(self.tmp.name) / "backup.db")
        exported = core.backup_export(self.conn, target)
        self.assertEqual(exported["bytes"] > 0, True)
        restored = str(Path(self.tmp.name) / "restored.db")
        core.backup_import(restored, target, force=False)
        conn = connect(restored)
        self.addCleanup(conn.close)
        invoices = core.list_invoices(conn, "2026-03-01")
        self.assertEqual([i["number"] for i in invoices], ["INV-1"])

    def test_import_requires_force(self):
        self.add_invoice()
        with self.assertRaises(DomainError) as ctx:
            core.backup_import(self.db, self.db, force=False)
        self.assertEqual(ctx.exception.code, "BACKUP_EXISTS")

    def test_corrupt_backup(self):
        bad = Path(self.tmp.name) / "bad.db"
        bad.write_bytes(b"not a database")
        with self.assertRaises(StorageError):
            core.backup_import(str(Path(self.tmp.name) / "out.db"), bad, force=True)

    def test_export_to_directory_fails(self):
        with self.assertRaises(StorageError):
            core.backup_export(self.conn, self.tmp.name)


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = str(self.dir / "cli.db")

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(["--db", self.db, *args])
            except SystemExit as exc:  # argparse --version / usage errors
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    def write(self, name, text):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def seed(self):
        code, _, err = self.run_cli("init")
        self.assertEqual(code, 0, err)
        inv = self.write(
            "inv.csv",
            "number,client,currency,issued_on,due_on,amount\n"
            "INV-1,Acme,EUR,2026-01-05,2026-02-04,1200.00\n"
            "INV-2,Acme,EUR,2026-02-01,2026-03-03,750.50\n",
        )
        bank = self.write(
            "bank.csv",
            "booked_on,description,amount,currency,reference\n"
            "2026-02-02,ACME STUDIO PAYMENT INV-1,1200.00,EUR,WIRE-1\n"
            "2026-03-05,ACME PART PAYMENT,750.50,EUR,WIRE-2\n",
        )
        self.assertEqual(self.run_cli("invoice", "import", inv, "--confirm")[0], 0)
        self.assertEqual(self.run_cli("bank", "import", bank, "--account", "CHECKING", "--confirm")[0], 0)

    def test_version_includes_watermark(self):
        code, out, _ = self.run_cli("--version")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), f"receiptlark {__version__} (llnzfr)")

    def test_usage_error_exit_code(self):
        code, _, err = self.run_cli("nonsense")
        self.assertEqual(code, 2)

    def test_text_outputs_carry_footer(self):
        self.seed()
        commands = [
            ("invoice", "list"),
            ("match", "suggest"),
            ("promise", "list"),
            ("followup", "list"),
            ("payment", "list"),
            ("credit", "list"),
            ("aging", "--as-of", "2026-03-31"),
        ]
        for command in commands:
            with self.subTest(command=command):
                code, out, err = self.run_cli(*command)
                self.assertEqual(code, 0, err)
                self.assertIn("— llnzfr · receiptlark", out)

    def test_json_envelope_and_aging_shape(self):
        self.seed()
        code, out, err = self.run_cli("--format", "json", "aging", "--as-of", "2026-03-31")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["schema_version"], "1")
        self.assertEqual(payload["watermark"], "llnzfr")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["command"], "aging")
        group = payload["data"]["currencies"][0]
        self.assertEqual(group["currency"], "EUR")
        self.assertEqual(group["total_minor"], 195050)
        self.assertEqual(
            [b["name"] for b in group["buckets"]], ["0-30", "31-60", "61-90", "90+"]
        )

    def test_json_error_envelope(self):
        self.seed()
        code, out, _ = self.run_cli("--format", "json", "invoice", "add",
                                    "--number", "INV-1", "--client", "Acme",
                                    "--currency", "EUR", "--issued", "2026-01-01",
                                    "--due", "2026-02-01", "--amount-minor", "100")
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["errors"][0]["code"], "DUPLICATE_INVOICE")

    def test_reconcile_flow_end_to_end(self):
        self.seed()
        code, out, err = self.run_cli("match", "suggest")
        self.assertEqual(code, 0, err)
        self.assertIn("INV-1", out)
        code, out, err = self.run_cli("reconcile", "1", "--to", "INV-1=120000")
        self.assertEqual(code, 0, err)
        self.assertIn("unallocated credit (minor units): 0", out)
        code, out, err = self.run_cli("--format", "json", "invoice", "list")
        self.assertEqual(code, 0, err)
        invoices = {i["number"]: i for i in json.loads(out)["data"]["invoices"]}
        self.assertEqual(invoices["INV-1"]["status"], "paid")
        self.assertEqual(invoices["INV-2"]["outstanding_minor"], 75050)

    def test_import_preview_with_rejected_rows_exits_one(self):
        self.run_cli("init")
        inv = self.write(
            "bad.csv",
            "number,client,currency,issued_on,due_on,amount\n"
            "INV-1,Acme,EUR,2026-01-05,2026-02-04,1200.00\n"
            "INV-2,Acme,EUR,2026-01-05,2026-02-04,not-a-number\n",
        )
        code, _, err = self.run_cli("invoice", "import", inv)
        self.assertEqual(code, 1)
        self.assertIn("BAD_AMOUNT", err)
        code, out, _ = self.run_cli("--format", "json", "invoice", "list")
        self.assertEqual(json.loads(out)["data"]["invoices"], [])

    def test_payment_promise_followup_reverse_flow(self):
        self.seed()
        self.assertEqual(
            self.run_cli("payment", "add", "--invoice", "INV-2", "--amount-minor", "25050",
                         "--date", "2026-03-04")[0],
            0,
        )
        self.assertEqual(
            self.run_cli("promise", "add", "--invoice", "INV-2", "--amount-minor", "50000",
                         "--due", "2026-03-20", "--note", "pays end of month")[0],
            0,
        )
        code, out, _ = self.run_cli("promise", "list", "--as-of", "2026-03-25", "--overdue")
        self.assertIn("pays end of month", out)
        self.assertEqual(
            self.run_cli("followup", "add", "--invoice", "INV-2", "--date", "2026-03-06",
                         "--note", "called", "--next", "2026-03-10")[0],
            0,
        )
        code, out, _ = self.run_cli("followup", "list", "--pending", "--as-of", "2026-03-10")
        self.assertIn("next contact date reached", out)
        code, out, err = self.run_cli("payment", "reverse", "1", "--reason", "bounced")
        self.assertEqual(code, 0, err)
        self.assertIn("reversed", out)

    def test_missing_database_dir_is_storage_error(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", str(self.dir / "nope" / "x.db"), "invoice", "list"])
        self.assertEqual(code, 3)

    def test_uninitialised_database(self):
        code, _, err = self.run_cli("invoice", "list")
        self.assertEqual(code, 1)
        self.assertIn("NOT_INITIALISED", err)

    def test_backup_cli_roundtrip(self):
        self.seed()
        target = str(self.dir / "copy.db")
        code, out, err = self.run_cli("backup", "export", target)
        self.assertEqual(code, 0, err)
        self.assertIn("llnzfr", out)
        other = str(self.dir / "other.db")
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            code = cli.main(["--db", other, "backup", "import", target])
        self.assertEqual(code, 0, err_buf.getvalue())

    def test_corrupt_database_exit_code(self):
        path = self.dir / "corrupt.db"
        path.write_bytes(b"this is not sqlite" * 100)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", str(path), "invoice", "list"])
        self.assertEqual(code, 3)


if __name__ == "__main__":
    unittest.main()
