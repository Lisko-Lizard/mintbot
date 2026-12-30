"""Discord UI: the request panel, the request form and the review cards."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import aiosqlite
import discord

from .bookings import BookingError, when
from .clock import day_floor, day_start, fmt, fmt_day, fmt_end, now, utc_date
from .slots import CYCLE_SECONDS, MINT_SECONDS, contested, free_starts

if TYPE_CHECKING:
    from .bot import MintBot

INDIGO = discord.Colour(0x6366F1)
YELLOW = discord.Colour(0xFACC15)
GREEN = discord.Colour(0x22C55E)
RED = discord.Colour(0xEF4444)
GREY = discord.Colour(0x6B7280)

MAX_OPTIONS = 25  # Discord's limit for one dropdown
MAX_ROWS = 15  # keeps the schedule under Discord's text limit


def is_private(inter: discord.Interaction) -> bool:
    """Everyone sees replies to slash commands; replies to buttons and forms are private."""
    return inter.type is not discord.InteractionType.application_command


async def say(inter: discord.Interaction, text: str = "", private: bool | None = None,
              **kwargs) -> None:
    """Reply, whether or not the interaction was already answered."""
    if private is None:
        private = is_private(inter)
    if inter.response.is_done():
        await inter.followup.send(text, ephemeral=private, **kwargs)
    else:
        await inter.response.send_message(text, ephemeral=private, **kwargs)


# --- embeds ------------------------------------------------------------

def panel_embed() -> discord.Embed:
    return discord.Embed(
        title="Mint Requests", colour=INDIGO,
        description="Click the button below to request a mint. Pick a free date, enter "
                    "your village coords, and council will review it.\n\n"
                    "Mints start at **00:00 UTC** on the date you pick and end at "
                    "**23:59 UTC** the next day. The third day is a day off.")


def _status_line(r: aiosqlite.Row) -> tuple[str, discord.Colour]:
    status = r["status"]
    if status == "pending":
        return "⏳ Pending review", YELLOW
    if status == "denied":
        reason = discord.utils.escape_markdown(r["denied_reason"] or "—")[:900]
        return f"❌ Denied by <@{r['denied_by']}>\nReason: {reason}", RED
    if status == "cancelled":
        who = ("the player" if r["cancelled_by"] == r["player_id"]
               else f"<@{r['cancelled_by']}>")
        return f"🚫 Cancelled by {who}", GREY
    if status == "expired":
        return "⌛ Expired: not approved before its start date", GREY
    return f"✅ Approved by <@{r['approved_by']}>", GREEN


def review_embed(r: aiosqlite.Row, tag: str | None,
                 decisions: list[aiosqlite.Row], village_url: str | None) -> discord.Embed:
    status, colour = _status_line(r)
    start = r["starts_at"] if r["starts_at"] is not None else day_start(r["requested_date"])
    e = discord.Embed(title="⛏️ Mint Request", colour=colour,
                      timestamp=datetime.fromtimestamp(r["requested_at"], tz=timezone.utc))
    player = f"<@{r['player_id']}>"
    if tag:
        player += f" ({discord.utils.escape_markdown(tag)})"
    e.add_field(name="Player", value=player, inline=False)
    coords = r["coords"].replace("`", "")
    e.add_field(name="Coords",
                value=f"[{coords}]({village_url})" if village_url else f"```{coords}```")
    e.add_field(name="Mint", value=f"Starts **{fmt(start)}**\nEnds {fmt_end(start + MINT_SECONDS)}\n"
                                   f"Day off until {fmt_end(start + CYCLE_SECONDS)}")
    e.add_field(name="Note", inline=False,
                value=discord.utils.escape_markdown(r["note"]) if r["note"] else "none provided")
    e.add_field(name="Recent decisions (this player)", value=decision_lines(decisions),
                inline=False)
    if r["dm_failed"]:
        status += "\n⚠️ Player DM failed"
    e.add_field(name="Status", value=status, inline=False)
    e.set_footer(text=f"Request #{r['id']}")
    return e


def decision_lines(rows: list[aiosqlite.Row]) -> str:
    if not rows:
        return "none"
    out = []
    for r in rows:
        day = fmt_day(day_start(r["requested_date"]))
        if r["denied_at"] is not None:
            out.append(f"❌ #{r['id']} for {day}, denied {fmt(r['denied_at'])}")
        else:
            later = ", later cancelled" if r["status"] == "cancelled" else ""
            out.append(f"✅ #{r['id']} for {day}, approved {fmt(r['approved_at'])}{later}")
    return "\n".join(out)


async def schedule_embed(bot: "MintBot") -> discord.Embed:
    rows = await bot.bookings.upcoming()
    lines = []
    for r in rows[:MAX_ROWS]:
        icon = "⛏️ **Now:**" if r["status"] == "started" else "📅"
        lines.append(f"{icon} #{r['request_id']} <@{r['player_id']}> "
                     f"{bot.villages.link(r['coords'], in_embed=True)} "
                     f"{fmt(r['starts_at'])} to {fmt_end(r['mint_ends_at'])}")
    if len(rows) > MAX_ROWS:
        lines.append(f"…and {len(rows) - MAX_ROWS} more")
    e = discord.Embed(title="Mint Schedule", colour=INDIGO,
                      description="\n".join(lines) or "No mint scheduled or active.")
    free = await free_starts(bot.conn, 5)
    e.add_field(name="Next free dates", value=", ".join(fmt_day(t) for t in free))
    return e


# --- request form ------------------------------------------------------

class RequestModal(discord.ui.Modal, title="Request a Mint"):
    def __init__(self, starts: list[int], contested: set[int]):
        first = next((t for t in starts if t not in contested), starts[0])
        super().__init__(timeout=900)
        self.date = discord.ui.Select(
            placeholder="Pick a free date",
            options=[discord.SelectOption(
                label=fmt_day(t) + (" (today)" if t == day_floor(now()) else ""),
                value=utc_date(t),
                description=f"Ends {fmt_end(t + MINT_SECONDS)}"
                            + (" (overlaps a pending request)" if t in contested else ""),
                default=t == first) for t in starts])
        self.coords = discord.ui.TextInput(placeholder="512|487", max_length=20)
        self.note = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, required=False, max_length=300)
        self.add_item(discord.ui.Label(
            text="Start date",
            description="The next free date is filled in. Starts 00:00 UTC.",
            component=self.date))
        self.add_item(discord.ui.Label(text="Village coords", component=self.coords))
        self.add_item(discord.ui.Label(text="Note for council (optional)",
                                       component=self.note))

    async def on_submit(self, inter: discord.Interaction) -> None:
        await submit_request(inter, self.coords.value, self.date.values[0], self.note.value)


async def submit_request(inter: discord.Interaction, coords: str, date: str,
                         note: str | None = None) -> None:
    """Shared by the form and /mint_request."""
    bot: MintBot = inter.client
    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        req_id = await bot.bookings.create(str(inter.user.id), coords, date, note)
    except BookingError as e:
        await say(inter, f"❌ {e}", private=True)
        return
    if await bot.post_review(req_id):
        tail = "Council will review it and the answer comes by DM."
    else:
        tail = ("⚠️ It is saved, but I couldn't post it for review. Please tell council "
                f"to use `/mint_approve {req_id}`.")
    r = await bot.bookings.get(req_id)
    await say(inter, f"✅ <@{inter.user.id}> requested mint #{req_id} for "
                     f"**{fmt_day(day_start(date))}** at {bot.villages.link(r['coords'])}. "
                     f"{tail}", private=True)


# --- public panel (ephemeral view) -------------------------------------

class PanelView(discord.ui.View):
    """Fixed custom_ids, so a posted panel keeps working after restarts."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Request Mint", emoji="⛏️", custom_id="mint:panel:request",
                       style=discord.ButtonStyle.primary)
    async def request(self, inter: discord.Interaction, _: discord.ui.Button):
        bot: MintBot = inter.client
        if await bot.bookings.active_for(str(inter.user.id)):
            await say(inter, "You already have an active or pending mint request. "
                             "Use **My Request** to see or cancel it.", private=True)
            return
        starts = await free_starts(bot.conn, MAX_OPTIONS)
        await inter.response.send_modal(
            RequestModal(starts, await contested(bot.conn, starts)))

    @discord.ui.button(label="My Request", emoji="📋", custom_id="mint:panel:mine",
                       style=discord.ButtonStyle.secondary)
    async def mine(self, inter: discord.Interaction, _: discord.ui.Button):
        bot: MintBot = inter.client
        r = await bot.bookings.active_for(str(inter.user.id))
        if r is None:
            await say(inter, "You have no active mint request.", private=True)
            return
        start, village = r["starts_at"], bot.villages.link(r["coords"])
        if start is None:
            await say(inter, f"⏳ Request #{r['id']} at {village} is waiting for "
                             f"review: {when(day_start(r['requested_date']))}.",
                      view=CancelView(r["id"]), private=True)
        elif start > now():
            await say(inter, f"✅ Request #{r['id']} at {village} is approved: "
                             f"{when(start)}.", view=CancelView(r["id"]), private=True)
        else:
            await say(inter, f"⛏️ Your mint at {village} is running until "
                             f"{fmt_end(r['mint_ends_at'])}.", private=True)

    @discord.ui.button(label="Schedule", emoji="📅", custom_id="mint:panel:schedule",
                       style=discord.ButtonStyle.secondary)
    async def schedule(self, inter: discord.Interaction, _: discord.ui.Button):
        await say(inter, embed=await schedule_embed(inter.client), private=True)


