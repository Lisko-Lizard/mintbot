# mintbot — Tribal Wars 1 Minting Bot

Discord bot that schedules mints with a strict 48h mint + 24h cooldown = 72h between starts rule, persistent FIFO queue, council overrides, and restart-safe notifications.

## Rules
- 48h mint, 24h cooldown, 72h between starts. Every cycle starts at 00:00 UTC.
- Booking: player supplies coords and any UTC date >= today, as day and month (1 Jan or 1/1). Any date works as long as its 72h does not overlap another mint. Booking today counts from 00:00 today.
- Overlap -> rejected at request time with the next free date after the requested one.
- One active request per player (pending/approved/scheduled/started blocks new requests).
- FIFO by approved_at.
- Cancellation: unstarted only. Frees the slot. No auto-promotion.
- Reorder swaps players between the already booked dates.
- Started mint is immutable.
- requested_date is never rewritten; assigned starts_at lives on the mints row.
- Notifications go to the mint channel only. T-24h reminder is merged into the previous mint's end message. Ping on start only.
- Council = Discord role Council or role mods. Resolved by name at startup; abort if either is missing.
- All timestamps UTC, displayed as 1 Jan 00:00 UTC (no year).

## Setup
1. Create Discord bot + roles Council and mods.
2. Put DISCORD_TOKEN and MINT_CHANNEL_ID in .env alongside docker-compose.yml.
3. mkdir -p data
4. docker compose up -d --build
5. docker compose logs -f

## Testing the 72h cycle
Set TEST_CLOCK_OFFSET_SECONDS (e.g. 259200 for +72h) and restart. Reset to 0 when done.