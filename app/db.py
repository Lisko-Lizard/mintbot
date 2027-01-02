"""SQLite access. WAL, synchronous=NORMAL, idempotent schema init."""
from __future__ import annotations

import pathlib

import aiosqlite

_SCHEMA_PATH = pathlib.Path(__file__).resolve().parent.parent / "schema.sql"
_ADDED_REQUEST_COLUMNS = {
    "note": "TEXT",
    "review_channel_id": "TEXT",
    "review_message_id": "TEXT",
    "dm_failed": "INTEGER NOT NULL DEFAULT 0",
}

# SQLite can't change a CHECK, so the table is rebuilt with the new event type.
_ADD_DAY2_EVENTS = """
BEGIN IMMEDIATE;
CREATE TABLE new_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mint_id     INTEGER NOT NULL REFERENCES mints(id) ON DELETE CASCADE,
    event_type  TEXT    NOT NULL
        CHECK (event_type IN ('mint_start','mint_day2','mint_end','cooldown_end')),
    due_at      INTEGER NOT NULL,
    sent_at     INTEGER,
    UNIQUE (mint_id, event_type)
);
INSERT INTO new_events (id, mint_id, event_type, due_at, sent_at)
    SELECT id, mint_id, event_type, due_at, sent_at FROM events
    WHERE event_type != 'cooldown_end' OR sent_at IS NOT NULL;
INSERT INTO new_events (mint_id, event_type, due_at)
    SELECT id, 'mint_day2', starts_at + 86400 FROM mints
    WHERE status IN ('scheduled','started');
DROP TABLE events;
ALTER TABLE new_events RENAME TO events;
CREATE INDEX idx_events_due ON events(sent_at, due_at);
COMMIT;
"""


async def connect(db_path: str) -> aiosqlite.Connection:
    pathlib.Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(db_path)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL;")
    await conn.execute("PRAGMA synchronous=NORMAL;")
    await conn.execute("PRAGMA foreign_keys=ON;")
    await init_schema(conn)
    await conn.commit()
    return conn


async def init_schema(conn: aiosqlite.Connection) -> None:
    sql = _SCHEMA_PATH.read_text(encoding="utf-8")
    await conn.executescript(sql)
    # Databases created before the review cards existed lack these columns.
    async with conn.execute("PRAGMA table_info(requests)") as cur:
        have = {r["name"] for r in await cur.fetchall()}
    for name, spec in _ADDED_REQUEST_COLUMNS.items():
        if name not in have:
            await conn.execute(f"ALTER TABLE requests ADD COLUMN {name} {spec}")
    await conn.commit()
    # Databases created before the daily messages have no event for day 2 of a mint.
    async with conn.execute("SELECT sql FROM sqlite_master WHERE name='events'") as cur:
        events_sql = (await cur.fetchone())["sql"]
    if "mint_day2" not in events_sql:
        await conn.executescript(_ADD_DAY2_EVENTS)
