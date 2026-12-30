"""Discord bot entrypoint."""
from __future__ import annotations

import logging
import os

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from . import board, db, views
from .bookings import Bookings, BookingError
from .clock import parse_date
from .config import Config
from .scheduler import Scheduler
from .villages import Villages, check_world_host

log = logging.getLogger("mintbot")


class MintBot(commands.Bot):
    def __init__(self, cfg: Config):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)
        self.cfg = cfg
        self.conn: aiosqlite.Connection | None = None
        self.bookings: Bookings | None = None
        self.scheduler: Scheduler | None = None
        self.board: board.Board | None = None
        self.villages = Villages(
            check_world_host(cfg.world_host) if getattr(cfg, "world_host", None) else None
        )
        self.council_role_ids: set[int] = set()
        self.mods_role_ids: set[int] = set()
        self.extra_role_ids: set[int] = set()
        self.channel: discord.TextChannel | None = None
        self._setup_channel_id: int | None = None

    # ---------------- lifecycle ----------------

    async def setup_hook(self) -> None:
        self.conn = await db.connect(self.cfg.db_path)
        self.bookings = Bookings(self.conn)
        await self.tree.sync()
        self.loop.create_task(self._start_background())

    async def on_ready(self) -> None:
        log.info("logged in as %s", self.user)
        await self._resolve_roles()
        await self._resolve_channel()
        await self._backfill_review_cards()

    async def _resolve_roles(self) -> None:
        guild = next(iter(self.guilds), None)
        if guild is None:
            raise RuntimeError("Bot is not in any guild")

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

        self.council_role_ids = {r.id for r in found_council}
        self.mods_role_ids = {r.id for r in found_mods}
        self.extra_role_ids = set(getattr(self.cfg, "extra_approver_role_ids", set()) or set())

        known_ids = {r.id for r in guild.roles}
        for rid in self.extra_role_ids:
            if rid not in known_ids:
                log.warning("Configured extra approver role id %s not found in guild", rid)

        log.info(
            "council roles=%s mods roles=%s extra=%s",
            [(r.id, r.name) for r in found_council],
            [(r.id, r.name) for r in found_mods],
            sorted(self.extra_role_ids),
        )

    async def _resolve_channel(self) -> None:
        """MINT_CHANNEL_ID wins; otherwise fall back to the channel saved by /mint_setup."""
        if self.cfg.mint_channel_id:
            ch = self.get_channel(self.cfg.mint_channel_id)
            if isinstance(ch, discord.TextChannel):
                self.channel = ch
                return
            log.error("MINT_CHANNEL_ID %s is not a text channel", self.cfg.mint_channel_id)

        if self._setup_channel_id is None and self.bookings is not None:
            settings = await self.bookings.settings()
            raw = settings.get("channel_id")
            if raw and raw.isdigit():
                self._setup_channel_id = int(raw)

        if self._setup_channel_id:
            ch = self.get_channel(self._setup_channel_id)
            if isinstance(ch, discord.TextChannel):
                self.channel = ch
                return
            log.error("Saved setup channel %s is not a text channel", self._setup_channel_id)

        log.warning("No mint channel resolved; announcements will be dropped until set")

    def is_council(self, member: discord.Member) -> bool:
        allowed = self.council_role_ids | self.mods_role_ids | self.extra_role_ids
        return any(r.id in allowed for r in member.roles)

    # ---------------- background tasks ----------------

    async def _start_background(self) -> None:
        await self.wait_until_ready()

        # 1) Village map (optional)
        if self.villages.host:
            loaded = await self.villages.refresh()
            self.loop.create_task(self.villages.run(loaded))

        # 2) Scheduler
        self.scheduler = Scheduler(
            self.cfg.db_path,
            self._send_channel,
            self.cfg.poll_seconds,
            on_expired=self.refresh_review,
            link=self.villages.link,
        )
        self.loop.create_task(self.scheduler.start())

        # 3) Schedule picture over FTP (optional)
        ftp_host = getattr(self.cfg, "ftp_host", None) or os.getenv("FTP_HOST", "").strip() or None
        ftp_user = getattr(self.cfg, "ftp_user", None) or os.getenv("FTP_USER", "").strip() or None
        ftp_pass = getattr(self.cfg, "ftp_password", None) or os.getenv("FTP_PASSWORD") or None
        ftp_path = getattr(self.cfg, "ftp_path", None) or os.getenv("FTP_PATH", "").strip() or None
        ftp_port = int(getattr(self.cfg, "ftp_port", None) or os.getenv("FTP_PORT", "21") or 21)
        ftp_tls_raw = os.getenv("FTP_TLS", "true").strip().lower()
        ftp_tls = getattr(self.cfg, "ftp_tls", ftp_tls_raw in ("1", "true", "yes"))
        image_url = getattr(self.cfg, "image_url", None) or os.getenv("IMAGE_URL", "").strip() or ""

        if ftp_host and ftp_user and ftp_pass and ftp_path:
            bcfg = board.BoardConfig(
                host=ftp_host,
                port=ftp_port,
                user=ftp_user,
                password=ftp_pass,
                path=ftp_path,
                tls=ftp_tls,
                url=image_url,
            )
            self.board = board.Board(self.conn, bcfg, self._member_name, self.cfg.poll_seconds)
            self.loop.create_task(self.board.run())
            log.info("schedule picture board enabled -> %s", image_url or "(no URL)")
        else:
            log.info("schedule picture board disabled (FTP not configured)")

    async def _send_channel(self, text: str) -> None:
        if self.channel is None:
            log.warning("no mint channel; dropping: %s", text)
            return
        await self.channel.send(text)

    # ---------------- review cards / DMs ----------------

    async def _backfill_review_cards(self) -> None:
        if self.channel is None or self.bookings is None:
            return
        for req_id in await self.bookings.pending_without_card():
            await self.post_review(req_id)

    async def _member_name(self, player_id: int) -> str:
        if self.channel and self.channel.guild:
            m = self.channel.guild.get_member(player_id)
            if m:
                return m.display_name
        try:
            u = await self.fetch_user(player_id)
            return u.display_name
        except Exception:
            return str(player_id)

    async def post_review(self, req_id: int) -> bool:
        """Post or refresh the council review card in the mint channel."""
        if self.channel is None or self.bookings is None:
            return False
        r = await self.bookings.get(req_id)
        if r is None:
            return False

        tag = None
        if self.channel.guild:
            m = self.channel.guild.get_member(int(r["player_id"]))
            if m:
                tag = m.name

        decisions = await self.bookings.recent_decisions(r["player_id"])
        url = self.villages.url(r["coords"])
        embed = views.review_embed(r, tag, decisions, url)
        view = views.review_view(r)

        msg_id = int(r["review_message_id"]) if r["review_message_id"] else None
        chan_id = int(r["review_channel_id"]) if r["review_channel_id"] else self.channel.id
        msg = None
        if msg_id:
            ch = self.get_channel(chan_id)
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(msg_id)
                except discord.NotFound:
                    msg = None

        if msg is None:
            msg = await self.channel.send(embed=embed, view=view)
            await self.bookings.set_card(req_id, msg.channel.id, msg.id)
        else:
            await msg.edit(embed=embed, view=view)
        return True

    async def refresh_review(self, req_id: int) -> None:
        await self.post_review(req_id)
        if self.board is not None:
            try:
                await self.board.update(force=True)
            except Exception as e:
                log.warning("board update after review refresh failed: %s", e)

    async def finish_decision(self, r: aiosqlite.Row, dm_text: str) -> None:
        """DM the player the decision, and refresh the review card."""
        try:
            user = self.get_user(int(r["player_id"])) or await self.fetch_user(int(r["player_id"]))
            await user.send(dm_text)
        except Exception:
            if self.bookings is not None:
                await self.bookings.set_dm_failed(r["id"])
        await self.refresh_review(r["id"])


