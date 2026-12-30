"""Discord bot entrypoint."""
from __future__ import annotations

import logging

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from . import announce, audit, db
from .clock import day_floor, fmt, fmt_date, now, parse_date
from .config import Config
from .scheduler import Scheduler
from .slots import (
    CYCLE_SECONDS, MINT_SECONDS,
    resolve_slot, validate_request,
)

log = logging.getLogger("mintbot")


class MintBot(commands.Bot):
    def __init__(self, cfg: Config):
        intents = discord.Intents.default()
        intents.guilds = True
        super().__init__(command_prefix="!", intents=intents)
        self.cfg = cfg
        self.conn: aiosqlite.Connection | None = None
        self.scheduler: Scheduler | None = None
        self.council_role_id: int | None = None
        self.mods_role_id: int | None = None
        self.channel: discord.TextChannel | None = None

    async def setup_hook(self) -> None:
        self.conn = await db.connect(self.cfg.db_path)
        await self.tree.sync()
        self.loop.create_task(self._start_scheduler())

    async def on_ready(self) -> None:
        log.info("logged in as %s", self.user)
        await self._resolve_roles()
        ch = self.get_channel(self.cfg.mint_channel_id)
        if isinstance(ch, discord.TextChannel):
            self.channel = ch
        else:
            log.error("MINT_CHANNEL_ID %s is not a text channel", self.cfg.mint_channel_id)
    async def _resolve_roles(self) -> None:
        guild = next(iter(self.guilds), None)
        if guild is None:
            raise RuntimeError("Bot is not in any guild")

        # Match role names case-insensitively, and treat any role containing
        # "council" or named "mods"/"mod" as council-capable.
        want_council = self.cfg.council_role_name.lower()
        want_mods = self.cfg.mods_role_name.lower()

        found_council: list[discord.Role] = []
        found_mods: list[discord.Role] = []

        for r in guild.roles:
            name = r.name.lower()
            if name == want_council or "council" in name:
                found_council.append(r)
            if name == want_mods or name in ("mod", "mods"):
                found_mods.append(r)

        if not found_council or not found_mods:
            raise RuntimeError(
                f"Required roles missing: '{self.cfg.council_role_name}' "
                f"(any role containing 'council') and '{self.cfg.mods_role_name}' "
                f"(or 'Mods'). Found: {sorted(r.name for r in guild.roles)}"
            )

        # Save all matching IDs so any of them grants council powers.
        self.council_role_ids = {r.id for r in found_council}
        self.mods_role_ids = {r.id for r in found_mods}
        # Backwards-compatible single IDs (first match)
        self.council_role_id = found_council[0].id
        self.mods_role_id = found_mods[0].id

        log.info(
            "council roles=%s mods roles=%s",
            [(r.id, r.name) for r in found_council],
            [(r.id, r.name) for r in found_mods],
        )
    async def _start_scheduler(self) -> None:
        await self.wait_until_ready()
        self.scheduler = Scheduler(self.cfg.db_path, self._send_channel,
                                   self.cfg.poll_seconds)
        await self.scheduler.start()

    async def _send_channel(self, text: str) -> None:
        if self.channel is None:
            log.warning("no mint channel; dropping: %s", text)
            return
        await self.channel.send(text)

    def is_council(self, member: discord.Member) -> bool:
        return any(r.id in {self.council_role_id, self.mods_role_id}
                   for r in member.roles)

    async def schedule_mint(self, req_id: int, player_id: str,
                            coords: str, starts_at: int) -> int:
        anchor = starts_at - CYCLE_SECONDS
        async with self.conn.execute(
            "INSERT INTO mints (request_id, player_id, coords, anchor_at, "
            "starts_at, mint_ends_at, cooldown_ends_at, status) "
            "VALUES (?,?,?,?,?,?,?, 'scheduled')",
            (req_id, player_id, coords, anchor, starts_at,
             starts_at + MINT_SECONDS, starts_at + CYCLE_SECONDS),
        ) as cur:
            mint_id = cur.lastrowid
        await self.conn.execute(
            "UPDATE requests SET status='scheduled' WHERE id=?", (req_id,))
        for et, due in (("mint_start", starts_at),
                        ("mint_end", starts_at + MINT_SECONDS),
                        ("cooldown_end", starts_at + CYCLE_SECONDS)):
            await self.conn.execute(
                "INSERT OR IGNORE INTO events (mint_id, event_type, due_at) "
                "VALUES (?,?,?)", (mint_id, et, due))
        await self.conn.commit()
        return mint_id


bot = MintBot(Config.load())


def _council(inter: discord.Interaction) -> bool:
    return isinstance(inter.user, discord.Member) and bot.is_council(inter.user)


