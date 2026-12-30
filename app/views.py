"""Discord UI: the request panel, the request form and the review cards."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import aiosqlite
import discord

from .bookings import BookingError, when
from .clock import day_floor, day_start, fmt, fmt_day, fmt_end, now, utc_date
from .slots import CYCLE_SECONDS, MINT_SECONDS, contested, free_starts, trade_dates

if TYPE_CHECKING:
    from .bot import MintBot

INDIGO = discord.Colour(0x6366F1)
YELLOW = discord.Colour(0xFACC15)
GREEN = discord.Colour(0x22C55E)
RED = discord.Colour(0xEF4444)
GREY = discord.Colour(0x6B7280)

MAX_OPTIONS = 25  # Discord's limit for one dropdown
MAX_ROWS = 15  # keeps the schedule under Discord's text limit


async def say(inter: discord.Interaction, text: str = "", **kwargs) -> None:
    """Reply so that only the person who clicked sees it."""
    if inter.response.is_done():
        await inter.followup.send(text, ephemeral=True, **kwargs)
    else:
        await inter.response.send_message(text, ephemeral=True, **kwargs)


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
        """
        `starts` are the free dates, soonest first. Pre-selects the soonest one
        nobody else is waiting for, so players don't all get the same date.
        """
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
        bot: MintBot = inter.client
        date = self.date.values[0]
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            req_id = await bot.bookings.create(
                str(inter.user.id), self.coords.value, date, self.note.value)
        except BookingError as e:
            await say(inter, f"❌ {e}")
            return
        if await bot.post_review(req_id):
            tail = "Council will review it and you'll get the answer by DM."
        else:
            tail = ("⚠️ It is saved, but council can't see it yet. Ask them to choose a "
                    "review channel with `/mint_setup`; waiting requests are posted there.")
        r = await bot.bookings.get(req_id)
        await say(inter, f"✅ You requested mint #{req_id} for **{fmt_day(day_start(date))}** "
                         f"at {bot.villages.link(r['coords'])}. {tail}")


# --- public panel ------------------------------------------------------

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
                             "Use **My Request** to see or cancel it.")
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
            await say(inter, "You have no active mint request.")
            return
        start, village = r["starts_at"], bot.villages.link(r["coords"])
        if start is None:
            await say(inter, f"⏳ Request #{r['id']} at {village} is waiting for "
                             f"review: {when(day_start(r['requested_date']))}.",
                      view=CancelView(r["id"]))
        elif start > now():
            await say(inter, f"✅ Request #{r['id']} at {village} is approved: "
                             f"{when(start)}.", view=CancelView(r["id"]))
        else:
            await say(inter, f"⛏️ Your mint at {village} is running until "
                             f"{fmt_end(r['mint_ends_at'])}.")

    @discord.ui.button(label="Schedule", emoji="📅", custom_id="mint:panel:schedule",
                       style=discord.ButtonStyle.secondary)
    async def schedule(self, inter: discord.Interaction, _: discord.ui.Button):
        await say(inter, embed=await schedule_embed(inter.client))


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
    # Once approved, until the mint starts (Cancel Mint: until it ends):
    "cancel": ("Cancel Mint", "🚫", discord.ButtonStyle.danger),
    "coords": ("Change Coords", "📍", discord.ButtonStyle.secondary),
    "move": ("Trade Spot", "🔁", discord.ButtonStyle.secondary),
    "start": ("Start Now", "⏩", discord.ButtonStyle.secondary),
}
_MANAGE = ("cancel", "coords", "move", "start")


def _can_manage(r: aiosqlite.Row) -> bool:
    return r["mint_status"] == "scheduled" and r["starts_at"] > now()


def _can_cancel(r: aiosqlite.Row) -> bool:
    return r["mint_status"] in ("scheduled", "started") and r["mint_ends_at"] > now()


class ReviewButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=rf"mint:(?P<action>{'|'.join(_BUTTONS)}):(?P<id>\d+)"):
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
        await say(inter, "Council only.")
        return False

    async def callback(self, inter: discord.Interaction) -> None:
        bot: MintBot = inter.client
        if self.action == "approve":
            await approve_request(inter, self.req_id)
            return
        r = await bot.bookings.get(self.req_id)
        if r is None:
            await say(inter, f"There is no request #{self.req_id}.")
        elif self.action == "history":
            rows = await bot.bookings.recent_decisions(r["player_id"], limit=15)
            await say(inter, embed=discord.Embed(
                title="Player History", colour=INDIGO,
                description=f"<@{r['player_id']}>\n{decision_lines(rows)}"))
        elif self.action in _MANAGE:
            if _can_manage(r) or (self.action == "cancel" and _can_cancel(r)):
                dates = await _date_options(bot, r["id"]) if self.action == "move" else None
                await inter.response.send_modal(ManageModal(self.action, r, dates))
            else:
                await say(inter, "That mint is already over or no longer booked."
                          if self.action == "cancel" or not _can_cancel(r)
                          else "That mint has already started. It can only be cancelled now.")
                await bot.refresh_review(self.req_id)
        elif r["status"] != "pending":
            await deny_request(inter, self.req_id, "")  # explains who decided, and refreshes
        else:
            await inter.response.send_modal(DenyModal(self.req_id))


def review_view(r: aiosqlite.Row) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    if _can_manage(r):
        for action in _MANAGE:
            view.add_item(ReviewButton(action, r["id"]))
    elif _can_cancel(r):
        view.add_item(ReviewButton("cancel", r["id"]))
    else:
        decided = r["status"] != "pending"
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


async def _date_options(bot: "MintBot", req_id: int) -> list[discord.SelectOption]:
    """Dates a mint can move to, and who has the booked ones."""
    dates = await trade_dates(bot.conn, req_id, MAX_OPTIONS)
    wanted = await contested(bot.conn, [t for t, m in dates if m is None])
    names = await bot.player_names({int(m["player_id"]) for _, m in dates if m})
    options = []
    for t, m in dates:
        if m:
            who = names[int(m["player_id"])]
            label = f"{fmt_day(t)}: booked by {who}"
            text = f"Trade dates with {who} ({m['coords']})"
        else:
            label = f"{fmt_day(t)}: free"
            text = f"Ends {fmt_end(t + MINT_SECONDS)}"
            if t <= now():
                text = "Today, so the mint starts right away"
            elif t in wanted:
                text += " (a pending request wants this date)"
        # Carries who had the date, so a trade is never made with someone else.
        options.append(discord.SelectOption(
            label=label[:100], description=text[:100],
            value=f"{utc_date(t)}:{m['request_id'] if m else ''}"))
    return options


class ManageModal(discord.ui.Modal):
    """Asks for the reason, and the new value where there is one."""

    def __init__(self, action: str, r: aiosqlite.Row,
                 dates: list[discord.SelectOption] | None = None):
        super().__init__(title=f"{_BUTTONS[action][0]}: request #{r['id']}", timeout=900)
        self.action, self.req_id = action, r["id"]
        self.value = None
        if action == "coords":
            self.value = discord.ui.TextInput(default=r["coords"], max_length=20)
            self.add_item(discord.ui.Label(text="New coords", component=self.value))
        elif action == "move":
            self.value = discord.ui.Select(placeholder="Pick a date", options=dates)
            self.add_item(discord.ui.Label(
                text="New date", component=self.value,
                description=f"Now {fmt_day(r['starts_at'])}. If the date is booked, "
                            "the two players trade dates."))
        self.reason = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=500)
        note = "Sent by DM to every player whose date changes." if action == "move" \
            else "Sent to the player by DM."
        if action == "cancel" and r["starts_at"] <= now():
            note += " This mint is running now. Its dates become free again."
        if action == "start":
            note += " Starts even if another mint or day off is still running."
        self.add_item(discord.ui.Label(text="Reason", description=note, component=self.reason))

    async def on_submit(self, inter: discord.Interaction) -> None:
        bot: MintBot = inter.client
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            news = await self._apply(bot, str(inter.user.id))
        except BookingError as e:
            await bot.refresh_review(self.req_id)
            await say(inter, f"❌ {e}")
            return
        for req_id, text in news.items():
            await bot.finish_decision(
                await bot.bookings.get(req_id),
                f"Your mint request #{req_id} {text}\nReason: {self.reason.value}")
        await say(inter, "Done.\n" + "\n".join(f"Request #{i} {t}" for i, t in news.items()))

    async def _apply(self, bot: "MintBot", actor: str) -> dict[int, str]:
        """Do it. Returns what to tell the players, by request id."""
        req_id, reason, bookings = self.req_id, self.reason.value, bot.bookings
        if self.action == "cancel":
            if await bookings.cancel_mint(req_id, actor, reason):
                await bot.announce_cancelled(await bookings.get(req_id))
            return {req_id: "was cancelled by council."}
        if self.action == "coords":
            old, new = await bookings.change_coords(req_id, self.value.value, actor, reason)
            return {req_id: f"was changed from `{old}` to {bot.villages.link(new)}."}
        if self.action == "start":
            await bookings.force_start(req_id, actor, reason)
            changed = [req_id]
        else:
            date, _, other = self.value.values[0].partition(":")
            changed = await bookings.change_date(
                req_id, date, int(other) if other else None, actor, reason)
        return {i: f"was moved: {when((await bookings.get(i))['starts_at'])}."
                for i in changed}


async def approve_request(inter: discord.Interaction, req_id: int) -> None:
    bot: MintBot = inter.client
    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        start = await bot.bookings.approve(req_id, str(inter.user.id))
    except BookingError as e:
        await bot.refresh_review(req_id)
        await say(inter, f"❌ {e}")
        return
    r = await bot.bookings.get(req_id)
    village = bot.villages.link(r["coords"])
    await bot.finish_decision(
        r, f"✅ Your mint request #{req_id} at {village} was approved: {when(start)}.")
    await say(inter, f"Approved #{req_id}: <@{r['player_id']}> {village} {when(start)} "
                     f"(approved by <@{inter.user.id}>).")


async def deny_request(inter: discord.Interaction, req_id: int, reason: str) -> None:
    bot: MintBot = inter.client
    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        await bot.bookings.deny(req_id, str(inter.user.id), reason)
    except BookingError as e:
        await bot.refresh_review(req_id)
        await say(inter, f"❌ {e}")
        return
    r = await bot.bookings.get(req_id)
    await bot.finish_decision(
        r, f"❌ Your mint request #{req_id} for {fmt_day(day_start(r['requested_date']))} "
           f"was denied. Reason: {reason}")
    await say(inter, f"Denied #{req_id} from <@{r['player_id']}>, by <@{inter.user.id}>. "
                     f"Reason: {reason}")
