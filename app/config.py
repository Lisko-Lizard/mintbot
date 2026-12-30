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
    extra_approver_role_ids: set[int]
    world_host: str | None
    ftp_host: str | None
    ftp_port: int
    ftp_user: str | None
    ftp_password: str | None
    ftp_path: str | None
    ftp_tls: bool
    image_url: str | None

    @staticmethod
    def load() -> "Config":
        raw = os.getenv("EXTRA_APPROVER_ROLE_IDS", "1587854236740485272")
        extra = {int(x) for x in raw.split(",") if x.strip()}
        return Config(
            discord_token=_req("DISCORD_TOKEN"),
            mint_channel_id=int(_req("MINT_CHANNEL_ID")),
            db_path=os.getenv("DB_PATH", "/app/data/mintbot.db"),
            council_role_name=os.getenv("COUNCIL_ROLE_NAME", "Council"),
            mods_role_name=os.getenv("MODS_ROLE_NAME", "mods"),
            poll_seconds=int(os.getenv("POLL_SECONDS", "30")),
            extra_approver_role_ids=extra,
            world_host=(os.getenv("WORLD_HOST") or "").strip() or None,
            ftp_host=(os.getenv("FTP_HOST") or "").strip() or None,
            ftp_port=int(os.getenv("FTP_PORT", "21") or "21"),
            ftp_user=(os.getenv("FTP_USER") or "").strip() or None,
            ftp_password=os.getenv("FTP_PASSWORD") or None,
            ftp_path=(os.getenv("FTP_PATH") or "").strip() or None,
            ftp_tls=(os.getenv("FTP_TLS", "true").strip().lower() in ("1", "true", "yes")),
            image_url=(os.getenv("IMAGE_URL") or "").strip() or None,
        )