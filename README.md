# mintbot — Tribal Wars 1 Minting Bot

Discord bot that schedules mints with a strict 48h mint + 24h cooldown = 72h between starts rule, persistent FIFO queue, council overrides, and restart-safe notifications.

## How it works
Everything happens in Discord.

1. **Panel.** Council runs `/mint_setup` once. It posts a panel with three buttons: Request Mint, My Request (see or cancel it) and Schedule.
2. **Request.** Request Mint opens a form with start date, coords and an optional note. Only free dates are listed, and the next free one is filled in.
3. **Review.** The request appears in the review channel with Approve, Deny and Player History buttons. Deny asks for a reason.
4. **Result.** The player gets a DM and the review message turns green or red. If their DMs are closed, the review message says so.

Replies to buttons are only visible to the person who clicked. Replies to slash commands are visible to everyone, except `/mint_setup` and `/mint_image`.

The slash commands follow the same rules: `/mint_request`, `/mint_cancel`, `/mint_status`, `/mint_queue`, `/mint_history`, and for council `/mint_image`, `/mint_approve`, `/mint_deny` and `/mint_override_*`.

## Rules
- A cycle is three days, starting at 00:00 UTC: mint on days 1 and 2 (ends day 2 at 23:59), day off on day 3. The next mint can start on day 4.
- Booking: player supplies coords and any UTC date >= today, picked from the list or typed as day and month (1 Jan or 1/1). Any date works as long as its 72h does not overlap another mint. Booking today counts from 00:00 today.
- Overlap -> rejected at request time with the next free date after the requested one.
- One active request per player (pending/approved/scheduled/started blocks new requests).
- A pending request does not hold its date. The first one approved gets it; the form marks dates that overlap a pending request and does not fill them in.
- The first council decision on a request wins.
- FIFO by approved_at.
- Cancellation: unstarted only. Frees the slot. No auto-promotion.
- Reorder swaps players between the already booked dates.
- Started mint is immutable.
- requested_date is never rewritten; assigned starts_at lives on the mints row.
- Mint announcements go to the mint channel; approvals and denials go to the player by DM. T-24h reminder is merged into the previous mint's end message. Ping on start only.
- Council = Discord role Council or role mods. Resolved by name at startup; abort if either is missing.
- All timestamps UTC, displayed as 1 Jan 00:00 UTC (no year). End times are shown as 23:59.

## Setup
1. Create Discord bot + roles Council and mods.
2. Put DISCORD_TOKEN and MINT_CHANNEL_ID in .env alongside docker-compose.yml.
3. mkdir -p data
4. docker compose up -d --build
5. docker compose logs -f
6. In Discord, as Council or mods: `/mint_setup panel_channel:#mint review_channel:#council-reviews`. Add `ping_role` to ping a role on each new request. Run it again to change channels.

The bot needs View Channel, Send Messages and Embed Links in both channels. Until `/mint_setup` has been run, reviews go to the mint channel.

## Village links
Set `WORLD_HOST` in `.env` to your world, e.g. `WORLD_HOST=en123.tribalwars.net`. Coords in announcements, DMs, review messages and the schedule then link to the village in the game. The bot reads the world's public map file about once an hour, so a brand new village can show as plain coords for a while.

## Forum picture
The bot can draw the schedule as a picture and keep it up to date on a web server. The forum post links to one fixed address, so the post never needs editing.

1. Add to `.env`:
   ```
   FTP_HOST=ftp.example.com
   FTP_USER=mintbot
   FTP_PASSWORD='your password'
   FTP_PATH=public_html/mint-x7k2p9.png
   IMAGE_URL=https://example.com/mint-x7k2p9.png
   ```
   `FTP_PATH` is where the file goes, seen from the folder the FTP user starts in (just the file name if it only has that folder) and `IMAGE_URL` is the same file on the web. Keep the single quotes around the password. Use an FTP account that can only reach that folder.
2. Rebuild, then run `/mint_image` in Discord. It uploads the picture and replies with the `[img]` code for the forum, or with the error if it failed.

- **Anyone with the link can see the picture**, including player names and coords. Pick a file name nobody can guess.
- The picture is uploaded within `POLL_SECONDS` (30s) of a change, and once a day.
- The connection is encrypted. If the certificate is rejected, set `FTP_HOST` to the server name your host gives you instead of your own domain. `FTP_TLS=false` turns encryption off, which sends the password in plain text.
- **Turn caching off for the folder**, or the link can keep showing an old picture for days. On Apache or LiteSpeed hosting (also behind Cloudflare), put this in a `.htaccess` file next to the picture before you use the link:
  ```
  <IfModule mod_expires.c>
    ExpiresActive Off
  </IfModule>
  <IfModule mod_headers.c>
    Header unset Expires
    Header set Cache-Control "no-store, max-age=0"
  </IfModule>
  ```
  If the old picture was already cached, change the file name.

## Tests
`python -m unittest`

## Testing the 72h cycle
Set TEST_CLOCK_OFFSET_SECONDS (e.g. 259200 for +72h) and restart. Reset to 0 when done.
