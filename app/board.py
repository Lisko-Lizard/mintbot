"""
Schedule picture for the forum.

Draws the schedule as a PNG and keeps one file on an FTP server up to date, so
a forum post that links to it always shows the current schedule.
"""
from __future__ import annotations

import asyncio
import ftplib
import io
import logging
import posixpath
import ssl
import unicodedata
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import aiosqlite
from PIL import Image, ImageDraw, ImageFont

from .clock import fmt, fmt_day, fmt_end, now, utc_date
from .slots import free_starts

log = logging.getLogger("mintbot.board")

NameFn = Callable[[int], Awaitable[str]]

MAX_ROWS = 10
FTP_TIMEOUT = 20
MAX_RETRY_SECONDS = 900  # a wrong password every 30s would get the bot banned

WIDTH, PAD, ROW = 640, 20, 34
PAPER, PAPER_ALT, HEADER = "#f4e4bc", "#ead5a0", "#c9a868"
INK, FADED, BORDER = "#3b2408", "#7a5c30", "#7d510f"
GREEN, AMBER = "#2f6b1f", "#9a5b00"
_FONTS = {
    False: ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "DejaVuSans.ttf", "arial.ttf"),
    True: ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf",
           "arialbd.ttf"),
}


@dataclass(frozen=True)
class BoardConfig:
    host: str
    port: int
    user: str
    password: str = field(repr=False)
    path: str  # file on the FTP server, e.g. public_html/mint.png
    tls: bool
    url: str   # where that file is on the web


@dataclass(frozen=True)
class Row:
    phase: str  # 'mint', 'day_off' or 'next'
    player_id: int
    coords: str
    starts_at: int
    mint_ends_at: int
    cooldown_ends_at: int


async def load_rows(conn: aiosqlite.Connection) -> list[Row]:
    """The running cycle, if any, and everything booked after it."""
    t = now()
    async with conn.execute(
        "SELECT player_id, coords, starts_at, mint_ends_at, cooldown_ends_at FROM mints "
        "WHERE status != 'cancelled' AND cooldown_ends_at > ? ORDER BY starts_at", (t,)
    ) as cur:
        found = await cur.fetchall()
    return [Row("next" if r["starts_at"] > t else "mint" if r["mint_ends_at"] > t else "day_off",
                int(r["player_id"]), r["coords"], r["starts_at"], r["mint_ends_at"],
                r["cooldown_ends_at"]) for r in found]


# --- drawing -------------------------------------------------------------

def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    for name in _FONTS[bold]:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def plain_name(name: str) -> str:
    """Reduce a Discord name to characters the font can draw (no emoji)."""
    kept = "".join(c for c in unicodedata.normalize("NFKC", name)
                   if unicodedata.category(c)[0] in "LNPZ" or c in "+=<>|~^$")
    return " ".join(kept.split()) or "Unknown player"


def _fit(d: ImageDraw.ImageDraw, text: str, font, width: int) -> str:
    if d.textlength(text, font=font) <= width:
        return text
    while text and d.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def render(rows: list[Row], names: dict[int, str], free: list[int], updated: int) -> bytes:
    current = next((r for r in rows if r.phase != "next"), None)
    coming = [r for r in rows if r.phase == "next"]
    shown = coming[:MAX_ROWS]
    lines = max(1, len(shown)) + (len(coming) > MAX_ROWS)

    top, now_h = 52, 74
    table = top + now_h + 14
    height = table + ROW * (lines + 1) + 74
    img = Image.new("RGB", (WIDTH, height), PAPER)
    d = ImageDraw.Draw(img)
    text, bold = _font(16), _font(16, True)
    small, title = _font(13), _font(22, True)
    right = WIDTH - PAD

    d.rectangle((0, 0, WIDTH, top), fill=HEADER)
    d.text((PAD, top / 2), "Mint Schedule", font=title, fill=INK, anchor="lm")
    d.text((right, top / 2), "All times UTC", font=small, fill=INK, anchor="rm")

    y = top + 24
    if current is None:
        d.text((PAD, y), "No mint running", font=bold, fill=FADED, anchor="lm")
        if shown:
            d.text((PAD, y + 26), f"Next start: {fmt(shown[0].starts_at)}",
                   font=text, fill=INK, anchor="lm")
    else:
        if current.phase == "mint":
            label, colour, until = "MINTING NOW", GREEN, current.mint_ends_at
        else:
            label, colour, until = "DAY OFF", AMBER, current.cooldown_ends_at
        d.text((PAD, y), label, font=bold, fill=colour, anchor="lm")
        d.text((right, y), f"until {fmt_end(until)}", font=text, fill=INK, anchor="rm")
        who = names[current.player_id] if current.phase == "mint" else \
            f"Last mint: {names[current.player_id]}"
        d.text((PAD, y + 28), _fit(d, who, bold, 420), font=bold, fill=INK, anchor="lm")
        d.text((right, y + 28), current.coords, font=bold, fill=INK, anchor="rm")

    cols = (PAD, 250, right)  # dates, player, coords (right-aligned)
    d.rectangle((0, table, WIDTH, table + ROW), fill=HEADER)
    mid = table + ROW / 2
    d.text((cols[0], mid), "Mint days", font=bold, fill=INK, anchor="lm")
    d.text((cols[1], mid), "Player", font=bold, fill=INK, anchor="lm")
    d.text((cols[2], mid), "Coords", font=bold, fill=INK, anchor="rm")
    for i, r in enumerate(shown):
        y = table + ROW * (i + 1)
        if i % 2:
            d.rectangle((0, y, WIDTH, y + ROW), fill=PAPER_ALT)
        mid = y + ROW / 2
        d.text((cols[0], mid), f"{fmt_day(r.starts_at)} - {fmt_day(r.mint_ends_at - 60)}",
               font=text, fill=INK, anchor="lm")
        d.text((cols[1], mid), _fit(d, names[r.player_id], text, 270),
               font=text, fill=INK, anchor="lm")
        d.text((cols[2], mid), r.coords, font=text, fill=INK, anchor="rm")
    end = table + ROW * (len(shown) + 1)
    if not shown:
        d.text((PAD, end + ROW / 2), "Nothing booked", font=text, fill=FADED, anchor="lm")
    elif len(coming) > MAX_ROWS:
        d.text((PAD, end + ROW / 2), f"and {len(coming) - MAX_ROWS} more",
               font=text, fill=FADED, anchor="lm")

    foot = table + ROW * (lines + 1) + 8
    d.line((PAD, foot, right, foot), fill=HEADER, width=1)
    d.text((PAD, foot + 20), "Next free: " + ", ".join(fmt_day(t) for t in free),
           font=text, fill=INK, anchor="lm")
    d.text((PAD, foot + 45), f"Updated {fmt(updated)}", font=small, fill=FADED, anchor="lm")
    d.rectangle((0, 0, WIDTH - 1, height - 1), outline=BORDER, width=2)

    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


