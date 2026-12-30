"""Discord bot entrypoint."""
from __future__ import annotations

import asyncio
import logging

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from . import announce, db
from .board import Board
from .bookings import Bookings
from .config import Config
from .importer import mintimport
from .scheduler import Scheduler
from .views import PanelView, ReviewButton, panel_embed, review_embed, review_view, say
from .villages import Villages

log = logging.getLogger("mintbot")


class MintBot(commands.Bot):
    def __init__(self, cfg: Config):
        intents = discord.Intents.default()
        intents.guilds = True
        super().__init__(command_prefix=commands.when_mentioned_or("!"), intents=intents)
        self.cfg = cfg
        self.conn: aiosqlite.Connection | None = None
        self.bookings: Bookings | None = None
        self.scheduler: Scheduler | None = None
        self.board: Board | None = None
        self.villages = Villages(cfg.world_host)
        # Until /mint_setup has chosen one.
        self.notification_channel_id = cfg.mint_channel_id
        self._names: dict[int, str] = {}

    async def setup_hook(self) -> None:
        self.conn = await db.connect(self.cfg.db_path)
        self.bookings = Bookings(self.conn)
        await self.load_notification_channel()
        self.add_view(PanelView())
        self.add_dynamic_items(ReviewButton)
        self.add_command(mintimport)
        await self.tree.sync()
        self.loop.create_task(self._start_scheduler())
        if self.cfg.board:
            self.board = Board(self.conn, self.cfg.board, self._player_name,
                               self.cfg.poll_seconds)
            self.bookings.on_change = self.board.booking_changed
            self._board_task = self.loop.create_task(self._start_board())

    async def on_ready(self) -> None:
        log.info("logged in as %s", self.user)
        for guild in self.guilds:
            names = [r.name for r in guild.roles if self._is_council_role(r)]
            log.info("council roles in %s: %s", guild.name, names or "none yet")
        if self.get_channel(self.notification_channel_id) is None:
            log.error("I can't see the notification channel %s", self.notification_channel_id)

    async def load_notification_channel(self) -> None:
        saved = await self.bookings.settings()
        if "notification_channel_id" in saved:
            self.notification_channel_id = int(saved["notification_channel_id"])

    def _is_council_role(self, role: discord.Role) -> bool:
        """Any role containing 'council', named 'mod' or 'mods', or set as an extra approver."""
        name = role.name.lower()
        return ("council" in name or role.id in self.cfg.extra_approver_role_ids or name in (
            "mod", "mods", self.cfg.council_role_name.lower(), self.cfg.mods_role_name.lower()))

    async def _start_scheduler(self) -> None:
        await self.wait_until_ready()
        if self.villages.host:
            # First, so a mint that is due right after a restart gets its link too.
            loaded = await self.villages.refresh()
            self._villages_task = self.loop.create_task(self.villages.run(loaded))
        await self.restore_messages()
        self.scheduler = Scheduler(self.cfg.db_path, self._send_channel,
                                   self.cfg.poll_seconds,
                                   on_expired=self.refresh_review,
                                   link=self.villages.link)
        await self.scheduler.start()

    async def _start_board(self) -> None:
        await self.wait_until_ready()
        await self.board.run()

    async def player_names(self, player_ids: set[int]) -> dict[int, str]:
        """
        Names for a form. Discord wants the form within 3 seconds, so a name that
        is slow to look up is left out this time and ready the next.
        """
        missing = [i for i in player_ids if i not in self._names]
        if missing:
            lookup = asyncio.gather(*map(self._player_name, missing), return_exceptions=True)
            await asyncio.wait([lookup], timeout=1.5)
        return {i: self._names.get(i, "another player") for i in player_ids}

    async def _player_name(self, player_id: int) -> str:
        """Look up a name and remember it for player_names."""
        self._names[player_id] = name = await self._fetch_name(player_id)
        return name

    async def _fetch_name(self, player_id: int) -> str:
        """Server nickname, else Discord name."""
        for guild in self.guilds:
            try:
                return (await guild.fetch_member(player_id)).display_name
            except discord.NotFound:
                continue
        try:
            return (await self.fetch_user(player_id)).display_name
        except discord.NotFound:
            return "Unknown player"

    async def _send_channel(self, text: str) -> None:
        # If this fails, the scheduler tries again, so no notification is lost.
        await self.get_partial_messageable(self.notification_channel_id).send(text)

    async def announce_cancelled(self, r: aiosqlite.Row) -> None:
        """Tell the notification channel that a running mint was cancelled."""
        link = self.villages.link
        nxt = next((m for m in await self.bookings.upcoming() if m["status"] == "scheduled"), None)
        after = (nxt["player_id"], link(nxt["coords"]), nxt["starts_at"]) if nxt else ()
        try:
            await self._send_channel(announce.cancelled(r["player_id"], link(r["coords"]), *after))
        except discord.HTTPException as e:
            log.warning("could not announce the cancelled mint: %s", e)

    def is_council(self, user: discord.Member | discord.User) -> bool:
        # Looked up on every click, so new roles work without a restart.
        return isinstance(user, discord.Member) and any(
            self._is_council_role(r) for r in user.roles)

    # --- messages from before a restart ----------------------------------

    async def restore_messages(self) -> None:
        """Bring the panel and open review cards up to date. Never posts new ones."""
        settings = await self.bookings.settings()
        if "panel_message_id" in settings and not await self.refresh_panel(settings):
            log.warning("the request panel is gone or can't be edited: run /mint_setup")
        cards = await self.bookings.open_cards()
        for r in cards:
            await self.refresh_review(r["id"])
        log.info("checked the panel and %d open review(s)", len(cards))

    async def refresh_panel(self, settings: dict[str, str]) -> bool:
        """Redraw the saved panel. False if that message can't be used any more."""
        try:
            await self.get_partial_messageable(int(settings["panel_channel_id"])) \
                .get_partial_message(int(settings["panel_message_id"])) \
                .edit(embed=panel_embed(), view=PanelView())
        except discord.HTTPException as e:
            log.warning("could not update the request panel: %s", e)
            return False
        return True

    # --- review cards ----------------------------------------------------

    async def _player_tag(self, player_id: str) -> str | None:
        try:
            user = self.get_user(int(player_id)) or await self.fetch_user(int(player_id))
        except discord.HTTPException:
            return None
        return str(user)

    async def _card(self, r: aiosqlite.Row) -> dict:
        decisions = await self.bookings.recent_decisions(r["player_id"], before_id=r["id"])
        return {"embed": review_embed(r, await self._player_tag(r["player_id"]), decisions,
                                      self.villages.url(r["coords"])),
                "view": review_view(r)}

    async def post_review(self, req_id: int) -> bool:
        """
        Post the card council decides on, always in the review channel. False if
        /mint_setup has not chosen one yet or Discord would not take the message.
        """
        settings = await self.bookings.settings()
        if "review_channel_id" not in settings:
            log.warning("request %s is waiting: run /mint_setup to choose a review channel",
                        req_id)
            return False
        channel_id = int(settings["review_channel_id"])
        role_id = settings.get("review_ping_role_id")
        r = await self.bookings.get(req_id)
        # Imported mints are already decided, so there is nobody to ping.
        role = discord.Object(int(role_id)) if role_id and r["status"] == "pending" else None
        try:
            msg = await self.get_partial_messageable(channel_id).send(
                content=f"<@&{role_id}>" if role else None,
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, users=False, roles=[role] if role else False),
                **await self._card(r))
        except discord.HTTPException:
            log.exception("could not post review card for request %s", req_id)
            return False
        await self.bookings.set_card(req_id, channel_id, msg.id)
        return True

    async def delete_message(self, channel_id: str, message_id: str) -> None:
        """Remove one of the bot's own messages, if it is still there."""
        try:
            await self.get_partial_messageable(int(channel_id)) \
                .get_partial_message(int(message_id)).delete()
        except discord.HTTPException:
            pass

    async def refresh_review(self, req_id: int) -> None:
        """Redraw a card from the database. Never raises on Discord errors."""
        r = await self.bookings.get(req_id)
        if r is None or r["review_message_id"] is None:
            return
        try:
            await self.get_partial_messageable(int(r["review_channel_id"])) \
                .get_partial_message(int(r["review_message_id"])).edit(**await self._card(r))
        except discord.HTTPException as e:
            log.warning("could not update review card for request %s: %s", req_id, e)

    async def finish_decision(self, r: aiosqlite.Row, text: str) -> None:
        """DM the player, then close the card (noting a DM that did not arrive)."""
        try:
            user = await self.fetch_user(int(r["player_id"]))
            await user.send(text)
        except discord.HTTPException:
            await self.bookings.set_dm_failed(r["id"])
        await self.refresh_review(r["id"])


