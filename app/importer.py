"""!mintimport: book a hand-kept list in one go, after showing what it will do."""
from __future__ import annotations

import asyncio
import difflib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from .bookings import NO_COORDS, BookingError, ImportPlan, ImportRow, clean_coords
from .clock import day_floor, fmt_day, now
from .views import GREEN, RED, YELLOW

if TYPE_CHECKING:
    from .bot import MintBot

HELP = ("Paste the list after the command, one mint per line: start date, player, coords.\n"
        "```\n!mintimport\n1/1 aditin98 394|368\n4/1 <@123456789012345678> 513|255\n"
        "25/1 Jdog. -\n```\n"
        "Dates are day/month. The player is a Discord username, server nickname or user ID. "
        "Use `-` if there are no coords yet. Leave free dates out.\n"
        "Nothing is booked until you have seen the result and clicked **Import**.")

_LINE = re.compile(
    r"(?P<day>\d{1,2})/(?P<month>\d{1,2})(?:\s*-\s*\d{1,2}/\d{1,2})?"  # 1/1 or 1/1-2/1
    r"\s+(?P<who>\S.*?)\s+(?P<coords>\(?\d{1,3}\s*\|\s*\d{1,3}\)?|-)")


@dataclass(frozen=True)
class Entry:
    """One line of the list, before its player is looked up."""
    line: str
    start: int
    who: str
    coords: str


def nearest_date(day: int, month: int) -> int | None:
    """00:00 UTC on that day in whichever year is closest to today."""
    today = day_floor(now())
    year = datetime.fromtimestamp(today, tz=timezone.utc).year
    found = []
    for y in (year - 1, year, year + 1):
        try:
            found.append(int(datetime(y, month, day, tzinfo=timezone.utc).timestamp()))
        except ValueError:  # no such day that year
            pass
    return min(found, key=lambda t: abs(t - today), default=None)


def parse(text: str) -> tuple[list[Entry], list[str]]:
    """The entries, and a message for every line that can't be read."""
    entries, problems = [], []
    for raw in text.splitlines():
        line = " ".join(raw.replace("```", " ").split())
        if not line:
            continue
        hit = _LINE.fullmatch(line)
        if hit is None:
            problems.append(f"`{_plain(line)}`: write it as `1/1 player 512|487`, "
                            "or `-` instead of the coords")
            continue
        start = nearest_date(int(hit["day"]), int(hit["month"]))
        if start is None:
            problems.append(f"`{_plain(line)}`: that date doesn't exist")
            continue
        coords = NO_COORDS if hit["coords"] == "-" else clean_coords(hit["coords"])
        entries.append(Entry(line, start, hit["who"], coords))
    return entries, problems


def _plain(text: str) -> str:
    return text.replace("`", "'")[:80]


def _names(m: discord.Member) -> set[str]:
    return {n.casefold() for n in (m.name, m.global_name, m.nick) if n}


async def _find(guild: discord.Guild, who: str) -> discord.Member | str:
    """The member with exactly this name or ID, or what is wrong."""
    if hit := re.fullmatch(r"<@!?(\d+)>|(\d{15,20})", who):
        found = await guild.query_members(user_ids=[int(hit[1] or hit[2])], limit=1)
        return found[0] if found else "nobody in this server has that ID"
    want = who.removeprefix("@").casefold()
    if not want:
        return "the player's name is missing"
    found = [m for m in await guild.query_members(query=want[:32], limit=100)
             if want in _names(m)]
    if len(found) == 1:
        return found[0]
    if found:
        return ("several people have that name, use one of these IDs: "
                + ", ".join(f"`{m.id}` ({_plain(m.name)})" for m in found[:5]))
    # Not found: suggest people whose name starts the same way.
    near = {n: m for m in await guild.query_members(query=want[:3], limit=100) for n in _names(m)}
    close = {near[n].id: near[n] for n in difflib.get_close_matches(want, near, n=3)}
    tip = ", ".join(f"`{m.name}` ({_plain(m.display_name)})" for m in close.values())
    return "nobody in this server has that name" + (f". Maybe {tip}?" if tip else "")


async def match_players(guild: discord.Guild,
                        entries: list[Entry]) -> tuple[list[ImportRow], list[str]]:
    rows, problems = [], []
    for e in entries:
        try:
            m = await _find(guild, e.who)
        except asyncio.TimeoutError:
            m = "Discord did not answer, try again"
        if isinstance(m, str):
            problems.append(f"`{_plain(e.line)}`: {m}")
        else:
            rows.append(ImportRow(e.start, str(m.id), e.coords, m.display_name))
    return rows, problems


