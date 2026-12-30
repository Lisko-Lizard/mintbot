"""Environment configuration. Fails fast on missing required values."""
from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _req(name: str) -> str:
    v = os.getenv(name)
    if not v:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return v


@dataclass(frozen=True)
class Config:
    discord_token: str
    mint_channel_id: int
    db_path: str
    council_role_name: str
    mods_role_name: str
    poll_seconds: int

    @staticmethod
    def load() -> "Config":
        return Config(
            discord_token=_req("DISCORD_TOKEN"),
            mint_channel_id=int(_req("MINT_CHANNEL_ID")),
            db_path=os.getenv("DB_PATH", "/app/data/mintbot.db"),
            council_role_name=os.getenv("COUNCIL_ROLE_NAME", "Council"),
            mods_role_name=os.getenv("MODS_ROLE_NAME", "mods"),
            poll_seconds=int(os.getenv("POLL_SECONDS", "30")),
        )