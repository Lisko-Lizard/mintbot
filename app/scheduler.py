"""Restart-safe polling scheduler for mint events."""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

import aiosqlite

from . import announce, db
from .clock import DAY, now
from .slots import expire_stale_pending

log = logging.getLogger("mintbot.scheduler")

SendFn = Callable[[str], Awaitable[None]]
ExpiredFn = Callable[[int], Awaitable[None]]


class Scheduler:
    def __init__(self, db_path: str, channel_send: SendFn, poll_seconds: int = 30,
                 on_expired: ExpiredFn | None = None,
                 link: Callable[[str], str] = str):
        self.db_path = db_path
        self.send = channel_send
        self.poll_seconds = poll_seconds
        self.on_expired = on_expired
        self.link = link  # coords -> clickable coords
        self._stop = asyncio.Event()

    async def start(self) -> None:
        await self._rearm_log()
        task = asyncio.create_task(self._loop())
        await self._stop.wait()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def stop(self) -> None:
        self._stop.set()

    async def _rearm_log(self) -> None:
        conn = await db.connect(self.db_path)
        try:
            async with conn.execute(
                "SELECT COUNT(*) AS c FROM events WHERE sent_at IS NULL"
            ) as cur:
                pending = (await cur.fetchone())["c"]
            async with conn.execute(
                "SELECT COUNT(*) AS c FROM events "
                "WHERE sent_at IS NULL AND due_at <= ?", (now(),)
            ) as cur:
                unsent_due = (await cur.fetchone())["c"]
            log.info("re-armed %d pending events, %d unsent reminders/due",
                     pending, unsent_due)
        finally:
            await conn.close()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._tick()
            except Exception:
                log.exception("scheduler tick failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_seconds)
            except asyncio.TimeoutError:
                pass

    async def _tick(self) -> None:
        conn = await db.connect(self.db_path)
        try:
            expired = await expire_stale_pending(conn)
            for rid in expired:
                if self.on_expired:
                    await self.on_expired(rid)
                async with conn.execute(
                    "SELECT player_id, requested_date FROM requests WHERE id=?", (rid,)
                ) as cur:
                    r = await cur.fetchone()
                if r:
                    await self.send(announce.expired(rid, r["player_id"],
                                                     r["requested_date"]))

            async with conn.execute(
                "SELECT e.id, e.mint_id, e.event_type, e.due_at, "
                "       m.player_id, m.coords, m.mint_ends_at "
                "FROM events e JOIN mints m ON m.id = e.mint_id "
                "WHERE e.sent_at IS NULL AND e.due_at <= ? "
                # If one mint ends as another starts, close the old one first.
                "ORDER BY e.due_at ASC, e.event_type = 'mint_start' ASC", (now(),)
            ) as cur:
                due = await cur.fetchall()

            for ev in due:
                await self._dispatch(conn, ev)
                await conn.execute(
                    "UPDATE events SET sent_at=? WHERE id=?", (now(), ev["id"])
                )
                await conn.commit()
        finally:
            await conn.close()

    async def _dispatch(self, conn: aiosqlite.Connection, ev: aiosqlite.Row) -> None:
        et = ev["event_type"]
        # Each message is about one day. After downtime, days that are over are
        # skipped; only the mint's status is brought up to date.
        is_today = ev["due_at"] > now() - DAY

        if et in ("mint_start", "mint_day2"):
            if is_today:
                await self.send(announce.minting(
                    ev["player_id"], self.link(ev["coords"]), ev["mint_ends_at"]))
            if et == "mint_start":
                await conn.execute(
                    "UPDATE mints SET status='started', started_at=? "
                    "WHERE id=? AND status='scheduled'",
                    (now(), ev["mint_id"]),
                )
                await conn.commit()

        elif et == "mint_end":
            await conn.execute(
                "UPDATE mints SET status='completed', completed_at=? WHERE id=?",
                (now(), ev["mint_id"]),
            )
            await conn.execute(
                "UPDATE requests SET status='completed' WHERE id = "
                "(SELECT request_id FROM mints WHERE id=?)", (ev["mint_id"],)
            )
            await conn.commit()
            # After Start Now another mint can be running on this one's day off.
            if is_today and not await _someone_minting(conn):
                nxt = await _next_scheduled(conn)
                await self.send(announce.day_off(
                    nxt["player_id"], self.link(nxt["coords"]), nxt["starts_at"])
                    if nxt else announce.day_off())


async def _someone_minting(conn: aiosqlite.Connection) -> bool:
    async with conn.execute(
        "SELECT 1 FROM mints WHERE status IN ('scheduled','started') "
        "AND starts_at <= ? AND mint_ends_at > ? LIMIT 1", (now(), now())
    ) as cur:
        return await cur.fetchone() is not None


async def _next_scheduled(conn: aiosqlite.Connection) -> aiosqlite.Row | None:
    async with conn.execute(
        "SELECT player_id, coords, starts_at FROM mints "
        "WHERE status='scheduled' ORDER BY starts_at ASC LIMIT 1"
    ) as cur:
        return await cur.fetchone()