bot = MintBot(Config.load())


def _council(inter: discord.Interaction) -> bool:
    return isinstance(inter.user, discord.Member) and bot.is_council(inter.user)


# =====================================================================
# Commands
# =====================================================================

@bot.tree.command(name="mint", description="Open the mint request panel")
async def mint_panel(inter: discord.Interaction):
    await inter.response.send_message(
        embed=views.panel_embed(), view=views.PanelView(), ephemeral=True)


@bot.tree.command(name="mint_request", description="Request a mint slot (UTC date)")
@app_commands.describe(coords="Village coords, e.g. 512|487",
                       date="Day and month, e.g. 1 Jan or 1/1")
async def mint_request(inter: discord.Interaction, coords: str, date: str):
    parsed = parse_date(date)
    if parsed is None:
        await inter.response.send_message(
            "Invalid date. Use day and month, e.g. 1 Jan or 1/1.", ephemeral=True)
        return
    await views.submit_request(inter, coords, parsed)


@bot.tree.command(name="mint_status", description="Show current mint and schedule")
async def mint_status(inter: discord.Interaction):
    await inter.response.send_message(embed=await views.schedule_embed(bot))


@bot.tree.command(name="mint_approve", description="[Council] Approve a pending request")
@app_commands.describe(req_id="Request id")
async def mint_approve(inter: discord.Interaction, req_id: int):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    await views.approve_request(inter, req_id)


