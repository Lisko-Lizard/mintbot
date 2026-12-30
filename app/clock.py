"""UTC time helpers. All timestamps are integer Unix epoch seconds (UTC)."""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

_OFFSET = int(os.getenv("TEST_CLOCK_OFFSET_SECONDS", "0") or "0")


def now() -> int:
    return int(time.time()) + _OFFSET


def utc_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_date_to_range(date_str: str) -> tuple[int, int]:
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    start = int(dt.timestamp())
    return start, start + 86400


def fmt(ts: int | None) -> str:
    if ts is None:
        return "—"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def valid_utc_date(s: str) -> bool:
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except ValueError:
        return False