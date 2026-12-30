"""
Turns coords into links to the village in the game.

The link needs the village's id, which is looked up in the world's public map
file. No game login is involved. The map is loaded in the background, so a slow
or unreachable game server never delays a message: coords are then sent plain.
"""
from __future__ import annotations

import asyncio
import logging
import re
import zlib

import aiohttp

log = logging.getLogger("mintbot.villages")

REFRESH_SECONDS = 3900  # the game asks for at most one download an hour
RETRY_SECONDS = 600
MAX_BYTES = 64 * 1024 * 1024


def check_world_host(host: str) -> str:
    host = host.strip().lower()
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+){2,}", host):
        raise RuntimeError(
            f"WORLD_HOST must be just the world's hostname, e.g. en123.tribalwars.net, not {host!r}")
    return host


def parse_villages(raw: bytes) -> dict[str, int]:
    """village.txt (gzipped or not) -> {'512|487': village id}."""
    if raw[:2] == b"\x1f\x8b":
        gz = zlib.decompressobj(zlib.MAX_WBITS | 16)
        raw = gz.decompress(raw, MAX_BYTES)
        if gz.unconsumed_tail:
            raise ValueError("map file is too large")
    ids: dict[str, int] = {}
    # id,name,x,y,player_id,points,bonus_id. Names are URL-encoded, so no stray commas.
    for line in raw.decode("utf-8", "replace").splitlines():
        f = line.split(",")
        if len(f) >= 6 and f[0].isdecimal() and f[2].isdecimal() and f[3].isdecimal():
            ids[f"{int(f[2])}|{int(f[3])}"] = int(f[0])
    if not ids:
        raise ValueError("no villages in the map file")
    return ids


class Villages:
    def __init__(self, host: str | None):
        self.host = host  # None: links are off
        self._ids: dict[str, int] = {}

    def url(self, coords: str) -> str | None:
        village_id = self._ids.get(coords)
        if village_id is None:
            return None
        return f"https://{self.host}/game.php?screen=info_village&id={village_id}"

    def link(self, coords: str, in_embed: bool = False) -> str:
        """Clickable coords, or plain ones if the village is unknown."""
        url = self.url(coords)
        if url is None:
            return f"`{coords}`"
        # In a normal message, < > stops Discord adding a website preview.
        return f"[{coords}]({url})" if in_embed else f"[{coords}](<{url}>)"

    async def refresh(self) -> bool:
        """Reload the map. Keeps the old one, and returns False, if that fails."""
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
                headers={"User-Agent": "mintbot/1.0 (read-only public world data)"},
            ) as http:
                raw = await self._download(http)
            self._ids = await asyncio.to_thread(parse_villages, raw)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, zlib.error) as e:
            log.warning("could not load the map of %s: %s: %s", self.host, type(e).__name__, e)
            return False
        log.info("loaded %d villages from %s", len(self._ids), self.host)
        return True

    async def _download(self, http: aiohttp.ClientSession) -> bytes:
        for name in ("village.txt.gz", "village.txt"):
            async with http.get(f"https://{self.host}/map/{name}",
                                allow_redirects=False) as res:
                if res.status == 404:
                    continue
                if res.status != 200:  # closed worlds redirect to an archive page
                    raise ValueError(f"HTTP {res.status}; is the world open?")
                raw = bytearray()
                async for chunk in res.content.iter_chunked(1 << 16):
                    raw += chunk
                    if len(raw) > MAX_BYTES:
                        raise ValueError("map file is too large")
                return bytes(raw)
        raise ValueError("map file not found; is WORLD_HOST right?")

    async def run(self, loaded: bool) -> None:
        """Keep the map fresh; `loaded` says whether the first refresh worked."""
        while True:
            await asyncio.sleep(REFRESH_SECONDS if loaded else RETRY_SECONDS)
            loaded = await self.refresh()