@bot.tree.command(name="mint_deny", description="[Council] Deny a pending request")
@app_commands.describe(req_id="Request id", reason="Reason (required)")
async def mint_deny(inter: discord.Interaction, req_id: int, reason: str):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    await views.deny_request(inter, req_id, reason)


@bot.tree.command(name="mint_override_force_start",
                  description="[Council] Force-start the next scheduled mint")
@app_commands.describe(reason="Reason (required)")
async def mint_override_force_start(inter: discord.Interaction, reason: str):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    try:
        m = await bot.bookings.force_start(str(inter.user.id), reason)
    except BookingError as e:
        await inter.response.send_message(f"❌ {e}", ephemeral=True); return
    await inter.response.send_message(
        f"Force-started #{m['request_id']} (<@{m['player_id']}> {m['coords']}) by "
        f"<@{inter.user.id}>. Reason: {reason}")
    await bot.refresh_review(m["request_id"])


@bot.tree.command(name="mint_override_reorder",
                  description="[Council] Reorder a scheduled mint")
@app_commands.describe(req_id="Request id", position="1-based target position",
                       reason="Reason (required)")
async def mint_override_reorder(inter: discord.Interaction, req_id: int,
                                position: int, reason: str):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    try:
        pos, changed = await bot.bookings.reorder(req_id, position,
                                                  str(inter.user.id), reason)
    except BookingError as e:
        await inter.response.send_message(f"❌ {e}", ephemeral=True); return
    await inter.response.send_message(
        f"Reordered request #{req_id} to position {pos} by <@{inter.user.id}>. "
        f"Reason: {reason}")
    await bot.refresh_review(req_id)
    for cid in changed:
        await bot.refresh_review(cid)


@bot.tree.command(name="mint_override_cancel",
                  description="[Council] Cancel a scheduled (unstarted) mint")
@app_commands.describe(req_id="Request id", reason="Reason (required)")
async def mint_override_cancel(inter: discord.Interaction, req_id: int, reason: str):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    try:
        await bot.bookings.cancel_scheduled(req_id, str(inter.user.id), reason)
    except BookingError as e:
        await inter.response.send_message(f"❌ {e}", ephemeral=True); return
    await inter.response.send_message(
        f"Cancelled scheduled request #{req_id} by <@{inter.user.id}>. "
        f"Slot freed. Reason: {reason}")
    await bot.refresh_review(req_id)


@bot.tree.command(name="mint_override_coords",
                  description="[Council] Edit coords on an approved/scheduled request")
@app_commands.describe(req_id="Request id", coords="New coords", reason="Reason (required)")
async def mint_override_coords(inter: discord.Interaction, req_id: int,
                               coords: str, reason: str):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    try:
        old, new = await bot.bookings.change_coords(req_id, coords,
                                                    str(inter.user.id), reason)
    except BookingError as e:
        await inter.response.send_message(f"❌ {e}", ephemeral=True); return
    await inter.response.send_message(
        f"Coords for #{req_id}: {old} → {new} by <@{inter.user.id}>. Reason: {reason}")
    await bot.refresh_review(req_id)


@bot.tree.command(name="mint_setup",
                  description="[Council] Set this channel as the mint channel and post the panel")
async def mint_setup(inter: discord.Interaction):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    if not isinstance(inter.channel, discord.TextChannel):
        await inter.response.send_message("Use this in a text channel.", ephemeral=True); return
    bot.channel = inter.channel
    bot._setup_channel_id = inter.channel.id
    if bot.bookings is not None:
        await bot.bookings.save_settings(channel_id=inter.channel.id)
    await inter.response.send_message(
        embed=views.panel_embed(), view=views.PanelView())


@bot.tree.command(name="mint_image",
                  description="[Council] Force-update the forum schedule picture now")
async def mint_image(inter: discord.Interaction):
    if not _council(inter):
        await inter.response.send_message("Council only.", ephemeral=True); return
    if bot.board is None:
        await inter.response.send_message(
            "Schedule picture is disabled (FTP not configured).", ephemeral=True)
        return
    try:
        changed = await bot.board.update(force=True)
    except Exception as e:
        await inter.response.send_message(
            f"❌ Upload failed: {type(e).__name__}: {e}", ephemeral=True)
        return
    await inter.response.send_message(
        "Schedule picture updated." if changed else "Schedule picture already up to date.",
        ephemeral=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    bot.run(bot.cfg.discord_token)