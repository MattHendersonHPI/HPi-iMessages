"""Apple backup timestamps, converted to Eastern time.

iOS does not store Unix time. Message dates count from 2001-01-01 00:00:00 UTC.
Older databases store whole seconds. From about iOS 11 the same columns store
nanoseconds. A value above 1e12 cannot be seconds (that would be tens of
thousands of years out), so that cutoff tells the two apart without an iOS
version. Zero and negative values are drafts or empty fields, not real times.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# Seconds between the Unix epoch and the Apple epoch.
APPLE_EPOCH = 978_307_200
# Above this, the column is nanoseconds. Below it, the column is seconds.
NANO_THRESHOLD = 1_000_000_000_000
EASTERN = ZoneInfo("America/New_York")


def apple_to_utc(raw: object) -> datetime | None:
    """Convert one Apple timestamp to an aware UTC datetime.

    Returns None for blank, zero, negative, or overflowing values. Python
    datetimes stop at microseconds, so a nanosecond value is truncated there.
    The original integer is kept beside the formatted time in the CSV.
    """
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if value > NANO_THRESHOLD:
        seconds = value / 1_000_000_000
    else:
        seconds = float(value)
    try:
        return datetime.fromtimestamp(seconds + APPLE_EPOCH, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def to_eastern(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    return moment.astimezone(EASTERN)


def format_eastern(moment: datetime | None) -> str:
    """ISO-8601 in America/New_York, including the EST/EDT offset."""
    local = to_eastern(moment)
    if local is None:
        return ""
    return local.isoformat(timespec="microseconds")


def format_utc(moment: datetime | None) -> str:
    if moment is None:
        return ""
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def file_stamp(moment: datetime | None) -> str:
    """Timestamp safe to use in a Windows file name."""
    local = to_eastern(moment)
    if local is None:
        return "undated"
    return local.strftime("%Y-%m-%d_%H%M%S")


def parse_date_range(start_text: str, end_text: str) -> tuple[datetime | None, datetime | None]:
    """Parse inclusive Eastern calendar dates.

    The end value returned is exclusive: it is midnight at the start of the
    day after the end date, so the end date itself is included through
    23:59:59.999999 Eastern. Blank text means that side is open.
    """
    start = _parse_day_start(start_text, "start")
    end_day = _parse_day_start(end_text, "end")
    end = None if end_day is None else end_day + timedelta(days=1)
    if start is not None and end is not None and end <= start:
        raise ValueError("The end date is before the start date.")
    return start, end


def describe_range(start_text: str, end_text: str) -> str:
    start = start_text.strip() or "beginning"
    end = end_text.strip() or "end of the backup"
    return f"{start} through {end}, Eastern time, end date included"


def _parse_day_start(text: str, which: str) -> datetime | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        day = datetime.strptime(cleaned, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(
            f"The {which} date must be YYYY-MM-DD. {cleaned!r} is not in that form."
        ) from exc
    return datetime(day.year, day.month, day.day, tzinfo=EASTERN)