@bot.tree.command(name="mint_request", description="Request a mint slot (UTC date)")
@app_commands.describe(coords="Village coords, e.g. 512|487",
                       date="Day and month, e.g. 1 Jan or 1/1 (day/month)")
async def mint_request(inter: discord.Interaction, coords: str, date: str):
    parsed = parse_date(date)
    if parsed is None:
        await inter.response.send_message(
            "Invalid date. Use day and month, e.g. 1 Jan or 1/1.", ephemeral=True)
        return
    date = parsed
    res = await validate_request(bot.conn, str(inter.user.id), date)
    if not res.ok:
        msg = f"Request rejected: {res.reason}."
        if res.next_available:
            msg += f" Next available: {fmt(res.next_available)}."
        await inter.response.send_message(msg, ephemeral=True)
        return
    ts = now()
    async with bot.conn.execute(
        "INSERT INTO requests (player_id, coords, requested_date, horizon_at, "
        "requested_at, status) VALUES (?,?,?,?,?,'pending')",
        (str(inter.user.id), coords, date, ts, ts),
    ) as cur:
        req_id = cur.lastrowid
    await bot.conn.commit()
    await audit.log(bot.conn, actor_id=str(inter.user.id), actor_type="player",
                    action="request_created", target_id=req_id,
                    details={"coords": coords, "date": date,
                             "assigned_starts_at": res.starts_at})
    await inter.response.send_message(
        f"Request #{req_id} for {fmt_date(date)} at {coords}. "
        f"Assigned slot: {fmt(res.starts_at)}. Awaiting council approval.",
        ephemeral=True)