def _row_line(r: ImportRow) -> str:
    running = " (running now)" if r.start <= now() else ""
    return (f"**{fmt_day(r.start)}** <@{r.player_id}> "
            f"({discord.utils.escape_markdown(r.name)}) `{r.coords}`{running}")


def preview_embed(plan: ImportPlan, problems: list[str]) -> discord.Embed:
    parts = []
    if problems:
        parts.append("**Fix these, then send the whole list again:**\n"
                     + "\n".join(f"❌ {p}" for p in problems))
    if plan.new:
        parts.append(("**These are fine:**\n" if problems else "**Will be booked:**\n")
                     + "\n".join(map(_row_line, plan.new)))
    if plan.skipped:
        parts.append("**Skipped:**\n" + "\n".join(plan.skipped))
    title, colour = ("Nothing can be booked yet", RED) if problems else \
        (f"Import {len(plan.new)} mint(s)?", YELLOW) if plan.new else \
        ("Nothing to import", GREEN)
    return discord.Embed(title=title, colour=colour,
                         description=_fit("\n\n".join(parts)))


def _fit(text: str, limit: int = 4000) -> str:
    """Cut at a line end, to stay under Discord's limit for one message."""
    return text if len(text) <= limit else text[:limit].rpartition("\n")[0] + "\n…"


class ImportView(discord.ui.View):
    def __init__(self, rows: list[ImportRow], user_id: int):
        super().__init__(timeout=900)
        self.rows, self.user_id = rows, user_id
        self.message: discord.Message | None = None

    async def interaction_check(self, inter: discord.Interaction) -> bool:
        if inter.user.id == self.user_id:
            return True
        await inter.response.send_message("Only the person who sent the list can do that.",
                                          ephemeral=True)
        return False

    async def on_timeout(self) -> None:
        if self.message:
            try:
                await self.message.edit(content="Nothing was imported: no answer in 15 minutes. "
                                                "Send the list again.", view=None)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Import", emoji="✅", style=discord.ButtonStyle.success)
    async def confirm(self, inter: discord.Interaction, _: discord.ui.Button):
        bot: MintBot = inter.client
        self.stop()
        await inter.response.edit_message(content="Importing…", view=None)
        try:
            ids = await bot.bookings.import_mints(self.rows, str(self.user_id))
        except BookingError as e:
            await inter.edit_original_response(content=f"❌ {e}")
            return
        # One message each, so council can cancel, move or change coords later.
        failed = [i for i in ids if not await bot.post_review(i)]
        text = f"✅ Booked {len(ids)} mint(s). Council can change them in the review channel."
        if failed:
            text += (f"\n⚠️ I could not post {len(failed)} of them there. "
                     "Run `/mint_setup` again to post the missing ones.")
        await inter.edit_original_response(content=text)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def abort(self, inter: discord.Interaction, _: discord.ui.Button):
        self.stop()
        await inter.response.edit_message(content="Nothing was imported.", view=None)


# "@mintbot !mintimport" reaches the bot as the command "!mintimport".
@commands.command(name="mintimport", aliases=["!mintimport"],
                  help="[Council] Book a pasted list of mints")
async def mintimport(ctx: commands.Context, *, text: str = "") -> None:
    bot: MintBot = ctx.bot
    settings = await bot.bookings.settings()
    review = bot.get_channel(int(settings.get("review_channel_id", 0)))
    if review is None:
        await ctx.send("❌ Run `/mint_setup` in the server first.")
        return
    try:
        # In a DM the author has no roles, so look them up in the server.
        member = await review.guild.fetch_member(ctx.author.id)
    except discord.NotFound:
        member = ctx.author
    if not bot.is_council(member):
        await ctx.send("Council only.")
        return
    if not text.strip():
        await ctx.send(HELP, allowed_mentions=discord.AllowedMentions.none())
        return
    async with ctx.typing():
        entries, problems = parse(text)
        rows, unknown = await match_players(review.guild, entries)
        plan = await bot.bookings.plan_import(rows)
    problems += unknown + plan.problems
    embed = preview_embed(plan, problems)
    if problems or not plan.new:
        await ctx.send(embed=embed)
        return
    view = ImportView(rows, ctx.author.id)
    view.message = await ctx.send(embed=embed, view=view)
