"""Environment configuration. Fails fast on missing required values."""
from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

from .board import BoardConfig
from .villages import check_world_host

load_dotenv()


def _req(name: str) -> str:
    v = os.getenv(name)
    if not v:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return v


def _board() -> BoardConfig | None:
    """The forum picture is on when FTP_HOST is set."""
    host = os.getenv("FTP_HOST")
    if not host:
        return None
    path = _req("FTP_PATH")
    if path.endswith("/"):
        raise RuntimeError("FTP_PATH must name a file, e.g. public_html/mint.png")
    return BoardConfig(
        host=host,
        port=int(os.getenv("FTP_PORT") or "21"),
        user=_req("FTP_USER"),
        password=_req("FTP_PASSWORD"),
        path=path,
        tls=(os.getenv("FTP_TLS") or "true").lower() not in ("false", "0", "no"),
        url=_req("IMAGE_URL"),
    )


@dataclass(frozen=True)
class Config:
    discord_token: str
    mint_channel_id: int
    db_path: str
    council_role_name: str
    mods_role_name: str
    poll_seconds: int
    extra_approver_role_ids: frozenset[int]
    board: BoardConfig | None  # None: no forum picture
    world_host: str | None     # None: coords are not links

    @staticmethod
    def load() -> "Config":
        return Config(
            discord_token=_req("DISCORD_TOKEN"),
            mint_channel_id=int(_req("MINT_CHANNEL_ID")),
            db_path=os.getenv("DB_PATH", "/app/data/mintbot.db"),
            council_role_name=os.getenv("COUNCIL_ROLE_NAME", "Council"),
            mods_role_name=os.getenv("MODS_ROLE_NAME", "mods"),
            poll_seconds=int(os.getenv("POLL_SECONDS", "30")),
            extra_approver_role_ids=frozenset(
                int(i) for i in os.getenv("EXTRA_APPROVER_ROLE_IDS",
                                          "1587854236740485272").split(",") if i.strip()),
            board=_board(),
            world_host=check_world_host(os.environ["WORLD_HOST"])
            if os.getenv("WORLD_HOST") else None,
        )