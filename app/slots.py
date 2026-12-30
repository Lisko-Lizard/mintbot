"""Scheduling math and request validation."""
from __future__ import annotations

from dataclasses import dataclass

import aiosqlite

from .clock import day_floor, day_start, now, utc_date

HOUR = 3600
MINT_SECONDS = 48 * HOUR
COOLDOWN_SECONDS = 24 * HOUR
CYCLE_SECONDS = MINT_SECONDS + COOLDOWN_SECONDS  # 72h

# Mints can only start on this date and every third day after (or before) it.
FIRST_START = day_start("2027-01-01")

BLOCKING_STATUSES = ("pending", "approved", "scheduled", "started")


@dataclass
class SlotResult:
    ok: bool
    starts_at: int | None = None
    reason: str | None = None
    next_available: int | None = None


async def _blocked_until(conn: aiosqlite.Connection, start: int) -> int | None:
    """
    End of the latest mint cycle overlapping a 72h cycle beginning at `start`,
    or None if that cycle is free. Completed mints count until their cooldown ends.
    """
    async with conn.execute(
        "SELECT MAX(cooldown_ends_at) AS until FROM mints "
        "WHERE status != 'cancelled' AND starts_at < ? AND cooldown_ends_at > ?",
        (start + CYCLE_SECONDS, start),
    ) as cur:
        return (await cur.fetchone())["until"]


def _next_start_day(ts: int) -> int:
    """First start day at or after ts."""
    return ts + (FIRST_START - ts) % CYCLE_SECONDS


def is_start_day(ts: int) -> bool:
    return ts == _next_start_day(ts)


async def blocking_mint(conn: aiosqlite.Connection, start: int) -> aiosqlite.Row | None:
    """A mint whose 72h cycle overlaps one beginning at `start`."""
    async with conn.execute(
        "SELECT request_id, player_id, starts_at FROM mints "
        "WHERE status != 'cancelled' AND starts_at < ? AND cooldown_ends_at > ? "
        "ORDER BY starts_at LIMIT 1", (start + CYCLE_SECONDS, start),
    ) as cur:
        return await cur.fetchone()


async def next_free_start(conn: aiosqlite.Connection, from_ts: int) -> int:
    """First start day at or after from_ts with a free 72h cycle."""
    start = _next_start_day(from_ts)
    while (until := await _blocked_until(conn, start)) is not None:
        start = _next_start_day(until)
    return start


async def free_starts(conn: aiosqlite.Connection, limit: int) -> list[int]:
    """The next `limit` dates a mint can start on. Today counts if it is a start day."""
    out: list[int] = []
    start = day_floor(now())
    while len(out) < limit:
        start = await next_free_start(conn, start)
        out.append(start)
        start += CYCLE_SECONDS
    return out


async def trade_dates(conn: aiosqlite.Connection, req_id: int,
                      limit: int) -> list[tuple[int, aiosqlite.Row | None]]:
    """
    The next `limit` dates request `req_id` can move to: free ones (None) and
    ones booked by another mint that has not started, which it can trade with.
    """
    async with conn.execute(
        "SELECT request_id, player_id, coords, starts_at FROM mints "
        "WHERE status='scheduled' AND starts_at > ?", (now(),)
    ) as cur:
        booked = {m["starts_at"]: m for m in await cur.fetchall()}
    out: list[tuple[int, aiosqlite.Row | None]] = []
    start = _next_start_day(day_floor(now()))
    while len(out) < limit:
        m = booked.get(start)
        if m is None:
            if await _blocked_until(conn, start) is None:
                out.append((start, None))
        elif m["request_id"] != req_id:
            out.append((start, m))
        start += CYCLE_SECONDS
    return out


async def contested(conn: aiosqlite.Connection, starts: list[int]) -> set[int]:
    """Which of `starts` would clash with a request still waiting for review."""
    async with conn.execute(
        "SELECT requested_date FROM requests WHERE status='pending'"
    ) as cur:
        pending = [day_start(r["requested_date"]) for r in await cur.fetchall()]
    return {t for t in starts if any(abs(t - p) < CYCLE_SECONDS for p in pending)}


async def resolve_slot(conn: aiosqlite.Connection, requested_date: str) -> SlotResult:
    """Book requested_date if it is a start day and its cycle overlaps no other mint."""
    start = day_start(requested_date)
    today = day_floor(now())
    if start < today:
        reason = "it is in the past"
    elif not is_start_day(start):
        reason = "mints only start every third day"
    elif await _blocked_until(conn, start) is not None:
        reason = "it overlaps another mint or its day off"
    else:
        return SlotResult(ok=True, starts_at=start)
    return SlotResult(ok=False, reason=reason,
                      next_available=await next_free_start(conn, max(start, today)))


async def player_has_active(conn: aiosqlite.Connection, player_id: str) -> bool:
    q = "SELECT 1 FROM requests WHERE player_id = ? AND status IN (?,?,?,?) LIMIT 1"
    async with conn.execute(q, (player_id, *BLOCKING_STATUSES)) as cur:
        return await cur.fetchone() is not None


async def expire_stale_pending(conn: aiosqlite.Connection) -> list[int]:
    async with conn.execute(
        "SELECT id FROM requests WHERE status='pending' AND requested_date < ?",
        (utc_date(now()),),
    ) as cur:
        rows = await cur.fetchall()
    expired: list[int] = []
    for r in rows:
        # Council may decide between the read above and this write.
        async with conn.execute(
            "UPDATE requests SET status='expired', expired_at=? "
            "WHERE id=? AND status='pending'", (now(), r["id"]),
        ) as cur:
            if cur.rowcount:
                expired.append(r["id"])
    if rows:
        await conn.commit()
    return expired
