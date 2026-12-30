"""SQLite access. WAL, synchronous=NORMAL, idempotent schema init."""
from __future__ import annotations

import pathlib

import aiosqlite

_SCHEMA_PATH = pathlib.Path(__file__).resolve().parent.parent / "schema.sql"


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
    await conn.commit()