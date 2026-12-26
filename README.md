<p align="center">
  <img src="assets/banner.svg" alt="receiptlark banner" width="100%">
</p>

<h1 align="center">receiptlark</h1>

<p align="center">
  <a href="https://github.com/llnzfr/receiptlark/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/llnzfr/receiptlark/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776ab?logo=python&logoColor=white">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green">
  <img alt="Dependencies: none" src="https://img.shields.io/badge/dependencies-none-brightgreen">
  <a href="https://github.com/llnzfr/receiptlark/stargazers"><img alt="GitHub stars" src="https://img.shields.io/github/stars/llnzfr/receiptlark?style=flat&logo=github"></a>
  <a href="https://7owy.fun"><img alt="Support on 7owy.fun" src="https://img.shields.io/badge/%E2%98%95_support-7owy.fun-ff6f91"></a>
</p>

**A local, offline receivables desk for freelancers and small businesses.** Track who
owes what, since when, what they promised, and which bank payment pays which invoice —
with plain CSV files, one SQLite database and no cloud account.

`receiptlark` does not create invoices and does not send e-mail. It covers the part that
accounting software leaves to your spreadsheet: the collection follow-up.

```
$ receiptlark aging --as-of 2026-04-01
as of 2026-04-01

bucket  invoices  balance (USD)
------  --------  -------------
0-30    0         USD 0.00
31-60   1         USD 420.00
61-90   0         USD 0.00
90+     0         USD 0.00
total   1         USD 420.00
— llnzfr · receiptlark 1.0.0
```

## Why

