"""Run with: python -m unittest"""
import asyncio
import gzip
import io
import unittest
from unittest import mock

from PIL import Image

from app import board
from app.board import Board, BoardConfig, Row, load_rows, plain_name, render
from app.clock import day_start
from app.scheduler import Scheduler
from app.villages import Villages, check_world_host, parse_villages
from tests.test_bookings import Base

MAP = b"11,Phyx%27s+village,512,487,7,9000,0\n12,001,498,503,0,100,0\nbroken line\n"
URL = "https://en1.tribalwars.net/game.php?screen=info_village&id=11"


class VillageLinks(unittest.TestCase):
    def test_parse_plain_and_gzipped(self):
        want = {"512|487": 11, "498|503": 12}
        self.assertEqual(parse_villages(MAP), want)
        self.assertEqual(parse_villages(gzip.compress(MAP)), want)
        with self.assertRaises(ValueError):
            parse_villages(b"<html>closed</html>")

    def test_link(self):
        v = Villages("en1.tribalwars.net")
        self.assertEqual(v.link("512|487"), "`512|487`")  # map not loaded
        v._ids = parse_villages(MAP)
        self.assertEqual(v.link("512|487"), f"[512|487](<{URL}>)")
        self.assertEqual(v.link("512|487", in_embed=True), f"[512|487]({URL})")
        self.assertEqual(v.link("1|1"), "`1|1`")

    def test_world_host(self):
        self.assertEqual(check_world_host(" EN1.tribalwars.net "), "en1.tribalwars.net")
        for bad in ("https://en1.tribalwars.net", "en1", "en1.tribalwars.net/game.php"):
            with self.assertRaises(RuntimeError):
                check_world_host(bad)


class Announcements(Base):
    async def test_every_announcement_links_the_village(self):
        v = Villages("en1.tribalwars.net")
        v._ids = parse_villages(MAP)
        await self.book("p", "2027-01-01")
        await self.book("q", "2027-01-10")
        sent = []

        async def send(text):
            sent.append(text)

        s = Scheduler(self.path, send, link=v.link)
        for date in ("2027-01-01", "2027-01-02", "2027-01-03", "2027-01-04"):
            self.time = day_start(date) + 5
            await s._tick()
        self.assertEqual([t.count(f"[512|487](<{URL}>)") for t in sent], [1, 1, 1])


class Picture(Base):
    CFG = BoardConfig("h", 21, "u", "secret", "mint.png", True, "https://x/mint.png")

    async def book_id(self, player, date):
        return await self.book(str(player), date)

    async def test_phases(self):
        await self.book_id(1, "2027-01-01")
        await self.book_id(2, "2027-01-04")
        got = {}
        for date in ("2026-12-31", "2027-01-02", "2027-01-03", "2027-01-04", "2027-01-07"):
            self.time = day_start(date) + 60
            got[date[5:]] = [r.phase for r in await load_rows(self.conn)]
        self.assertEqual(got, {"12-31": ["next", "next"], "01-02": ["mint", "next"],
                               "01-03": ["day_off", "next"], "01-04": ["mint"], "01-07": []})

    async def test_uploads_only_when_something_changed(self):
        with mock.patch.object(board, "upload") as up:
            b = Board(self.conn, self.CFG, mock.AsyncMock(return_value="Name"), 30)
            self.assertTrue(await b.update())
            self.assertFalse(await b.update())
            req = await self.book_id(1, "2027-01-01")
            self.assertTrue(await b.update())
            await self.b.change_coords(req, "1|2", "c", "x")
            self.assertTrue(await b.update())
            self.assertFalse(await b.update())
            self.assertTrue(await b.update(force=True))
            self.time += 86400
            self.assertTrue(await b.update())
            up.side_effect = OSError("down")
            self.time += 86400
            for _ in range(2):  # a failed upload is tried again
                with self.assertRaises(OSError):
                    await b.update()
            up.side_effect = None
            self.assertTrue(await b.update())

    async def test_picture_follows_every_booking_change_at_once(self):
        with mock.patch.object(board, "upload") as up:
            b = Board(self.conn, self.CFG, mock.AsyncMock(return_value="Name"), 3600)
            self.b.on_change = b.booking_changed
            task = asyncio.create_task(b.run())

            async def uploads(n):
                for _ in range(200):
                    if up.call_count >= n:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(up.call_count, n)

            await uploads(1)
            one = await self.book_id(1, "2027-01-01")
            await uploads(2)
            two = await self.book_id(2, "2027-01-04")
            await uploads(3)
            await self.b.change_date(one, "2027-01-04", two, "c", "x")
            await uploads(4)
            await self.b.change_date(one, "2027-01-10", None, "c", "x")
            await uploads(5)
            await self.b.change_coords(one, "1|2", "c", "x")
            await uploads(6)
            await self.b.cancel_own("1")
            await uploads(7)
            await self.b.force_start(two, "c", "x")
            await uploads(8)
            task.cancel()

    def test_render_and_names(self):
        self.assertEqual(plain_name("Phyxius 🦆"), "Phyxius")
        self.assertEqual(plain_name("𝓡𝓲𝓴𝓾"), "Riku")
        self.assertEqual(plain_name("🦆"), "Unknown player")
        t = day_start("2027-01-01")
        rows = [Row("next", 1, "1|2", t, t + 172800, t + 259200)] * 30
        for some in ([], rows):
            img = Image.open(io.BytesIO(render(some, {1: "N" * 80}, [t], t)))
            self.assertEqual((img.format, img.width), ("PNG", 640))
            self.assertLess(img.height, 700)

    def test_password_is_not_printed(self):
        self.assertNotIn("secret", repr(self.CFG))


if __name__ == "__main__":
    unittest.main()
