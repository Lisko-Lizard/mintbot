"""Run with: python -m unittest"""
import asyncio
import pathlib
import sqlite3
import tempfile
import unittest
from unittest import mock

from app import clock, db
from app.bookings import BookingError, Bookings, clean_coords
from app.clock import day_start, fmt, fmt_day, fmt_end, utc_date
from app.scheduler import Scheduler
from app.slots import contested, free_starts, resolve_slot, trade_dates

HOUR = 3600
# The moment in the bug report: 30 Dec 2026, 17:34 UTC.
REPORTED = day_start("2026-12-30") + 17 * HOUR + 34 * 60


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(pathlib.Path(self.tmp.name) / "t.db")
        self.time = REPORTED
        p = mock.patch.object(clock, "time", mock.Mock(time=lambda: self.time))
        p.start()
        self.addCleanup(p.stop)
        self.conn = await db.connect(self.path)
        self.b = Bookings(self.conn)

    async def asyncTearDown(self):
        await self.conn.close()

    async def book(self, player, date):
        req = await self.b.create(player, "512|487", date)
        await self.b.approve(req, "council")
        return req

    async def free(self, date):
        return (await resolve_slot(self.conn, date)).ok


class Slots(Base):
    async def test_only_every_third_day_can_be_booked(self):
        got = [d for d in range(1, 32) if await self.free(f"2027-01-{d:02}")]
        self.assertEqual(got, [1, 4, 7, 10, 13, 16, 19, 22, 25, 28, 31])
        self.assertTrue(await self.free("2027-02-03"))
        with self.assertRaisesRegex(BookingError, "every third day.*Mon 4 Jan"):
            await self.b.create("p", "1|2", "2027-01-02")

    async def test_past_date_offers_next_start_day(self):
        res = await resolve_slot(self.conn, "2026-12-29")
        self.assertFalse(res.ok)
        self.assertEqual(res.next_available, day_start("2027-01-01"))

    async def test_today_is_offered_on_a_start_day_only(self):
        for today, first in (("2027-01-01", "2027-01-01"), ("2027-01-02", "2027-01-04")):
            self.time = day_start(today) + 86399
            self.assertEqual((await free_starts(self.conn, 1))[0], day_start(first))

    async def test_form_lists_only_free_dates(self):
        await self.book("p", "2027-01-04")
        self.assertEqual([fmt_day(t) for t in await free_starts(self.conn, 3)],
                         ["Fri 1 Jan", "Thu 7 Jan", "Sun 10 Jan"])
        res = await resolve_slot(self.conn, "2027-01-04")
        self.assertEqual(res.next_available, day_start("2027-01-07"))

    async def test_pending_request_is_flagged_but_still_free(self):
        await self.b.create("p", "1|2", "2027-01-04")
        starts = await free_starts(self.conn, 5)
        self.assertEqual(await contested(self.conn, starts), {day_start("2027-01-04")})

    async def test_late_start_does_not_cost_a_day(self):
        await self.book("p", "2027-01-01")
        self.time = day_start("2027-01-01") + 29
        await Scheduler(self.path, mock.AsyncMock())._tick()
        self.assertEqual((await free_starts(self.conn, 1))[0], day_start("2027-01-04"))

    async def test_force_start_counts_from_midnight_today(self):
        req, later = await self.book("p", "2027-01-04"), await self.book("q", "2027-01-16")
        with self.assertRaisesRegex(BookingError, "next mint in line"):
            await self.b.force_start(later, "council", "x")
        await self.b.force_start(req, "council", "x")
        self.assertEqual((await self.b.get(req))["starts_at"], day_start("2026-12-30"))
        # It runs until 2 Jan, so 1 Jan is skipped and the start days stay the same.
        self.assertEqual((await free_starts(self.conn, 1))[0], day_start("2027-01-04"))


