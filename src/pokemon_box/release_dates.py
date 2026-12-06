"""Validated Japanese release dates for native Google Sheets date cells."""
from datetime import date


SHEETS_EPOCH = date(1899, 12, 30)


def sheets_date_serial(iso_date: str) -> int:
    """Convert a confirmed YYYY-MM-DD date to a Sheets numeric date value."""
    if not isinstance(iso_date, str) or len(iso_date) != 10:
        raise ValueError("release date must use YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(iso_date)
    except ValueError as exc:
        raise ValueError("invalid release date") from exc
    if parsed <= SHEETS_EPOCH:
        raise ValueError("release date precedes Sheets epoch")
    return (parsed - SHEETS_EPOCH).days


def serial_to_iso_date(value: int) -> str:
    if type(value) is not int or value <= 0:
        raise ValueError("Sheets release date must be a positive integer")
    return date.fromordinal(SHEETS_EPOCH.toordinal() + value).isoformat()
