"""Exact money handling. Amounts are integers in minor units; floats are never used."""

from decimal import Decimal, InvalidOperation

# ISO 4217 currencies whose minor unit exponent is not 2. Everything else
# accepted (three ASCII letters) is treated as exponent 2; this table is the
# one documented in the README.
ZERO_DECIMAL = frozenset(
    {
        "BIF",
        "CLP",
        "DJF",
        "GNF",
        "ISK",
        "JPY",
        "KMF",
        "KRW",
        "PYG",
        "RWF",
        "UGX",
        "UYI",
        "VND",
        "VUV",
        "XAF",
        "XOF",
        "XPF",
    }
)
THREE_DECIMAL = frozenset(
    {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}
)


class MoneyError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def valid_currency(code: object) -> bool:
    return (
        isinstance(code, str)
        and len(code) == 3
        and code.isascii()
        and code.isalpha()
        and code == code.upper()
    )


def currency_exponent(code: str) -> int:
    if code in ZERO_DECIMAL:
        return 0
    if code in THREE_DECIMAL:
        return 3
    return 2


def parse_major(text: str, currency: str, allow_negative: bool = False) -> int:
    """Parse a decimal amount ("1234.50") into integer minor units exactly."""
    if not valid_currency(currency):
        raise MoneyError("BAD_CURRENCY", f"invalid currency code: {currency!r}")
    if not isinstance(text, str):
        raise MoneyError("BAD_AMOUNT", "amount must be text")
    raw = text.strip()
    if not raw:
        raise MoneyError("BAD_AMOUNT", "amount is empty")
    if "," in raw or " " in raw or "_" in raw:
        raise MoneyError(
            "BAD_AMOUNT",
            f"amount {raw!r} must not use thousands separators or spaces",
        )
    if any(ch in raw.lower() for ch in ("e", "n", "i")):
        raise MoneyError("BAD_AMOUNT", f"amount {raw!r} is not a plain decimal")
    body = raw[1:] if raw[0] in "+-" else raw
    if not body or body.count(".") > 1 or not body.replace(".", "").isdigit():
        raise MoneyError("BAD_AMOUNT", f"amount {raw!r} is not a decimal number")
    negative = raw[0] == "-"
    if negative and not allow_negative:
        raise MoneyError("BAD_AMOUNT", f"amount {raw!r} must not be negative")
    exponent = currency_exponent(currency)
    decimals = body.split(".", 1)[1] if "." in body else ""
    if len(decimals) > exponent:
        raise MoneyError(
            "TOO_MANY_DECIMALS",
            f"amount {raw!r} has more than {exponent} decimal(s) for {currency}",
        )
    digits = (decimals + "0" * (exponent - len(decimals))).lstrip("0")
    whole = body.split(".", 1)[0] or "0"
    try:
        value = Decimal(int(whole) if whole.isdigit() else 0)
    except (InvalidOperation, ValueError):
        raise MoneyError("BAD_AMOUNT", f"amount {raw!r} is not a decimal number")
    minor = int(value) * (10**exponent)
    if digits:
        minor += int(digits)
    if minor == 0:
        raise MoneyError("BAD_AMOUNT", f"amount {raw!r} must not be zero")
    return -minor if negative else minor


def format_minor(minor: int, currency: str) -> str:
    """Format integer minor units for people: "EUR 1,234.50"."""
    exponent = currency_exponent(currency)
    sign = "-" if minor < 0 else ""
    value = abs(int(minor))
    if exponent == 0:
        return f"{currency} {sign}{value:,}"
    scale = 10**exponent
    whole, frac = divmod(value, scale)
    return f"{currency} {sign}{whole:,}.{frac:0{exponent}d}"