class CancelView(discord.ui.View):
    def __init__(self, req_id: int):
        super().__init__(timeout=600)
        self.req_id = req_id

    @discord.ui.button(label="Cancel this request", style=discord.ButtonStyle.danger)
    async def cancel(self, inter: discord.Interaction, _: discord.ui.Button):
        bot: MintBot = inter.client
        try:
            await bot.bookings.cancel_own(str(inter.user.id), self.req_id)
            text = f"Request #{self.req_id} cancelled. The date is free again."
        except BookingError as e:
            text = f"❌ {e}"
        await inter.response.edit_message(content=text, view=None)
        await bot.refresh_review(self.req_id)


# --- council review ----------------------------------------------------

_BUTTONS = {
    "approve": ("Approve", "✅", discord.ButtonStyle.success),
    "deny": ("Deny", "✖️", discord.ButtonStyle.danger),
    "history": ("Player History", "📜", discord.ButtonStyle.secondary),
}


class ReviewButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"mint:(?P<action>approve|deny|history):(?P<id>\d+)"):
    """The request id is in the custom_id, so cards keep working after restarts."""

    def __init__(self, action: str, req_id: int, disabled: bool = False):
        label, emoji, style = _BUTTONS[action]
        super().__init__(discord.ui.Button(
            label=label, emoji=emoji, style=style, disabled=disabled,
            custom_id=f"mint:{action}:{req_id}"))
        self.action, self.req_id = action, req_id

    @classmethod
    async def from_custom_id(cls, inter: discord.Interaction, item: discord.ui.Button,
                             match: re.Match[str]):
        return cls(match["action"], int(match["id"]))

    async def interaction_check(self, inter: discord.Interaction) -> bool:
        if inter.client.is_council(inter.user):
            return True
        await say(inter, "Council only.", private=True)
        return False

    async def callback(self, inter: discord.Interaction) -> None:
        bot: MintBot = inter.client
        if self.action == "approve":
            await approve_request(inter, self.req_id)
            return
        r = await bot.bookings.get(self.req_id)
        if r is None:
            await say(inter, f"There is no request #{self.req_id}.", private=True)
        elif self.action == "history":
            rows = await bot.bookings.recent_decisions(r["player_id"], limit=15)
            await say(inter, embed=discord.Embed(
                title="Player History", colour=INDIGO,
                description=f"<@{r['player_id']}>\n{decision_lines(rows)}"), private=True)
        elif r["status"] != "pending":
            await deny_request(inter, self.req_id, "")  # explains who decided, and refreshes
        else:
            await inter.response.send_modal(DenyModal(self.req_id))


