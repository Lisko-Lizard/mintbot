"""Mint-channel announcement strings. UTC everywhere."""
from __future__ import annotations

from .clock import fmt, fmt_date, fmt_end


def mint_start(player_id: str, coords: str, starts_at: int,
               mint_ends_at: int, cooldown_ends_at: int) -> str:
    return (
        f"<@{player_id}> minting at {coords}. "
        f"Mint ends {fmt_end(mint_ends_at)}; day off until {fmt_end(cooldown_ends_at)}."
    )


def mint_end(player_id: str, coords: str, cooldown_ends_at: int,
             next_player_id: str | None = None,
             next_coords: str | None = None,
             next_starts_at: int | None = None) -> str:
    base = (
        f"Mint complete for <@{player_id}> at {coords}. "
        f"Day off until {fmt_end(cooldown_ends_at)}."
    )
    if next_player_id and next_starts_at:
        base += (
            f" Next mint: <@{next_player_id}> at {next_coords} "
            f"({fmt(next_starts_at)})."
        )
    else:
        base += " Queue empty."
    return base


def cancelled(player_id: str, coords: str, next_player_id: str | None = None,
              next_coords: str | None = None, next_starts_at: int | None = None) -> str:
    """For a mint that was already running, so its start was announced."""
    base = f"Council cancelled the running mint of <@{player_id}> at {coords}."
    if next_player_id and next_starts_at:
        return base + f" Next mint: <@{next_player_id}> at {next_coords} ({fmt(next_starts_at)})."
    return base + " Queue empty."


def cooldown_end(next_player_id: str | None = None,
                 next_coords: str | None = None,
                 next_starts_at: int | None = None) -> str:
    if next_player_id and next_starts_at:
        return (
            f"Day off is over. Next mint: <@{next_player_id}> at {next_coords} "
            f"at {fmt(next_starts_at)}."
        )
    return "Day off is over. Queue empty."


def expired(req_id: int, player_id: str, requested_date: str) -> str:
    return (
        f"Request {req_id} from <@{player_id}> for {fmt_date(requested_date)} expired "
        f"(not approved before its date passed)."
    )