# --- upload --------------------------------------------------------------

class _FTPS(ftplib.FTP_TLS):
    """Reuses the login's TLS session for transfers, which many servers demand."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host,
                                            session=self.sock.session)
        return conn, size


def upload(cfg: BoardConfig, data: bytes) -> None:
    """Blocking. Uploads beside the old file, then swaps, so readers never see half."""
    if cfg.tls:
        ftp = _FTPS(timeout=FTP_TIMEOUT, context=ssl.create_default_context())
    else:
        ftp = ftplib.FTP(timeout=FTP_TIMEOUT)
    try:
        ftp.connect(cfg.host, cfg.port)
        ftp.login(cfg.user, cfg.password)  # FTP_TLS encrypts before logging in
        if cfg.tls:
            ftp.prot_p()
        folder, name = posixpath.split(cfg.path)
        if folder:
            ftp.cwd(folder)
        temp = f"new-{name}"
        ftp.storbinary(f"STOR {temp}", io.BytesIO(data))
        try:
            ftp.rename(temp, name)
        except ftplib.error_perm:  # some servers won't rename onto an existing file
            ftp.delete(name)
            ftp.rename(temp, name)
        try:
            ftp.quit()
        except ftplib.all_errors:
            pass  # the file is already in place
    finally:
        ftp.close()


class Board:
    def __init__(self, conn: aiosqlite.Connection, cfg: BoardConfig, name_of: NameFn,
                 poll_seconds: int):
        self.conn = conn
        self.cfg = cfg
        self.name_of = name_of
        self.poll_seconds = poll_seconds
        self._uploaded: tuple | None = None  # what the picture on the server shows
        self._lock = asyncio.Lock()
        self._changed = asyncio.Event()

    async def update(self, force: bool = False) -> bool:
        """Upload a new picture if anything on it changed. Raises if that fails."""
        async with self._lock:
            rows = await load_rows(self.conn)
            free = await free_starts(self.conn, 3)
            # The date is included so it refreshes daily, picking up new names.
            state = (utc_date(now()), rows, free)
            if state == self._uploaded and not force:
                return False
            names = {i: plain_name(await self.name_of(i)) for i in {r.player_id for r in rows}}
            data = await asyncio.to_thread(render, rows, names, free, now())
            await asyncio.to_thread(upload, self.cfg, data)
            self._uploaded = state
            log.info("schedule picture uploaded (%d bytes)", len(data))
            return True

    def booking_changed(self) -> None:
        """Check the picture now instead of at the next poll."""
        self._changed.set()

    async def run(self) -> None:
        """
        Keep the picture current: right after a booking changes, and on every
        poll for what changes with time. Waits longer after each failure in a row.
        """
        delay = self.poll_seconds
        while True:
            self._changed.clear()
            try:
                await self.update()
                delay = self.poll_seconds
            except Exception as e:
                delay = min(delay * 2, MAX_RETRY_SECONDS)
                log.error("schedule picture not updated, retrying in %ss: %s: %s",
                          delay, type(e).__name__, e)
            try:
                await asyncio.wait_for(self._changed.wait(), delay)
            except TimeoutError:
                pass