def review_view(r: aiosqlite.Row) -> discord.ui.View:
    decided = r["status"] != "pending"
    view = discord.ui.View(timeout=None)
    view.add_item(ReviewButton("approve", r["id"], decided))
    view.add_item(ReviewButton("deny", r["id"], decided))
    view.add_item(ReviewButton("history", r["id"]))
    return view


class DenyModal(discord.ui.Modal, title="Deny Mint Request"):
    def __init__(self, req_id: int):
        super().__init__(timeout=900)
        self.req_id = req_id
        self.reason = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=500)
        self.add_item(discord.ui.Label(
            text="Reason", description="Sent to the player by DM.", component=self.reason))

    async def on_submit(self, inter: discord.Interaction) -> None:
        await deny_request(inter, self.req_id, self.reason.value)


async def approve_request(inter: discord.Interaction, req_id: int) -> None:
    """Shared by the button and /mint_approve."""
    bot: MintBot = inter.client
    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        start = await bot.bookings.approve(req_id, str(inter.user.id))
    except BookingError as e:
        await bot.refresh_review(req_id)
        await say(inter, f"❌ {e}", private=True)
        return
    r = await bot.bookings.get(req_id)
    village = bot.villages.link(r["coords"])
    await bot.finish_decision(
        r, f"✅ Your mint request #{req_id} at {village} was approved: {when(start)}.")
    # Public channel announcement (posted via bot channel, not ephemeral)
    if bot.channel is not None:
        await bot.channel.send(
            f"Approved #{req_id}: <@{r['player_id']}> {village} {when(start)} "
            f"(approved by <@{inter.user.id}>).")
    await say(inter, f"Approved #{req_id}.", private=True)


async def deny_request(inter: discord.Interaction, req_id: int, reason: str) -> None:
    """Shared by the pop-up and /mint_deny."""
    bot: MintBot = inter.client
    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        await bot.bookings.deny(req_id, str(inter.user.id), reason)
    except BookingError as e:
        await bot.refresh_review(req_id)
        await say(inter, f"❌ {e}", private=True)
        return
    r = await bot.bookings.get(req_id)
    await bot.finish_decision(
        r, f"❌ Your mint request #{req_id} for {fmt_day(day_start(r['requested_date']))} "
           f"was denied. Reason: {reason}")
    if bot.channel is not None:
        await bot.channel.send(
            f"Denied #{req_id} from <@{r['player_id']}>, by <@{inter.user.id}>. "
            f"Reason: {reason}")
    await say(inter, f"Denied #{req_id}.", private=True)