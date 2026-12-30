"""Mint-channel announcement strings. UTC everywhere."""
from __future__ import annotations

from .clock import fmt, fmt_date


def mint_start(player_id: str, coords: str, starts_at: int,
               mint_ends_at: int, cooldown_ends_at: int) -> str:
    return (
        f"<@{player_id}> minting at {coords}. "
        f"48h mint; cooldown until {fmt(cooldown_ends_at)}."
    )


def mint_end(player_id: str, coords: str, cooldown_ends_at: int,
             next_player_id: str | None = None,
             next_coords: str | None = None,
             next_starts_at: int | None = None) -> str:
    base = (
        f"Mint complete for <@{player_id}> at {coords}. "
        f"Cooldown active until {fmt(cooldown_ends_at)}."
    )
    if next_player_id and next_starts_at:
        base += (
            f" Next mint: <@{next_player_id}> at {next_coords} "
            f"({fmt(next_starts_at)})."
        )
    else:
        base += " Queue empty."
    return base


def cooldown_end(next_player_id: str | None = None,
                 next_coords: str | None = None,
                 next_starts_at: int | None = None) -> str:
    if next_player_id and next_starts_at:
        return (
            f"Cooldown ended. Next mint: <@{next_player_id}> at {next_coords} "
            f"at {fmt(next_starts_at)}."
        )
    return "Cooldown ended. Queue empty."


def denied(req_id: int, player_id: str, reason: str) -> str:
    return f"Request {req_id} from <@{player_id}> denied: {reason}"


def expired(req_id: int, player_id: str, requested_date: str) -> str:
    return (
        f"Request {req_id} from <@{player_id}> for {fmt_date(requested_date)} expired "
        f"(not approved before its date passed)."
    )