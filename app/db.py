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