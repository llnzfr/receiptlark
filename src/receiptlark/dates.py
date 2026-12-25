"""Civil-date parsing. Business dates are calendar days; no time zones apply."""

import re
from datetime import date

_ISO = re.compile(r"^(\d{4})[-/](\d{2})[-/](\d{2})$")
_DMY = re.compile(r"^(\d{1,2})([/.-])(\d{1,2})\2(\d{4})$")
_MDY = _DMY

DATE_FORMATS = ("auto", "iso", "dmy", "mdy")


class DateError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _check(year: str, month: str, day: str, text: str) -> str:
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        raise DateError("BAD_DATE", f"invalid date: {text!r}") from None


def parse_date(text: str, fmt: str = "auto") -> str:
    """Return an ISO date (YYYY-MM-DD) or raise DateError."""
    if fmt not in DATE_FORMATS:
        raise DateError("BAD_DATE", f"unknown date format: {fmt!r}")
    raw = (text or "").strip()
    match = _ISO.match(raw)
    if match and fmt in ("auto", "iso"):
        return _check(match.group(1), match.group(2), match.group(3), raw)
    if fmt in ("dmy", "mdy"):
        match = (_DMY if fmt == "dmy" else _MDY).match(raw)
        if match:
            first, _sep, second, year = match.groups()
            if fmt == "dmy":
                return _check(year, second, first, raw)
            return _check(year, first, second, raw)
        raise DateError("BAD_DATE", f"invalid {fmt} date: {raw!r}")
    if fmt == "iso":
        raise DateError("BAD_DATE", f"invalid ISO date: {raw!r}")
    # auto: anything shaped like a local date is ambiguous and is rejected.
    match = _DMY.match(raw)
    if match:
        first, _sep, second, _year = match.groups()
        if int(first) <= 31 and int(second) <= 31:
            raise DateError(
                "AMBIGUOUS_DATE",
                f"date {raw!r} is ambiguous; use YYYY-MM-DD or --date-format",
            )
    raise DateError("BAD_DATE", f"invalid ISO date: {raw!r}")


def today_iso(as_of: str | None = None) -> str:
    if as_of is None:
        return date.today().isoformat()
    try:
        return date.fromisoformat(as_of).isoformat()
    except ValueError:
        raise DateError("BAD_DATE", f"invalid --as-of date: {as_of!r}") from None


def days_between(earlier: str, later: str) -> int:
    return (date.fromisoformat(later) - date.fromisoformat(earlier)).days