class Flow(Base):
    async def test_one_active_request(self):
        await self.b.create("p", "1|2", "2027-01-01")
        with self.assertRaisesRegex(BookingError, "already have"):
            await self.b.create("p", "1|2", "2027-01-10")

    async def test_pending_requests_outside_the_review_channel(self):
        one = await self.b.create("p", "1|2", "2027-01-01")
        two = await self.b.create("q", "1|2", "2027-01-01")
        await self.b.set_card(one, 700, 1)
        self.assertEqual([r["id"] for r in await self.b.cards_to_post(700)], [two])
        self.assertEqual([r["id"] for r in await self.b.cards_to_post(800)], [one, two])
        await self.b.deny(one, "c", "x")
        self.assertEqual([r["id"] for r in await self.b.cards_to_post(800)], [two])

    async def test_first_decision_wins(self):
        req = await self.b.create("p", "1|2", "2027-01-01")
        res = await asyncio.gather(self.b.approve(req, "a"), self.b.deny(req, "b", "no"),
                                   self.b.approve(req, "c"), return_exceptions=True)
        self.assertEqual([isinstance(x, BookingError) for x in res], [False, True, True])
        self.assertIn("already approved by <@a>", str(res[1]))
        self.assertEqual(len(await self.b.upcoming()), 1)

    async def test_same_date_approved_at_once(self):
        one = await self.b.create("p", "1|2", "2027-01-01")
        two = await self.b.create("q", "3|4", "2027-01-01")
        res = await asyncio.gather(self.b.approve(one, "a"), self.b.approve(two, "b"),
                                   return_exceptions=True)
        self.assertIsInstance(res[1], BookingError)
        self.assertEqual((await self.b.get(two))["status"], "pending")
        self.assertEqual(len(await self.b.upcoming()), 1)

    async def test_cancel_frees_date_but_not_after_start(self):
        await self.book("p", "2027-01-01")
        await self.b.cancel_own("p")
        self.assertTrue(await self.free("2027-01-01"))
        await self.book("p", "2027-01-01")
        self.time = day_start("2027-01-01") + 5  # due, not announced yet
        with self.assertRaisesRegex(BookingError, "already started"):
            await self.b.cancel_own("p")

    async def test_council_can_cancel_a_running_mint(self):
        one, two = await self.book("p", "2027-01-01"), await self.book("q", "2027-01-07")
        send = mock.AsyncMock()
        self.time = day_start("2027-01-01") + 5
        await Scheduler(self.path, send)._tick()
        self.assertEqual((await self.b.get(one))["mint_status"], "started")
        self.assertTrue(await self.b.cancel_mint(one, "council", "x"))
        self.assertTrue(await self.free("2027-01-01"))
        await self.b.create("p", "1|2", "2027-01-04")  # the player can request again
        self.assertFalse(await self.b.cancel_mint(two, "council", "x"))  # not started yet
        self.time = day_start("2027-01-03") + 5
        await Scheduler(self.path, send)._tick()
        self.assertEqual(send.await_count, 1)  # only the start, nothing on days 2 and 3

    async def test_finished_mint_cannot_be_cancelled(self):
        req = await self.book("p", "2027-01-01")
        self.time = day_start("2027-01-03")
        with self.assertRaisesRegex(BookingError, "already over"):
            await self.b.cancel_mint(req, "council", "x")

    async def starts(self, *reqs):
        return [utc_date((await self.b.get(r))["starts_at"])[5:] for r in reqs]

    async def test_trade_spot_lists_free_and_booked_dates(self):
        one, two = await self.book("p", "2027-01-01"), await self.book("q", "2027-01-07")
        dates = await trade_dates(self.conn, one, 4)
        self.assertEqual([(utc_date(t)[5:], m and m["request_id"]) for t, m in dates],
                         [("01-04", None), ("01-07", two), ("01-10", None), ("01-13", None)])
        self.time = day_start("2027-01-01") + 5  # the first mint is running now
        self.assertEqual(utc_date((await trade_dates(self.conn, two, 1))[0][0]), "2027-01-04")

    async def test_move_to_free_date_and_trade_booked_one(self):
        one, two = await self.book("p", "2027-01-01"), await self.book("q", "2027-01-19")
        self.assertEqual(await self.b.change_date(two, "2027-01-01", one, "c", "x"), [two, one])
        self.assertEqual(await self.starts(one, two), ["01-19", "01-01"])
        self.assertEqual(await self.b.change_date(two, "2027-01-04", None, "c", "x"), [two])
        self.assertEqual(await self.starts(one, two), ["01-19", "01-04"])
        self.assertTrue(await self.free("2027-01-01"))

    async def test_trade_is_refused_when_the_date_changed_hands(self):
        one, two = await self.book("p", "2027-01-01"), await self.book("q", "2027-01-04")
        for date, seen in (("2027-01-04", None), ("2027-01-04", 99), ("2027-01-07", two)):
            with self.assertRaisesRegex(BookingError, "changed while the form was open"):
                await self.b.change_date(one, date, seen, "c", "x")
        for date in ("2027-01-01", "2027-01-05"):  # its own date, and not a start day
            with self.assertRaises(BookingError):
                await self.b.change_date(one, date, None, "c", "x")
        self.time = day_start("2027-01-01") + 5  # due, not announced yet
        for req, date, seen in ((one, "2027-01-04", two), (two, "2027-01-01", one)):
            with self.assertRaises(BookingError):
                await self.b.change_date(req, date, seen, "c", "x")
        self.assertEqual(await self.starts(one, two), ["01-01", "01-04"])

    async def test_failed_write_is_rolled_back(self):
        req = await self.b.create("p", "1|2", "2027-01-01")
        with mock.patch("app.bookings.audit.log", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                await self.b.approve(req, "a")
        self.assertEqual((await self.b.get(req))["status"], "pending")
        self.assertEqual(await self.b.upcoming(), [])


class Scheduling(Base):
    async def test_back_to_back_messages(self):
        # Booked out of order, so ids do not follow dates.
        await self.book("late", "2027-01-04")
        await self.book("early", "2027-01-01")
        sent = []

        async def send(text):
            sent.append(text)

        s = Scheduler(self.path, send)
        for day in range(1, 11):
            self.time = day_start(f"2027-01-{day:02}") - 1
            await s._tick()  # nothing is sent early
            self.assertEqual(len(sent), min(day - 1, 6))
            self.time += 11
            await s._tick()
            await s._tick()  # nothing is sent twice
        early = "<@early> minting at 512|487. Mint ends 2 Jan 23:59 UTC."
        late = "<@late> minting at 512|487. Mint ends 5 Jan 23:59 UTC."
        self.assertEqual(sent, [
            early, early, "No one minting today. Next mint: <@late> at 512|487 on 4 Jan.",
            late, late, "No one minting today. Queue empty."])

    async def test_days_missed_while_offline_are_skipped(self):
        one, two = await self.book("p", "2027-01-01"), await self.book("q", "2027-01-04")
        send = mock.AsyncMock()
        self.time = day_start("2027-01-05") + 3600
        await Scheduler(self.path, send)._tick()
        send.assert_awaited_once_with("<@q> minting at 512|487. Mint ends 5 Jan 23:59 UTC.")
        self.assertEqual([(await self.b.get(r))["mint_status"] for r in (one, two)],
                         ["completed", "started"])

    async def test_no_day_off_message_while_someone_else_is_minting(self):
        await self.book("p", "2027-01-01")
        two = await self.book("q", "2027-01-04")
        send = mock.AsyncMock()
        s = Scheduler(self.path, send)
        self.time = day_start("2027-01-02") + 5
        await s._tick()
        await self.b.force_start(two, "council", "x")
        await s._tick()
        self.time = day_start("2027-01-03") + 5
        await s._tick()
        self.assertEqual([c.args[0][:12] for c in send.await_args_list],
                         ["<@p> minting", "<@q> minting", "<@q> minting"])

    async def test_mints_booked_before_the_daily_messages(self):
        await self.book("p", "2027-01-01")
        await self.book("q", "2027-01-04")
        await self.conn.executescript(
            "DROP TABLE events;"
            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "mint_id INTEGER NOT NULL REFERENCES mints(id) ON DELETE CASCADE, "
            "event_type TEXT NOT NULL "
            "CHECK (event_type IN ('mint_start','mint_end','cooldown_end')), "
            "due_at INTEGER NOT NULL, sent_at INTEGER, UNIQUE (mint_id, event_type));"
            "INSERT INTO events (mint_id, event_type, due_at) "
            "SELECT id, 'mint_start', starts_at FROM mints "
            "UNION ALL SELECT id, 'mint_end', mint_ends_at FROM mints "
            "UNION ALL SELECT id, 'cooldown_end', cooldown_ends_at FROM mints;"
            # The first mint was already announced by the old version.
            "UPDATE mints SET status='started' WHERE player_id='p';"
            "UPDATE events SET sent_at=1 WHERE mint_id=1 AND event_type='mint_start';")
        send = mock.AsyncMock()
        for day in range(1, 8):
            self.time = day_start(f"2027-01-{day:02}") + 5
            await Scheduler(self.path, send)._tick()
        self.assertEqual([c.args[0][:12] for c in send.await_args_list],
                         ["<@p> minting", "No one minti", "<@q> minting", "<@q> minting",
                          "No one minti"])

    async def test_expiry_after_the_date(self):
        req = await self.b.create("p", "1|2", "2027-01-01")
        expired = mock.AsyncMock()
        s = Scheduler(self.path, mock.AsyncMock(), on_expired=expired)
        self.time = day_start("2027-01-02") - 1
        await s._tick()
        expired.assert_not_called()
        self.time += 1
        await s._tick()
        expired.assert_awaited_once_with(req)


class Migration(unittest.IsolatedAsyncioTestCase):
    async def test_old_database_keeps_its_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(pathlib.Path(tmp) / "old.db")
            old = sqlite3.connect(path)
            old.executescript(
                "CREATE TABLE requests (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "player_id TEXT NOT NULL, coords TEXT NOT NULL, requested_date TEXT NOT NULL, "
                "horizon_at INTEGER NOT NULL, requested_at INTEGER NOT NULL, "
                "approved_at INTEGER, approved_by TEXT, denied_at INTEGER, denied_by TEXT, "
                "denied_reason TEXT, cancelled_at INTEGER, cancelled_by TEXT, "
                "expired_at INTEGER, status TEXT NOT NULL DEFAULT 'pending');"
                "INSERT INTO requests (player_id, coords, requested_date, horizon_at, "
                "requested_at) VALUES ('p','1|2','2027-01-01',0,0);")
            old.close()
            for _ in range(2):  # the second connect must be a no-op
                conn = await db.connect(path)
                self.assertEqual([r["id"] for r in await Bookings(conn).cards_to_post(7)], [1])
                await conn.close()


class Text(unittest.TestCase):
    def test_format(self):
        self.assertEqual(fmt(day_start("2027-01-01")), "1 Jan 00:00 UTC")
        self.assertEqual(fmt_day(day_start("2027-01-01")), "Fri 1 Jan")
        self.assertEqual(fmt_end(day_start("2027-01-03")), "2 Jan 23:59 UTC")

    def test_coords(self):
        for text in ("512|487", " 512 / 487 ", "(512|487)", "512,487"):
            self.assertEqual(clean_coords(text), "512|487")
        for text in ("", "512", "5120|1", "`x`|1", "@everyone"):
            with self.assertRaises(BookingError):
                clean_coords(text)


if __name__ == "__main__":
    unittest.main()
