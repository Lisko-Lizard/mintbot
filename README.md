# mintbot — Tribal Wars 1 Minting Bot

Discord bot that schedules mints with a strict 48h mint + 24h cooldown = 72h between starts rule, persistent FIFO queue, council overrides, and restart-safe notifications.

## How it works
Everything happens in Discord.

1. **Panel.** Council runs `/mint_setup` once to choose the channels. It posts a panel in the request channel with three buttons: Request Mint, My Request (see or cancel it) and Schedule.
2. **Request.** Request Mint opens a form with start date, coords and an optional note. Only free dates are listed, and the next free one is filled in.
3. **Review.** The request appears in the review channel with Approve, Deny and Player History buttons. Deny asks for a reason.
4. **Result.** The player gets a DM and the review message turns green or red. If their DMs are closed, the review message says so.

On an approved request, council gets buttons to cancel it, change coords, trade spot or start it now. Trade Spot lists the start days and who has booked them: picking a free one moves the mint, picking a booked one makes the two players trade dates. A running mint can still be cancelled by council. Each asks for a reason, which the player gets by DM.

The bot remembers its messages (in `data/mintbot.db`). After a restart it updates the same panel and reviews and posts no new ones.

Replies are only visible to the person who clicked. There are two slash commands, both for council: `/mint_setup` and `/mint_image`.

## Rules
- A cycle is three days, starting at 00:00 UTC: mint on days 1 and 2 (ends day 2 at 23:59), day off on day 3. The next mint can start on day 4.
- Mints only start every third day, counted from 1 Jan 2027: 1, 4, 7, 10 Jan and so on (`FIRST_START` in `app/slots.py`). A player picks from the next 25 free start days. Today can be booked if it is a start day; it counts from 00:00.
- Start Now is the one exception: it starts a mint today, whatever day it is. Start days it overlaps are skipped; the rest stay the same.
- Overlap -> rejected at request time with the next free date after the requested one.
- One active request per player (pending/approved/scheduled/started blocks new requests).
- A pending request does not hold its date. The first one approved gets it; the form marks dates that overlap a pending request and does not fill them in.
- The first council decision on a request wins.
- FIFO by approved_at.
- Cancellation: players can cancel until their mint starts, council until it ends. Frees the slot. No auto-promotion. Cancelling a running mint is announced in the notification channel.
- Trade Spot moves a mint to a free start day, or trades dates with the player who has it. Mints that have started can't be traded.
- A started mint can only be cancelled, by council. Its date and coords can no longer change.
- requested_date is never rewritten; assigned starts_at lives on the mints row.
- The notification channel gets one message at 00:00 UTC on each day of a cycle: who is minting on days 1 and 2, and "No one minting today" with the next mint on day 3. Nothing is posted on days nobody has booked. After downtime, days that are over are skipped. Approvals and denials go to the player by DM.
- Council = anyone with a role that has "council" in its name, or a role named mod or mods. One of them is enough. More roles can be allowed by id in `EXTRA_APPROVER_ROLE_IDS` (comma-separated).
- All timestamps UTC, displayed as 1 Jan 00:00 UTC (no year). End times are shown as 23:59.

## Setup
1. Create Discord bot + a Council role (or mods).
2. Put DISCORD_TOKEN and MINT_CHANNEL_ID in .env alongside docker-compose.yml.
3. mkdir -p data
4. docker compose up -d --build
5. docker compose logs -f
6. In Discord, as Council or mods, choose three different channels:
   `/mint_setup request_channel:#mint-requests review_channel:#mint-council notification_channel:#mint-news`

| Channel | What is posted there |
|---|---|
| Request | Only the panel with the Request Mint button |
| Review | New requests with Approve and Deny; keep it private to council |
| Notification | The daily message, a cancelled running mint, an expired request |

Add `ping_role` to ping a role on each new request. Run `/mint_setup` again to change channels; waiting reviews move along, and the panel is kept if its channel stays the same. Requests made before setup are saved and posted for review once it has been run. Until then notifications go to `MINT_CHANNEL_ID`.

The bot needs View Channel, Send Messages and Embed Links in all three. To keep the request channel clean, take away Send Messages from `@everyone` there; the buttons still work.

## Importing an existing list
Run `/mint_setup` first. Then council sends the bot a **direct message**:

```
!mintimport
1/1 aditin98 394|368
4/1 <@123456789012345678> 513|255
25/1 Jdog. -
```

One mint per line: start date (day/month), player, coords, or `-` if there are no coords yet. The player is a Discord username, display name, server nickname or user ID, and must be in the server.

The bot answers with what it will book, or with every line that needs fixing. Nothing is booked until you click **Import**, and then it books all of them or none. Mints that are over or already booked are skipped, so the list can be sent again. Players get no DM about it. Each mint gets a message in the review channel, where council can change it.

In a server channel, mention the bot first (`@mintbot !mintimport ...`): Discord only shows bots the text of direct messages and mentions.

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
