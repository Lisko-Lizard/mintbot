"""Scheduling math and request validation."""
from __future__ import annotations

from dataclasses import dataclass

import aiosqlite

from .clock import now, utc_date, utc_date_to_range

HOUR = 3600
MINT_SECONDS = 48 * HOUR
COOLDOWN_SECONDS = 24 * HOUR
CYCLE_SECONDS = MINT_SECONDS + COOLDOWN_SECONDS  # 72h

BLOCKING_STATUSES = ("pending", "approved", "scheduled", "started")
OCCUPYING_MINT_STATUSES = ("scheduled", "started")


@dataclass
class SlotResult:
    ok: bool
    starts_at: int | None = None
    reason: str | None = None
    next_available: int | None = None


async def last_anchor(conn: aiosqlite.Connection) -> int | None:
    """Epoch of the most recent mint that actually started."""
    async with conn.execute(
        "SELECT started_at, starts_at FROM mints "
        "WHERE status IN ('started','completed') "
        "ORDER BY COALESCE(started_at, starts_at) DESC LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    return row["started_at"] if row["started_at"] is not None else row["starts_at"]


async def occupied_starts(conn: aiosqlite.Connection) -> set[int]:
    """starts_at values already reserved by scheduled/started mints."""
    async with conn.execute(
        "SELECT starts_at FROM mints WHERE status IN (?,?)",
        OCCUPYING_MINT_STATUSES,
    ) as cur:
        return {r["starts_at"] for r in await cur.fetchall()}


async def next_free_start(conn: aiosqlite.Connection, from_ts: int | None = None) -> int:
    """Earliest legal start >= from_ts, skipping occupied slots."""
    t = from_ts if from_ts is not None else now()
    anchor = await last_anchor(conn)
    occupied = await occupied_starts(conn)
    candidate = t if anchor is None else max(anchor + CYCLE_SECONDS, t)
    while candidate in occupied:
        candidate += CYCLE_SECONDS
    return candidate


async def resolve_slot(conn: aiosqlite.Connection, requested_date: str) -> SlotResult:
    """
    Assign the first 72h-anchored slot (not already reserved) that lands on
    requested_date (UTC). Walk forward from max(anchor+72h, now).
    """
    day_start, day_end = utc_date_to_range(requested_date)
    anchor = await last_anchor(conn)
    occupied = await occupied_starts(conn)

    base = now() if anchor is None else max(anchor + CYCLE_SECONDS, now())
    t = base
    if t >= day_end:
        nxt = base
        while nxt in occupied:
            nxt += CYCLE_SECONDS
        return SlotResult(ok=False, reason="requested date has no free slot",
                          next_available=nxt)
    while t < day_end:
        if day_start <= t < day_end and t not in occupied:
            return SlotResult(ok=True, starts_at=t)
        t += CYCLE_SECONDS
    nxt = base
    while nxt in occupied:
        nxt += CYCLE_SECONDS
    return SlotResult(ok=False, reason="requested date has no free slot",
                      next_available=nxt)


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