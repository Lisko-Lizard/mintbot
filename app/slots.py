"""Scheduling math and request validation."""
from __future__ import annotations

from dataclasses import dataclass

import aiosqlite

from .clock import day_ceil, day_floor, now, utc_date, utc_date_to_range

MINUTE = 60
HOUR = 3600
# Mint runs Day 1 00:00 UTC -> Day 2 23:59 UTC (47h 59m)
MINT_SECONDS = 48 * HOUR - MINUTE
# 24h cooldown after mint ends -> Day 3 23:59 UTC
COOLDOWN_SECONDS = 24 * HOUR
# Next cycle always starts at 00:00 UTC (72h between 00:00 starts)
CYCLE_SECONDS = 48 * HOUR + COOLDOWN_SECONDS

BLOCKING_STATUSES = ("pending", "approved", "scheduled", "started")


@dataclass
class SlotResult:
    ok: bool
    starts_at: int | None = None
    reason: str | None = None
    next_available: int | None = None


async def _blocked_until(conn: aiosqlite.Connection, start: int) -> int | None:
    async with conn.execute(
        "SELECT MAX(cooldown_ends_at) AS until FROM mints "
        "WHERE status != 'cancelled' AND starts_at < ? AND cooldown_ends_at > ?",
        (start + CYCLE_SECONDS, start),
    ) as cur:
        return (await cur.fetchone())["until"]


async def next_free_start(conn: aiosqlite.Connection, from_ts: int) -> int:
    """First 00:00 UTC start on or after from_ts with a free 72h cycle."""
    start = day_ceil(from_ts)
    while (until := await _blocked_until(conn, start)) is not None:
        start = day_ceil(until)
    return start


async def resolve_slot(conn: aiosqlite.Connection, requested_date: str) -> SlotResult:
    """Book requested_date from 00:00 UTC if its 72h cycle overlaps no other mint."""
    start, _ = utc_date_to_range(requested_date)
    if await _blocked_until(conn, start) is None:
        return SlotResult(ok=True, starts_at=start)
    return SlotResult(ok=False, reason="requested date has no free slot",
                      next_available=await next_free_start(conn, start))


async def free_starts(conn: aiosqlite.Connection, count: int = 5) -> list[int]:
    """Upcoming free 00:00 UTC start times (ignoring pending requests)."""
    starts: list[int] = []
    t = day_floor(now())
    while len(starts) < count:
        if await _blocked_until(conn, t) is None:
            starts.append(t)
            t += CYCLE_SECONDS
        else:
            t = await next_free_start(conn, t)
    return starts


async def contested(conn: aiosqlite.Connection, starts: list[int]) -> set[int]:
    """Dates where another player already has a pending request (not booked yet)."""
    if not starts:
        return set()
    lo, hi = min(starts), max(starts) + CYCLE_SECONDS
    async with conn.execute(
        "SELECT requested_date FROM requests WHERE status='pending' "
        "AND player_id IS NOT NULL"
    ) as cur:
        rows = await cur.fetchall()
    booked = {s for s in starts}
    out: set[int] = set()
    for r in rows:
        s, _ = utc_date_to_range(r["requested_date"])
        if lo <= s <= hi and s not in await _taken_starts(conn):
            out.add(s)
    return out


async def _taken_starts(conn: aiosqlite.Connection) -> set[int]:
    async with conn.execute(
        "SELECT starts_at FROM mints WHERE status != 'cancelled'"
    ) as cur:
        return {r["starts_at"] for r in await cur.fetchall()}


async def player_has_active(conn: aiosqlite.Connection, player_id: str) -> bool:
    q = "SELECT 1 FROM requests WHERE player_id = ? AND status IN (?,?,?,?) LIMIT 1"
    async with conn.execute(q, (player_id, *BLOCKING_STATUSES)) as cur:
        return await cur.fetchone() is not None


async def validate_request(
    conn: aiosqlite.Connection, player_id: str, requested_date: str
) -> SlotResult:
    today = utc_date(now())
    if requested_date < today:
        return SlotResult(ok=False, reason="requested date is in the past")
    if await player_has_active(conn, player_id):
        return SlotResult(
            ok=False,
            reason="you already have an active or pending mint request",
        )
    return await resolve_slot(conn, requested_date)


async def expire_stale_pending(conn: aiosqlite.Connection) -> list[int]:
    today = utc_date(now())
    async with conn.execute(
        "SELECT id, requested_date FROM requests WHERE status = 'pending'"
    ) as cur:
        rows = await cur.fetchall()
    expired: list[int] = []
    ts = now()
    for r in rows:
        if r["requested_date"] < today:
            await conn.execute(
                "UPDATE requests SET status='expired', expired_at=? WHERE id=?",
                (ts, r["id"]),
            )
            expired.append(r["id"])
    if expired:
        await conn.commit()
    return expired