Intuit QuickBooks' [2026 Small Business Late Payments
Report](https://quickbooks.intuit.com/r/small-business-data/small-business-late-payments-report-2026)
found that 59% of surveyed small businesses had invoices overdue by 30 days or more.
[Freelancers and small
businesses](https://www.reddit.com/r/smallbusiness/comments/1wclu7e/anyone_else_struggle_to_keep_track_of_unpaid)
describe the same gap: the invoice is in the tool, the conversation about it is not.
"Who promised to pay when" lives in an inbox or a spreadsheet.

`receiptlark` puts that conversation next to the money:

- import invoices from CSV, or add them one by one;
- import the bank statement CSV, then **suggest** which invoice a credit pays (it never
  reconciles without you);
- record partial payments, credits and reversals with a full audit trail;
- record promises to pay and follow-up contacts, and list what is due to chase;
- print aging buckets per currency, as text or JSON.

## Install

Python 3.11 or newer. No dependencies.

```console
$ pip install receiptlark
```

Or run it from a checkout: `pip install -e .` and then `receiptlark --help`.

## Quick start

The [`examples/`](examples/) folder has an invoice CSV and a bank CSV.

```console
$ receiptlark --db books.db init
$ receiptlark --db books.db invoice import examples/invoices.csv --confirm
$ receiptlark --db books.db bank import examples/bank.csv --account CHECKING --confirm
$ receiptlark --db books.db match suggest --as-of 2026-03-31
$ receiptlark --db books.db reconcile 1 --to INV-1001=120000
$ receiptlark --db books.db reconcile 3 --to INV-1002=75050
$ receiptlark --db books.db aging --as-of 2026-04-01
```

`match suggest` output (truncated):

```
txn 1  2026-02-02  EUR 1,200.00  ACME STUDIO PAYMENT INV-1001
invoice   client       outstanding   score  reasons
--------  -----------  ------------  -----  --------------------------------------------------
INV-1001  Acme Studio  EUR 1,200.00  100    exact outstanding amount, invoice number in description, ...
```

## Commands

Global options (before or after the command): `--db PATH` (default `receiptlark.db`),
`--format text|json` (default `text`). All amounts on the command line are integers in
minor units (`--amount-minor 120000` is 1,200.00 EUR).

| Command | What it does |
| --- | --- |
| `init` | create the database |
| `invoice add --number N --client C --currency EUR --issued D --due D --amount-minor N [--reference R]` | record one invoice |
| `invoice import FILE [--confirm] [--date-format auto\|iso\|dmy\|mdy]` | validate an invoice CSV; without `--confirm` it is a preview and writes nothing |
| `invoice list [--status open\|partial\|paid\|overdue] [--as-of D]` | balances and derived status |
| `bank import FILE --account A [--confirm] [--date-format ...]` | import a bank statement CSV |
| `match suggest [--window-days 3] [--as-of D]` | score possible invoice matches for unmatched credits |
| `reconcile TXN --to INVOICE=MINOR [--to ...]` | turn one bank credit into a payment with allocations; the rest becomes a credit |
| `reconcile TXN --ignore` | mark a transaction as not relevant |
| `payment add --invoice N --amount-minor N --date D [--method M] [--reference R]` | record a payment that is not in a bank file |
| `payment reverse PAYMENT --reason TEXT` | reverse a payment (it is never deleted) |
| `payment list [--unapplied]` | all payments, or only those with unallocated credit |
| `credit list` / `credit apply --payment P --invoice N --amount-minor N` | see and use unallocated credit |
| `promise add --invoice N --amount-minor N --due D [--note T]` | record a promise to pay |
| `promise close PROMISE --state kept\|broken\|cancelled` | close a promise |
| `promise list [--overdue] [--as-of D]` | open promises; `--overdue` shows broken dates |
| `followup add --invoice N --date D --note T [--next D]` | record a contact |
| `followup close FOLLOWUP` | mark a follow-up done |
| `followup list [--pending] [--as-of D]` | all contacts, or only those due now |
| `aging [--as-of D]` | overdue balances in buckets `0-30`, `31-60`, `61-90`, `90+`, per currency |
| `backup export FILE` / `backup import FILE --force` | consistent SQLite copies with SHA-256 |
| `--version` | `receiptlark 1.0.0 (llnzfr)` |

Exit codes: `0` success, `1` validation or domain error (rejected rows, not found,
constraint), `2` command-line usage error, `3` storage or environment error (corrupt
database, missing directory, failed backup).

Every text output ends with `— llnzfr · receiptlark 1.0.0`. Every JSON output carries
`"watermark": "llnzfr"`.

## CSV formats

UTF-8 with or without BOM. The delimiter (`,` `;` or tab) is detected from the header.
Header names are case-insensitive and accept spaces or dashes instead of underscores.

**Invoices** — `number,client,currency,issued_on,due_on,amount[,reference]`, or
`amount_minor` instead of `amount` (if both are present they must agree).

**Bank** — `booked_on,description,amount,currency[,reference][,external_id]`.
A positive amount is a credit (candidate for reconciliation); a negative amount is a
debit and is stored but not suggested.

Dates are `YYYY-MM-DD` by default. Local formats are **rejected as ambiguous** unless
you pass `--date-format dmy` or `--date-format mdy`.

Imports are all-or-nothing: if one row fails, `--confirm` writes nothing and exits with
`1`. Each failed row is reported with its row number, a stable code and a message:
`BAD_DATE`, `AMBIGUOUS_DATE`, `TOO_MANY_DECIMALS`, `BAD_AMOUNT`, `BAD_CURRENCY`,
`DUPLICATE_INVOICE`, `DUPLICATE_TXN`, `INVALID_ROW`, `MISSING_COLUMN`, `BAD_DIALECT`,
`BAD_ENCODING`, `EMPTY_FILE`.

Bank rows are de-duplicated by a SHA-256 fingerprint of account, date, amount, currency
and `external_id` (or reference and description when there is no `external_id`).

## Rules you can rely on

- **Money is integer minor units.** Amounts are parsed with `Decimal`; floats are never
  used. Known zero-decimal currencies (`JPY`, `CLP`, `KRW`, `VND`, ...) and three-decimal
  currencies (`KWD`, `BHD`, `OMR`, ...) are listed in
  [`money.py`](src/receiptlark/money.py); other three-letter codes use two decimals.
- **Currencies are never mixed or converted.** Allocations must share the payment and
  invoice currency, and aging totals are reported per currency.
- **Nothing is deleted or edited in place.** Invoices, payments and allocations are
  immutable at the SQLite level; SQL triggers reject `UPDATE` and `DELETE`. Corrections
  are reversals. Reversing a payment frees the invoice balance and puts its bank
  transaction back to `unmatched`.
- **Allocations cannot overpay.** Triggers enforce that allocations never exceed the
  payment or the invoice total. A bank credit larger than the allocations leaves the
  difference as a credit you can apply later with `credit apply`.
- **Suggestions never act.** `match suggest` scores exact outstanding amount (50),
  invoice number in the description (25), client name (15) and date within
  `--window-days` of the due date (10); `reconcile` needs your explicit `--to`.
- **Aging:** only invoices with an outstanding balance and `due_on < as-of` count.
  Days are calendar days: `1-30` → `0-30`, `31-60`, `61-90`, `91+` → `90+`. An invoice
  due today is not overdue yet.
- **Promises do not move money.** A promise is overdue when it is still open and its date
  is before the report date.
- **Follow-ups are pending** when they are open and either their `next` date has been
  reached, or the invoice is overdue with no open promise and no `next` date.
- **JSON is stable.** Every response uses the envelope
  `{schema_version, watermark, command, ok, data, warnings, errors}`, with
  `schema_version: "1"`; fields are not removed or retyped within version 1.
- **Business dates have no time zone.** `--as-of` defaults to today's local date;
  technical timestamps are stored in UTC ISO-8601.

## JSON example

```console
$ receiptlark --db books.db --format json aging --as-of 2026-04-01
{
  "schema_version": "1",
  "watermark": "llnzfr",
  "command": "aging",
  "ok": true,
  "data": {
    "as_of": "2026-04-01",
    "currencies": [
      {
        "currency": "USD",
        "total_minor": 42000,
        "invoices": [...],
        "buckets": [
          {"name": "0-30", "invoice_count": 0, "amount_minor": 0},
          {"name": "31-60", "invoice_count": 1, "amount_minor": 42000},
          {"name": "61-90", "invoice_count": 0, "amount_minor": 0},
          {"name": "90+", "invoice_count": 0, "amount_minor": 0}
        ]
      }
    ]
  },
  "warnings": [],
  "errors": []
}
```

An error keeps the same envelope with `"ok": false` and an `errors` entry
`{code, message, details}`.

## Backup

`receiptlark` keeps everything in one SQLite file. `backup export FILE` writes a
consistent copy with the SQLite backup API and prints its size and SHA-256.
`backup import FILE --force` validates the schema version and atomically replaces the
target database. Keep the exported file somewhere else.

## What is out of scope

Multi-user access, a server, bank APIs and OFX/QIF import, e-mail or reminders,
invoice PDFs, taxes, exchange rates, automatic reconciliation, and editing past
records. Those belong to accounting suites; `receiptlark` stays a small local desk.

## Development

```console
$ python -m unittest discover -s tests -v
```

65 unit tests cover money parsing, CSV dialects, import atomicity, reconciliation,
credits, reversals, triggers, promises, follow-ups, aging boundaries, backup round trips
and the CLI (exit codes, JSON envelope, watermark). CI runs them on Python 3.11 to 3.14.

## License

MIT © 2026 llnzfr. See [LICENSE](LICENSE).

## Support this project

If this tool saves you time, you can support its development with crypto:

| Coin | Address |
| --- | --- |
| Bitcoin (BTC) | `bc1qnj5js9852vjmumhcdaha4mnhc7xts35s72cgwj` |
| Ethereum (ETH and EVM chains) | `0x4d294f2d6Aa0561c57BaBF7Bb232F51cC478Ccbe` |
| Solana (SOL) | `2td52UovFixDkG745QpEkVZaACpBnH1EdDWKej9oihLy` |

More about me at [7owy.fun](https://7owy.fun) · GitHub [@llnzfr](https://github.com/llnzfr).