bot = MintBot(Config.load())


async def _council(inter: discord.Interaction) -> bool:
    if bot.is_council(inter.user):
        return True
    await say(inter, "Council only.")
    return False


# --- setup ---------------------------------------------------------------

@bot.tree.command(name="mint_setup",
                  description="[Council] Choose the channels for requests, reviews and notifications")
@app_commands.describe(request_channel="Where players request a mint (only the panel is posted here)",
                       review_channel="Where council approves or denies",
                       notification_channel="Where started, ended and upcoming mints are announced",
                       ping_role="Role to ping on each new request (leave empty for no ping)")
@app_commands.guild_only()
async def mint_setup(inter: discord.Interaction, request_channel: discord.TextChannel,
                     review_channel: discord.TextChannel,
                     notification_channel: discord.TextChannel,
                     ping_role: discord.Role | None = None):
    if not await _council(inter):
        return
    await inter.response.defer(ephemeral=True, thinking=True)
    channels = (request_channel, review_channel, notification_channel)
    if len({ch.id for ch in channels}) < 3:
        await say(inter, "❌ Requests, reviews and notifications need three different channels. "
                         "Nothing was changed.")
        return
    for ch in channels:
        p = ch.permissions_for(inter.guild.me)
        if not (p.view_channel and p.send_messages and p.embed_links):
            await say(inter, f"❌ I need View Channel, Send Messages and Embed Links in "
                             f"{ch.mention}. Nothing was changed.")
            return

    old = await bot.bookings.settings()
    keep = (old.get("panel_channel_id") == str(request_channel.id)
            and await bot.refresh_panel(old))
    if keep:
        panel_id = int(old["panel_message_id"])
    else:
        panel_id = (await request_channel.send(embed=panel_embed(), view=PanelView())).id
    await bot.bookings.save_settings(
        panel_channel_id=request_channel.id, panel_message_id=panel_id,
        review_channel_id=review_channel.id,
        notification_channel_id=notification_channel.id,
        review_ping_role_id=ping_role.id if ping_role else None)
    await bot.load_notification_channel()
    if "panel_message_id" in old and not keep:
        await bot.delete_message(old["panel_channel_id"], old["panel_message_id"])

    # Requests made before setup, or waiting in another channel, move to this one.
    posted = 0
    for r in await bot.bookings.cards_to_post(review_channel.id):
        if await bot.post_review(r["id"]):
            posted += 1
            if r["review_message_id"]:
                await bot.delete_message(r["review_channel_id"], r["review_message_id"])
    text = (f"✅ Request panel: {request_channel.mention}\nReviews: {review_channel.mention}\n"
            f"Notifications: {notification_channel.mention}")
    if posted:
        text += f"\nPosted {posted} request(s) in the review channel."
    await say(inter, text)


@bot.tree.command(name="mint_image",
                  description="[Council] Update the forum picture now and get its link")
async def mint_image(inter: discord.Interaction):
    if not await _council(inter):
        return
    if bot.board is None:
        await say(inter, "The forum picture is off. Set the FTP settings in `.env` first "
                         "(see the README).")
        return
    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        await bot.board.update(force=True)
    except Exception as e:
        log.exception("forum picture upload failed")
        await say(inter, f"❌ Upload failed: `{type(e).__name__}: {str(e)[:300]}`")
        return
    url = bot.cfg.board.url
    await say(inter, f"✅ Picture updated: {url}\nPaste this in the forum post:\n"
                     f"```[img]{url}[/img]```")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    bot.run(bot.cfg.discord_token)
