"""Append-only audit log writer. The caller commits."""
from __future__ import annotations

import json
from typing import Any

import aiosqlite

from .clock import now


async def log(
    conn: aiosqlite.Connection,
    *,
    actor_id: str,
    actor_type: str,
    action: str,
    target_id: int | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    await conn.execute(
        "INSERT INTO audit (ts, actor_id, actor_type, action, target_id, details) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            now(),
            actor_id,
            actor_type,
            action,
            target_id,
            json.dumps(details, sort_keys=True) if details is not None else None,
        ),
    )