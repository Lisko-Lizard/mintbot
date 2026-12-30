"""Run with: python -m unittest"""
from types import SimpleNamespace
from unittest import mock

from app.board import load_rows
from app.bookings import NO_COORDS, BookingError, ImportRow
from app.clock import day_start, utc_date
from app.importer import Entry, match_players, parse, preview_embed
from app.scheduler import Scheduler
from tests.test_bookings import Base

# The list from the forum on 30 Dec 2026.
LIST = """
1/1 aditin98 394|368
4/1 r33d 513|255
7/1 pierrelesax 352|342
10/1 Henu 454|322
13/1 AK-11 398|352
16/1 swb04073 362|360
19/1 Twinksmith 682|346
22/1 Phyxius 474|312
25/1 T*T*G army of 2 -
28/1 Jdog. -
31/1 izola -
3/2 Baldwin VIII -
6/2 Mixamatosis 456|317
18/2 SuperBad69 321|355
"""


def row(date, player="1", coords="1|2"):
    return ImportRow(day_start(date), player, coords, f"name{player}")


def person(i, name, global_name=None, nick=None):
    return SimpleNamespace(id=i, name=name, global_name=global_name, nick=nick,
                           display_name=nick or global_name or name)


class Guild:
    """Finds members like Discord does: by the start of any of their names."""

    def __init__(self, *members):
        self.members = members

    async def query_members(self, query=None, *, limit=5, user_ids=None):
        if user_ids:
            return [m for m in self.members if m.id in user_ids]
        return [m for m in self.members if any(
            n and n.lower().startswith(query.lower())
            for n in (m.name, m.global_name, m.nick))][:limit]


class Parsing(Base):
    async def test_the_real_list(self):
        entries, problems = parse(LIST)
        self.assertEqual(problems, [])
        self.assertEqual(len(entries), 14)
        self.assertEqual(entries[0], Entry("1/1 aditin98 394|368", day_start("2027-01-01"),
                                           "aditin98", "394|368"))
        self.assertEqual((entries[8].who, entries[8].coords), ("T*T*G army of 2", NO_COORDS))
        self.assertEqual(utc_date(entries[-1].start), "2027-02-18")

    async def test_other_ways_to_write_a_line(self):
        entries, problems = parse("```\n1/1-2/1\tr33d  (513 | 255)\n04/01 <@123> 1|2\n```")
        self.assertEqual(problems, [])
        self.assertEqual([(utc_date(e.start), e.who, e.coords) for e in entries],
                         [("2027-01-01", "r33d", "513|255"), ("2027-01-04", "<@123>", "1|2")])

    async def test_bad_lines_are_reported(self):
        entries, problems = parse("hello\n31/2 bob 1|2\n4/1 bob\n9/2 -\n7/1 bob 1|2")
        self.assertEqual(len(entries), 1)
        self.assertEqual(len(problems), 4)

    async def test_the_year_is_the_nearest_one(self):
        self.time = day_start("2027-01-02")
        entries, _ = parse("29/12 a 1|2\n1/1 b 1|2\n3/2 c 1|2")
        self.assertEqual([utc_date(e.start) for e in entries],
                         ["2026-12-29", "2027-01-01", "2027-02-03"])


class Matching(Base):
    async def match(self, who, *members):
        rows, problems = await match_players(Guild(*members), [Entry("line", 0, who, "1|2")])
        return rows[0].player_id if rows else problems[0]

    async def test_by_any_name_mention_or_id(self):
        big = 123456789012345678
        p = person(big, "bald8", "Baldwin VIII", "King Baldwin")
        for who in ("BALD8", "@bald8", "baldwin viii", "King Baldwin", f"<@{big}>", str(big)):
            self.assertEqual(await self.match(who, p, person(2, "bald88")), str(big), who)

    async def test_no_match_suggests_and_never_guesses(self):
        text = await self.match("aditin98", person(1, "aditin9"), person(2, "bob"))
        self.assertIn("nobody", text)
        self.assertIn("`aditin9`", text)
        self.assertNotIn("bob", text)

    async def test_two_people_with_the_name(self):
        text = await self.match("Henu", person(11, "henu"), person(12, "other", "Henu"))
        self.assertIn("`11`", text)
        self.assertIn("`12`", text)

    async def test_unknown_id_and_no_answer(self):
        self.assertIn("ID", await self.match("<@5>", person(1, "a")))
        g = Guild()
        g.query_members = mock.AsyncMock(side_effect=TimeoutError)
        _, problems = await match_players(g, [Entry("line", 0, "bob", "1|2")])
        self.assertIn("try again", problems[0])


