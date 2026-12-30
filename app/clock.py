"""UTC time helpers. All timestamps are integer Unix epoch seconds (UTC)."""
from __future__ import annotations

import os
import re
import time
from datetime import date, datetime, timezone

DAY = 86400
MONTH_NAMES = ("january", "february", "march", "april", "may", "june", "july",
               "august", "september", "october", "november", "december")
MONTHS = tuple(n[:3].capitalize() for n in MONTH_NAMES)

_OFFSET = int(os.getenv("TEST_CLOCK_OFFSET_SECONDS", "0") or "0")


def now() -> int:
    return int(time.time()) + _OFFSET


def utc_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_date_to_range(date_str: str) -> tuple[int, int]:
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    start = int(dt.timestamp())
    return start, start + 86400


def day_floor(ts: int) -> int:
    return ts - ts % DAY


def day_ceil(ts: int) -> int:
    return day_floor(ts + DAY - 1)


def _day_month(dt: datetime) -> str:
    return f"{dt.day} {MONTHS[dt.month - 1]}"


def fmt(ts: int | None) -> str:
    if ts is None:
        return "—"
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return f"{_day_month(dt)} {dt:%H:%M} UTC"


def fmt_date(date_str: str) -> str:
    """Stored YYYY-MM-DD -> '1 Jan'."""
    return _day_month(datetime.strptime(date_str, "%Y-%m-%d"))


def parse_date(s: str) -> str | None:
    """
    Parse '1 Jan' or '1/1' (day/month) to YYYY-MM-DD, or None if invalid.
    The year is the one that puts the date closest to today, so '1 Jan' in
    December is next year while yesterday stays in the past.
    """
    m = re.fullmatch(r"(\d{1,2})\s*/\s*(\d{1,2})", s.strip())
    if m:
        day, month = int(m[1]), int(m[2])
    else:
        m = re.fullmatch(r"(\d{1,2})\s*([a-z]{3,9})", s.strip().lower())
        if not m:
            return None
        names = [i for i, name in enumerate(MONTH_NAMES, 1)
                 if name.startswith(m[2])]
        if len(names) != 1:
            return None
        day, month = int(m[1]), names[0]
    today = datetime.fromtimestamp(now(), tz=timezone.utc).date()
    options = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            options.append(date(year, month, day))
        except ValueError:
            pass
    if not options:
        return None
    return min(options, key=lambda d: abs((d - today).days)).isoformat()