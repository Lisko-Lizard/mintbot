"""
Every change to requests and mints goes through here.

Writes run one at a time inside a transaction: if two council members
click at once, the first wins and the second gets a BookingError.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import aiosqlite

from . import audit
from .clock import day_floor, day_start, fmt, fmt_day, fmt_end, now, utc_date
from .slots import (
    CYCLE_SECONDS, MINT_SECONDS, SlotResult, blocking_mint, is_start_day, player_has_active,
    resolve_slot,
)

NO_COORDS = "not set"  # an imported mint whose village is not known yet


class BookingError(Exception):
    """A refusal, worded for the person who asked."""


@dataclass(frozen=True)
class ImportRow:
    """A mint from the hand-kept list."""
    start: int
    player_id: str
    coords: str
    name: str  # for messages only


@dataclass
class ImportPlan:
    new: list[ImportRow] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def clean_coords(text: str) -> str:
    """Normalise '512/487', '(512 | 487)' etc. to '512|487'."""
    hit = re.fullmatch(r"\(?\s*(\d{1,3})\s*[|/,:; ]\s*(\d{1,3})\s*\)?", text.strip())
    if hit is None:
        raise BookingError("Those coords don't look right. Use the format `512|487`.")
    return f"{int(hit[1])}|{int(hit[2])}"


def _unavailable(date: str, res: SlotResult) -> str:
    return (f"{fmt_day(day_start(date))} is not available: {res.reason}. "
            f"Next free date: **{fmt_day(res.next_available)}**.")


class Bookings:
    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn
        self.on_change: Callable[[], None] | None = None  # called after every saved change
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def _write(self):
        async with self._lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise
        if self.on_change:
            self.on_change()

    async def _one(self, sql: str, args: tuple = ()) -> aiosqlite.Row | None:
        async with self.conn.execute(sql, args) as cur:
            return await cur.fetchone()

    async def _all(self, sql: str, args: tuple = ()) -> list[aiosqlite.Row]:
        async with self.conn.execute(sql, args) as cur:
            return list(await cur.fetchall())

    # --- reads ---------------------------------------------------------

    async def get(self, req_id: int) -> aiosqlite.Row | None:
        """A request plus its mint, if it has one."""
        return await self._one(
            "SELECT r.*, m.id AS mint_id, m.status AS mint_status, m.starts_at, "
            "m.mint_ends_at, m.cooldown_ends_at FROM requests r "
            "LEFT JOIN mints m ON m.request_id = r.id WHERE r.id=?", (req_id,))

    async def active_for(self, player_id: str) -> aiosqlite.Row | None:
        r = await self._one(
            "SELECT id FROM requests WHERE player_id=? AND status IN "
            "('pending','approved','scheduled','started') ORDER BY id DESC LIMIT 1",
            (player_id,))
        return await self.get(r["id"]) if r else None

    async def recent_decisions(self, player_id: str, before_id: int | None = None,
                               limit: int = 5) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT id, coords, requested_date, status, approved_at, denied_at, "
            "denied_reason FROM requests WHERE player_id=? AND id < ? "
            "AND (approved_at IS NOT NULL OR denied_at IS NOT NULL) "
            "ORDER BY id DESC LIMIT ?",
            (player_id, before_id if before_id is not None else 2**62, limit))

    async def upcoming(self) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT request_id, player_id, coords, starts_at, mint_ends_at, "
            "cooldown_ends_at, status FROM mints "
            "WHERE status IN ('started','scheduled') ORDER BY starts_at ASC")

    async def cards_to_post(self, channel_id: int) -> list[aiosqlite.Row]:
        """
        Requests that need a review card in the given channel: pending ones without
        one there, and booked or running mints without one anywhere.
        """
        return await self._all(
            "SELECT r.id, r.review_channel_id, r.review_message_id FROM requests r "
            "LEFT JOIN mints m ON m.request_id = r.id "
            "WHERE (r.status='pending' AND (r.review_message_id IS NULL "
            "OR r.review_channel_id != ?)) OR (r.review_message_id IS NULL "
            "AND m.status IN ('scheduled','started')) ORDER BY r.id", (str(channel_id),))

    async def open_cards(self) -> list[aiosqlite.Row]:
        """Requests with a review card that council can still act on."""
        return await self._all(
            "SELECT r.id FROM requests r LEFT JOIN mints m ON m.request_id = r.id "
            "WHERE r.review_message_id IS NOT NULL "
            "AND (r.status = 'pending' OR m.status IN ('scheduled','started')) ORDER BY r.id")

    # --- player actions ------------------------------------------------

    async def create(self, player_id: str, coords: str, date: str,
                     note: str | None = None) -> int:
        coords = clean_coords(coords)
        async with self._write():
            if await player_has_active(self.conn, player_id):
                raise BookingError("You already have an active or pending mint request.")
            res = await resolve_slot(self.conn, date)
            if not res.ok:
                raise BookingError(_unavailable(date, res))
            ts = now()
            async with self.conn.execute(
                "INSERT INTO requests (player_id, coords, requested_date, horizon_at, "
                "requested_at, note, status) VALUES (?,?,?,?,?,?,'pending')",
                (player_id, coords, date, ts, ts, (note or "").strip() or None),
            ) as cur:
                req_id = cur.lastrowid
            await audit.log(self.conn, actor_id=player_id, actor_type="player",
                            action="request_created", target_id=req_id,
                            details={"coords": coords, "date": date})
        return req_id

    async def cancel_own(self, player_id: str, req_id: int | None = None) -> int:
        """Cancel the player's own request; req_id=None means the active one."""
        async with self._write():
            active = await self.active_for(player_id)
            if active is None or (req_id is not None and active["id"] != req_id):
                raise BookingError("You have no request to cancel.")
            # A due mint may wait a few seconds for the scheduler to announce it.
            if active["mint_id"] is not None and (
                    active["mint_status"] != "scheduled" or active["starts_at"] <= now()):
                raise BookingError(
                    "That mint has already started. Only council can cancel it now.")
            await self._cancel(active, player_id)
            await audit.log(self.conn, actor_id=player_id, actor_type="player",
                            action="request_cancelled", target_id=active["id"])
        return active["id"]

    # --- council decisions ---------------------------------------------

    async def _pending(self, req_id: int) -> aiosqlite.Row:
        r = await self.get(req_id)
        if r is None:
            raise BookingError(f"There is no request #{req_id}.")
        if r["status"] != "pending":
            if r["denied_by"]:
                how = f"already denied by <@{r['denied_by']}>"
            elif r["status"] in ("cancelled", "expired"):
                how = f"already {r['status']}"
            else:
                how = f"already approved by <@{r['approved_by']}>"
            raise BookingError(f"Request #{req_id} was {how}.")
        return r

    async def approve(self, req_id: int, actor_id: str) -> int:
        """Book the mint and return its start time."""
        async with self._write():
            r = await self._pending(req_id)
            res = await resolve_slot(self.conn, r["requested_date"])
            if not res.ok:
                raise BookingError(
                    f"Can't approve #{req_id}. {_unavailable(r['requested_date'], res)} "
                    "It is still pending: deny it so the player can pick another date.")
            start = res.starts_at
            await self.conn.execute(
                "UPDATE requests SET status='scheduled', approved_at=?, approved_by=? "
                "WHERE id=?", (now(), actor_id, req_id))
            await self._book(req_id, r["player_id"], r["coords"], start)
            await audit.log(self.conn, actor_id=actor_id, actor_type="council",
                            action="request_approved", target_id=req_id,
                            details={"starts_at": start})
        return start

    async def deny(self, req_id: int, actor_id: str, reason: str) -> None:
        async with self._write():
            await self._pending(req_id)
            await self.conn.execute(
                "UPDATE requests SET status='denied', denied_at=?, denied_by=?, "
                "denied_reason=? WHERE id=?", (now(), actor_id, reason, req_id))
            await audit.log(self.conn, actor_id=actor_id, actor_type="council",
                            action="request_denied", target_id=req_id,
                            details={"reason": reason})

    # --- import of the hand-kept list ----------------------------------

    async def plan_import(self, rows: list[ImportRow]) -> ImportPlan:
        """
        Sort the rows into what can be booked, what is skipped and what is wrong.
        Rows that are over or already booked are skipped, so a list can be sent twice.
        """
        plan = ImportPlan()
        dates: set[int] = set()
        players: set[str] = set()
        for r in rows:
            what = f"{fmt_day(r.start)} <@{r.player_id}>"
            if r.start + MINT_SECONDS <= now():
                plan.skipped.append(f"{what}: already over")
                continue
            active = await self.active_for(r.player_id)
            other = await blocking_mint(self.conn, r.start)
            if r.start in dates:
                plan.problems.append(f"{what}: this date is in the list twice")
            elif r.player_id in players:
                plan.problems.append(f"{what}: this player is in the list twice")
            elif active and active["starts_at"] == r.start:
                plan.skipped.append(f"{what}: already booked (#{active['id']})")
            elif active:
                plan.problems.append(
                    f"{what}: already has request #{active['id']} for "
                    f"{fmt_day(active['starts_at'] or day_start(active['requested_date']))}")
            elif r.start <= now() and r.coords == NO_COORDS:
                plan.problems.append(f"{what}: this mint is running, so it needs coords")
            elif not is_start_day(r.start):
                plan.problems.append(f"{what}: mints only start every third day "
                                     "(1, 4, 7 Jan and so on)")
            elif other:
                plan.problems.append(
                    f"{what}: overlaps the mint of <@{other['player_id']}> on "
                    f"{fmt_day(other['starts_at'])} (#{other['request_id']})")
            else:
                plan.new.append(r)
            dates.add(r.start)
            players.add(r.player_id)
        return plan

    async def import_mints(self, rows: list[ImportRow], actor_id: str) -> list[int]:
        """Book all of them or, if anything is wrong, none. Returns the request ids."""
        ids = []
        async with self._write():
            plan = await self.plan_import(rows)
            if plan.problems:
                raise BookingError("Nothing was imported, the schedule has changed. "
                                   "Send the list again.\n" + "\n".join(plan.problems[:10]))
            for r in plan.new:
                ts = now()
                async with self.conn.execute(
                    "INSERT INTO requests (player_id, coords, requested_date, horizon_at, "
                    "requested_at, approved_at, approved_by, note, status) "
                    "VALUES (?,?,?,?,?,?,?,'Imported from the old list','scheduled')",
                    (r.player_id, r.coords, utc_date(r.start), ts, ts, ts, actor_id),
                ) as cur:
                    req_id = cur.lastrowid
                await self._book(req_id, r.player_id, r.coords, r.start)
                await audit.log(self.conn, actor_id=actor_id, actor_type="council",
                                action="mint_imported", target_id=req_id,
                                details={"coords": r.coords, "starts_at": r.start})
                ids.append(req_id)
        return ids

    # --- council overrides ---------------------------------------------

    async def force_start(self, req_id: int, actor_id: str, reason: str) -> None:
        """Start a mint today. Only the next one in line, so it can't jump over others."""
        async with self._write():
            m = await self._one(
                "SELECT id, request_id FROM mints "
                "WHERE status='scheduled' ORDER BY starts_at ASC LIMIT 1")
            if m is None or m["request_id"] != req_id:
                raise BookingError("Only the next mint in line can be started now.")
            ts = now()
            start = day_floor(ts)  # cycles always run from 00:00 UTC
            await self._move(m["id"], start)
            await self.conn.execute("UPDATE mints SET anchor_at=? WHERE id=?",
                                    (start - CYCLE_SECONDS, m["id"]))
            await audit.log(self.conn, actor_id=actor_id, actor_type="council",
                            action="override_force_start", target_id=m["id"],
                            details={"reason": reason, "forced_at": ts})

    async def change_date(self, req_id: int, date: str, trade_with: int | None,
                          actor_id: str, reason: str) -> list[int]:
        """
        Move a mint to another date. `trade_with` is the request council saw on
        that date (None if it was free); the two trade dates. Returns the
        requests whose date changed.
        """
        async with self._write():
            r, ts = await self.get(req_id), now()
            if r is None or r["mint_status"] != "scheduled" or r["starts_at"] <= ts:
                raise BookingError("That mint has already started or is no longer booked.")
            start = day_start(date)
            other = await self._one(
                "SELECT id, request_id FROM mints WHERE status='scheduled' "
                "AND starts_at=? AND starts_at > ? AND request_id != ?", (start, ts, req_id))
            if (other["request_id"] if other else None) != trade_with:
                raise BookingError(f"Who has {fmt_day(start)} changed while the form was open. "
                                   "Nothing was moved; please try again.")
            changed = [req_id]
            if other:
                await self._move(other["id"], r["starts_at"])
                changed.append(trade_with)
            else:
                res = await resolve_slot(self.conn, date)
                if not res.ok:
                    raise BookingError(_unavailable(date, res))
            await self._move(r["mint_id"], start)
            await audit.log(self.conn, actor_id=actor_id, actor_type="council",
                            action="override_change_date", target_id=req_id,
                            details={"reason": reason, "from": r["starts_at"], "to": start,
                                     "traded_with": trade_with})
        return changed

    async def cancel_mint(self, req_id: int, actor_id: str, reason: str) -> bool:
        """Cancel a booked or running mint. Returns whether it was running."""
        async with self._write():
            r = await self.get(req_id)
            if (r is None or r["mint_status"] not in ("scheduled", "started")
                    or r["mint_ends_at"] <= now()):
                raise BookingError("That mint is already over or no longer booked.")
            await self._cancel(r, actor_id)
            await audit.log(self.conn, actor_id=actor_id, actor_type="council",
                            action="override_cancel", target_id=req_id,
                            details={"reason": reason})
        return r["starts_at"] <= now()

    async def change_coords(self, req_id: int, coords: str, actor_id: str,
                            reason: str) -> tuple[str, str]:
        coords = clean_coords(coords)
        async with self._write():
            r = await self.get(req_id)
            if r is None or r["status"] not in ("approved", "scheduled"):
                raise BookingError("Request not approved/scheduled.")
            await self.conn.execute(
                "UPDATE requests SET coords=? WHERE id=?", (coords, req_id))
            await self.conn.execute(
                "UPDATE mints SET coords=? WHERE request_id=?", (coords, req_id))
            await audit.log(self.conn, actor_id=actor_id, actor_type="council",
                            action="override_coords", target_id=req_id,
                            details={"reason": reason, "before": r["coords"],
                                     "after": coords})
        return r["coords"], coords

    # --- review card bookkeeping ---------------------------------------

    async def set_card(self, req_id: int, channel_id: int, message_id: int) -> None:
        async with self._write():
            await self.conn.execute(
                "UPDATE requests SET review_channel_id=?, review_message_id=? WHERE id=?",
                (str(channel_id), str(message_id), req_id))

    async def set_dm_failed(self, req_id: int) -> None:
        async with self._write():
            await self.conn.execute(
                "UPDATE requests SET dm_failed=1 WHERE id=?", (req_id,))

    async def settings(self) -> dict[str, str]:
        return {r["key"]: r["value"]
                for r in await self._all("SELECT key, value FROM meta")}

    async def save_settings(self, **values: int | None) -> None:
        async with self._write():
            for key, value in values.items():
                if value is None:
                    await self.conn.execute("DELETE FROM meta WHERE key=?", (key,))
                else:
                    await self.conn.execute(
                        "INSERT INTO meta (key, value) VALUES (?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, str(value)))

    # --- helpers, only called inside _write() --------------------------

    async def _cancel(self, r: aiosqlite.Row, actor_id: str) -> None:
        if r["mint_id"] is not None:
            await self.conn.execute(
                "UPDATE mints SET status='cancelled' WHERE id=?", (r["mint_id"],))
            await self.conn.execute(
                "DELETE FROM events WHERE mint_id=?", (r["mint_id"],))
        await self.conn.execute(
            "UPDATE requests SET status='cancelled', cancelled_at=?, cancelled_by=? "
            "WHERE id=?", (now(), actor_id, r["id"]))

    async def _book(self, req_id: int, player_id: str, coords: str, start: int) -> None:
        async with self.conn.execute(
            "INSERT INTO mints (request_id, player_id, coords, anchor_at, starts_at, "
            "mint_ends_at, cooldown_ends_at, status) VALUES (?,?,?,?,?,?,?,'scheduled')",
            (req_id, player_id, coords, start - CYCLE_SECONDS, start,
             start + MINT_SECONDS, start + CYCLE_SECONDS),
        ) as cur:
            mint_id = cur.lastrowid
        await self._move(mint_id, start)

    async def _move(self, mint_id: int, start: int) -> None:
        """Set a mint's times and rebuild its notifications."""
        end, cooldown_end = start + MINT_SECONDS, start + CYCLE_SECONDS
        await self.conn.execute(
            "UPDATE mints SET starts_at=?, mint_ends_at=?, cooldown_ends_at=? WHERE id=?",
            (start, end, cooldown_end, mint_id))
        await self.conn.execute("DELETE FROM events WHERE mint_id=?", (mint_id,))
        for event, due in (("mint_start", start), ("mint_end", end),
                           ("cooldown_end", cooldown_end)):
            await self.conn.execute(
                "INSERT INTO events (mint_id, event_type, due_at) VALUES (?,?,?)",
                (mint_id, event, due))


def when(ts: int) -> str:
    """Start and end of a mint for people: 'Fri 1 Jan 00:00 UTC, ends ...'."""
    return f"starts **{fmt(ts)}**, ends {fmt_end(ts + MINT_SECONDS)}"