class Importing(Base):
    async def test_real_list_books_every_date_once(self):
        entries, _ = parse(LIST)
        rows = [ImportRow(e.start, str(i), e.coords, e.who) for i, e in enumerate(entries, 1)]
        changed = self.b.on_change = mock.Mock()
        ids = await self.b.import_mints(rows, "council")
        changed.assert_called_once()
        self.assertEqual(len(ids), 14)
        self.assertEqual([(m["starts_at"], m["coords"]) for m in await self.b.upcoming()],
                         [(e.start, e.coords) for e in entries])
        for day in ("2027-02-09", "2027-02-12", "2027-02-15"):
            self.assertTrue(await self.free(day))
        # Sent again, or Import clicked twice: nothing is booked twice.
        self.assertEqual(await self.b.import_mints(rows, "council"), [])
        self.assertEqual(len((await self.b.plan_import(rows)).skipped), 14)
        # Council can manage them like any other mint.
        self.assertEqual(len(await self.b.cards_to_post(7)), 14)
        await self.b.change_coords(ids[8], "5|6", "council", "found it")
        await self.b.cancel_mint(ids[1], "council", "x")
        self.assertTrue(await self.free("2027-01-04"))

    async def test_problems(self):
        await self.book("7", "2027-01-10")
        await self.b.create("8", "1|2", "2027-01-31")
        for rows, text in (
                ([row("2027-01-01"), row("2027-01-01", "2")], "date is in the list twice"),
                ([row("2027-01-01"), row("2027-01-04")], "player is in the list twice"),
                ([row("2027-01-02")], "every third day"),
                ([row("2027-01-10")], "overlaps the mint of <@7>"),
                ([row("2027-01-13", "7")], "already has request #1 for Sun 10 Jan"),
                ([row("2027-01-31", "8")], "already has request #2")):
            plan = await self.b.plan_import(rows)
            self.assertRegex(plan.problems[0], text)
            with self.assertRaises(BookingError):
                await self.b.import_mints(rows + [row("2027-02-18", "99")], "council")
        self.assertEqual(len(await self.b.upcoming()), 1)  # all or nothing

    async def test_list_sent_while_a_mint_is_running(self):
        self.time = day_start("2027-01-05") + 3600
        rows = [row("2027-01-01"), row("2027-01-04", "2"), row("2027-01-07", "3")]
        self.assertIn("needs coords", (await self.b.plan_import(
            [row("2027-01-04", "2", NO_COORDS)])).problems[0])
        plan = await self.b.plan_import(rows)
        self.assertEqual((len(plan.new), len(plan.skipped)), (2, 1))
        await self.b.import_mints(rows, "council")
        sent = mock.AsyncMock()
        await Scheduler(self.path, sent)._tick()
        self.assertIn("<@2> minting", sent.await_args.args[0])
        self.assertEqual(sent.await_count, 1)
        self.assertEqual(len(await load_rows(self.conn)), 2)

    async def test_preview(self):
        rows = [row("2027-01-01"), row("2027-01-04", "2", NO_COORDS)]
        plan = await self.b.plan_import(rows)
        e = preview_embed(plan, [])
        self.assertIn("Import 2", e.title)
        self.assertIn("**Mon 4 Jan** <@2>", e.description)
        e = preview_embed(plan, ["x" * 90] * 100)
        self.assertIn("Nothing can be booked", e.title)
        self.assertLessEqual(len(e.description), 4096)
