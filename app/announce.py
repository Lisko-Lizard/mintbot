"""Notification channel messages. UTC everywhere."""
from __future__ import annotations

from .clock import fmt_date, fmt_end, utc_date


def minting(player_id: str, coords: str, mint_ends_at: int) -> str:
    """Posted at 00:00 on both days of a mint."""
    return f"<@{player_id}> minting at {coords}. Mint ends {fmt_end(mint_ends_at)}."


def day_off(next_player_id: str | None = None, next_coords: str | None = None,
            next_starts_at: int | None = None) -> str:
    """Posted at 00:00 on the day after a mint."""
    return "No one minting today." + _next_mint(next_player_id, next_coords, next_starts_at)


def cancelled(player_id: str, coords: str, next_player_id: str | None = None,
              next_coords: str | None = None, next_starts_at: int | None = None) -> str:
    """For a mint that was already running, so its start was announced."""
    return (f"Council cancelled the running mint of <@{player_id}> at {coords}."
            + _next_mint(next_player_id, next_coords, next_starts_at))


def _next_mint(player_id: str | None, coords: str | None, starts_at: int | None) -> str:
    if player_id and starts_at:
        return f" Next mint: <@{player_id}> at {coords} on {fmt_date(utc_date(starts_at))}."
    return " Queue empty."


def expired(req_id: int, player_id: str, requested_date: str) -> str:
    return (
        f"Request {req_id} from <@{player_id}> for {fmt_date(requested_date)} expired "
        f"(not approved before its date passed)."
    )