@bot.tree.command(name="mint_cancel", description="Cancel your unstarted request/mint")
async def mint_cancel(inter: discord.Interaction):
    async with bot.conn.execute(
        "SELECT id FROM requests WHERE player_id=? AND "
        "status IN ('pending','approved','scheduled') ORDER BY id DESC LIMIT 1",
        (str(inter.user.id),),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        await inter.response.send_message("No cancellable request.", ephemeral=True)
        return
    req_id = row["id"]
    async with bot.conn.execute(
        "SELECT id, status FROM mints WHERE request_id=?", (req_id,)
    ) as cur:
        m = await cur.fetchone()
    if m is not None and m["status"] in ("started", "completed"):
        await inter.response.send_message(
            "That mint has already started; it cannot be cancelled.", ephemeral=True)
        return
    ts = now()
    await bot.conn.execute(
        "UPDATE requests SET status='cancelled', cancelled_at=?, cancelled_by=? WHERE id=?",
        (ts, str(inter.user.id), req_id))
    if m is not None:
        await bot.conn.execute(
            "UPDATE mints SET status='cancelled' WHERE id=?", (m["id"],))
        await bot.conn.execute("DELETE FROM events WHERE mint_id=?", (m["id"],))
    await bot.conn.commit()
    await audit.log(bot.conn, actor_id=str(inter.user.id), actor_type="player",
                    action="request_cancelled", target_id=req_id)
    await inter.response.send_message(
        f"Request #{req_id} cancelled. Slot freed.",
        ephemeral=True)


@bot.tree.command(name="mint_status", description="Show current mint and scheduled queue")
async def mint_status(inter: discord.Interaction):
    async with bot.conn.execute(
        "SELECT player_id, coords, starts_at, mint_ends_at, cooldown_ends_at, status "
        "FROM mints WHERE status IN ('started','scheduled') ORDER BY starts_at ASC"
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        await inter.response.send_message("No mint scheduled or active.")
        return
    await inter.response.send_message("\n".join(
        f"[{r['status']}] <@{r['player_id']}> {r['coords']} — "
        f"starts {fmt(r['starts_at'])}, ends {fmt(r['mint_ends_at'])}, "
        f"cooldown ends {fmt(r['cooldown_ends_at'])}" for r in rows))


@bot.tree.command(name="mint_queue", description="FIFO queue of approved/scheduled requests")
async def mint_queue(inter: discord.Interaction):
    async with bot.conn.execute(
        "SELECT id, player_id, coords, requested_date, approved_at "
        "FROM requests WHERE status IN ('approved','scheduled') "
        "ORDER BY approved_at ASC, id ASC"
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        await inter.response.send_message("Queue is empty.")
        return
    await inter.response.send_message("\n".join(
        f"#{r['id']} <@{r['player_id']}> {r['coords']} ({fmt_date(r['requested_date'])}) "
        f"approved {fmt(r['approved_at'])}" for r in rows))


@bot.tree.command(name="mint_history", description="Last N completed mints")
@app_commands.describe(n="How many (default 10)")
async def mint_history(inter: discord.Interaction, n: int = 10):
    n = max(1, min(n, 50))
    async with bot.conn.execute(
        "SELECT player_id, coords, starts_at, completed_at FROM mints "
        "WHERE status='completed' ORDER BY completed_at DESC LIMIT ?", (n,)
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        await inter.response.send_message("No history yet.")
        return
    await inter.response.send_message("\n".join(
        f"<@{r['player_id']}> {r['coords']} — {fmt(r['starts_at'])} → {fmt(r['completed_at'])}"
        for r in rows))


@bot.tree.command(name="mint_approve", description="[Council] Approve a pending request")
@app_commands.describe(req_id="Request id")
async def mint_approve(inter: discord.Interaction, req_id: int):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    async with bot.conn.execute(
        "SELECT * FROM requests WHERE id=? AND status='pending'", (req_id,)
    ) as cur:
        r = await cur.fetchone()
    if r is None:
        await inter.response.send_message("No such pending request.", ephemeral=True); return
    res = await resolve_slot(bot.conn, r["requested_date"])
    if not res.ok:
        ts = now()
        await bot.conn.execute(
            "UPDATE requests SET status='expired', expired_at=? WHERE id=?", (ts, req_id))
        await bot.conn.commit()
        await inter.response.send_message(
            f"No slot now lands on {fmt_date(r['requested_date'])}; request #{req_id} expired. "
            f"Next available: {fmt(res.next_available)}.", ephemeral=True)
        return
    ts = now()
    await bot.conn.execute(
        "UPDATE requests SET status='approved', approved_at=?, approved_by=? WHERE id=?",
        (ts, str(inter.user.id), req_id))
    await bot.conn.commit()
    await bot.schedule_mint(req_id, r["player_id"], r["coords"], res.starts_at)
    await audit.log(bot.conn, actor_id=str(inter.user.id), actor_type="council",
                    action="request_approved", target_id=req_id,
                    details={"starts_at": res.starts_at})
    await inter.response.send_message(
        f"Approved #{req_id}: <@{r['player_id']}> {r['coords']} at {fmt(res.starts_at)}.",
        ephemeral=True)


@bot.tree.command(name="mint_deny", description="[Council] Deny a pending request")
@app_commands.describe(req_id="Request id", reason="Reason (required)")
async def mint_deny(inter: discord.Interaction, req_id: int, reason: str):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    async with bot.conn.execute(
        "SELECT player_id FROM requests WHERE id=? AND status='pending'", (req_id,)
    ) as cur:
        r = await cur.fetchone()
    if r is None:
        await inter.response.send_message("No such pending request.", ephemeral=True); return
    ts = now()
    await bot.conn.execute(
        "UPDATE requests SET status='denied', denied_at=?, denied_by=?, denied_reason=? "
        "WHERE id=?", (ts, str(inter.user.id), reason, req_id))
    await bot.conn.commit()
    await audit.log(bot.conn, actor_id=str(inter.user.id), actor_type="council",
                    action="request_denied", target_id=req_id, details={"reason": reason})
    await inter.response.send_message(
        announce.denied(req_id, r["player_id"], reason))


@bot.tree.command(name="mint_override_force_start",
                  description="[Council] Force-start the next scheduled mint now")
@app_commands.describe(reason="Reason (required)")
async def mint_override_force_start(inter: discord.Interaction, reason: str):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    async with bot.conn.execute(
        "SELECT id, request_id, player_id, coords FROM mints "
        "WHERE status='scheduled' ORDER BY starts_at ASC LIMIT 1"
    ) as cur:
        m = await cur.fetchone()
    if m is None:
        await inter.response.send_message("No scheduled mint to force-start.", ephemeral=True); return
    ts = now()
    start = day_floor(ts)  # cycles always run from 00:00 UTC
    new_end = start + MINT_SECONDS
    new_cd = start + CYCLE_SECONDS
    await bot.conn.execute(
        "UPDATE mints SET starts_at=?, mint_ends_at=?, cooldown_ends_at=?, "
        "anchor_at=? WHERE id=?", (start, new_end, new_cd, start - CYCLE_SECONDS, m["id"]))
    await bot.conn.execute("DELETE FROM events WHERE mint_id=?", (m["id"],))
    for et, due in (("mint_start", start),
                    ("mint_end", new_end),
                    ("cooldown_end", new_cd)):
        await bot.conn.execute(
            "INSERT INTO events (mint_id, event_type, due_at) VALUES (?,?,?)",
            (m["id"], et, due))
    await bot.conn.commit()
    await audit.log(bot.conn, actor_id=str(inter.user.id), actor_type="council",
                    action="override_force_start", target_id=m["id"],
                    details={"reason": reason, "forced_at": ts})
    await inter.response.send_message(
        f"Force-started #{m['request_id']} (<@{m['player_id']}> {m['coords']}) now.",
        ephemeral=True)


@bot.tree.command(name="mint_override_reorder",
                  description="[Council] Move a scheduled mint to a new FIFO position")
@app_commands.describe(req_id="Request id", position="1-based target position",
                       reason="Reason (required)")
async def mint_override_reorder(inter: discord.Interaction, req_id: int,
                                position: int, reason: str):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    async with bot.conn.execute(
        "SELECT id FROM requests WHERE id=? AND status='scheduled'", (req_id,)
    ) as cur:
        r = await cur.fetchone()
    if r is None:
        await inter.response.send_message("Request is not scheduled.", ephemeral=True); return
    async with bot.conn.execute(
        "SELECT m.id, m.request_id, m.player_id, m.coords, m.starts_at "
        "FROM mints m WHERE m.status='scheduled' ORDER BY m.starts_at ASC"
    ) as cur:
        sched = list(await cur.fetchall())
    pos = max(1, min(position, len(sched))) - 1
    moved = [m for m in sched if m["request_id"] == req_id][0]
    rest = [m for m in sched if m["request_id"] != req_id]
    rest.insert(pos, moved)
    # Players trade places; the booked dates themselves stay put.
    starts = [m["starts_at"] for m in sched]
    for m, new_start in zip(rest, starts):
        await bot.conn.execute(
            "UPDATE mints SET starts_at=?, mint_ends_at=?, cooldown_ends_at=? WHERE id=?",
            (new_start, new_start + MINT_SECONDS, new_start + CYCLE_SECONDS, m["id"]))
        await bot.conn.execute("DELETE FROM events WHERE mint_id=?", (m["id"],))
        for et, due in (("mint_start", new_start),
                        ("mint_end", new_start + MINT_SECONDS),
                        ("cooldown_end", new_start + CYCLE_SECONDS)):
            await bot.conn.execute(
                "INSERT OR IGNORE INTO events (mint_id, event_type, due_at) VALUES (?,?,?)",
                (m["id"], et, due))
    await bot.conn.commit()
    await audit.log(bot.conn, actor_id=str(inter.user.id), actor_type="council",
                    action="override_reorder", target_id=req_id,
                    details={"reason": reason, "position": pos + 1})
    await inter.response.send_message(
        f"Reordered request #{req_id} to position {pos + 1}.", ephemeral=True)


@bot.tree.command(name="mint_override_cancel",
                  description="[Council] Cancel a scheduled (unstarted) mint")
@app_commands.describe(req_id="Request id", reason="Reason (required)")
async def mint_override_cancel(inter: discord.Interaction, req_id: int, reason: str):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    async with bot.conn.execute(
        "SELECT m.id, m.status FROM mints m WHERE m.request_id=?", (req_id,)
    ) as cur:
        m = await cur.fetchone()
    if m is None or m["status"] in ("started", "completed"):
        await inter.response.send_message(
            "No unstarted scheduled mint for that request.", ephemeral=True); return
    ts = now()
    await bot.conn.execute(
        "UPDATE mints SET status='cancelled' WHERE id=?", (m["id"],))
    await bot.conn.execute(
        "UPDATE requests SET status='cancelled', cancelled_at=?, cancelled_by=? WHERE id=?",
        (ts, str(inter.user.id), req_id))
    await bot.conn.execute("DELETE FROM events WHERE mint_id=?", (m["id"],))
    await bot.conn.commit()
    await audit.log(bot.conn, actor_id=str(inter.user.id), actor_type="council",
                    action="override_cancel", target_id=req_id,
                    details={"reason": reason})
    await inter.response.send_message(
        f"Cancelled scheduled request #{req_id}. Slot freed.", ephemeral=True)


@bot.tree.command(name="mint_override_coords",
                  description="[Council] Edit coords on an approved/scheduled request")
@app_commands.describe(req_id="Request id", coords="New coords", reason="Reason (required)")
async def mint_override_coords(inter: discord.Interaction, req_id: int,
                               coords: str, reason: str):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    async with bot.conn.execute(
        "SELECT coords, status FROM requests WHERE id=? AND status IN ('approved','scheduled')",
        (req_id,),
    ) as cur:
        r = await cur.fetchone()
    if r is None:
        await inter.response.send_message("Request not approved/scheduled.", ephemeral=True); return
    old = r["coords"]
    await bot.conn.execute("UPDATE requests SET coords=? WHERE id=?", (coords, req_id))
    await bot.conn.execute("UPDATE mints SET coords=? WHERE request_id=?", (coords, req_id))
    await bot.conn.commit()
    await audit.log(bot.conn, actor_id=str(inter.user.id), actor_type="council",
                    action="override_coords", target_id=req_id,
                    details={"reason": reason, "before": old, "after": coords})
    await inter.response.send_message(
        f"Coords for #{req_id}: {old} → {coords}.", ephemeral=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    bot.run(bot.cfg.discord_token)