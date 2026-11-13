# Telegram Scout

Watches your Telegram channels for shows and movies (Hebrew and English), builds a catalog,
auto-downloads the shows you follow straight into Plex's layout, and gives Home OS an API.
The bot is a whitelisted remote: send it a t.me link or forward a video, and tap Download or Follow.

## Setup (once)

```sh
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m tgscout login                # your Telegram account: phone, code, 2FA
.venv/bin/python -m tgscout channels list        # channels you're in
.venv/bin/python -m tgscout channels add @name   # watch one
.venv/bin/python -m tgscout dryrun --limit 40    # parse + match report, downloads nothing
```

Settings live in `~/Library/Application Support/tgscout/`:
- `config.toml`: allowed bot users, announce channel, library paths, API port
- `secrets.env` (chmod 600): `TGSCOUT_API_ID`, `TGSCOUT_API_HASH`, `TGSCOUT_BOT_TOKEN`, `TGSCOUT_API_TOKEN`
- `user.session`: your Telegram login. **Never commit or bake it into an image.**

## Run

`deploy/local.movieserver.tgscout.plist` → `~/Library/LaunchAgents/`, `launchctl load` it. Logs: `~/Library/Logs/tgscout.log`.

## Files land as

- `shows/<Name>/Season 02/<Name> - S02E05.mkv` (existing folders are reused, e.g. `shows/Fauda`)
- `movies/<Name> (2023)/<Name> (2023).mkv`, with `kids/` and `kids-movies/` for titles marked kids

Downloads go to `.tgscout-incoming/` on the same drive and are renamed into place when complete,
so Plex never sees half a file. Interrupted downloads resume.

## API (127.0.0.1:3110, `Authorization: Bearer $TGSCOUT_API_TOKEN`)

`GET /health` · `GET /new?days=7` · `GET /search?q=` · `GET /catalog?title=` · `GET /titles` ·
`POST /titles/{key} {follow,kids}` · `GET /unmatched` · `POST /alias` · `POST /download {item_id}` ·
`GET /jobs` · `POST /jobs/{id}/cancel|retry` · `GET|POST /channels` · `GET /events` (SSE)

## Tests

`.venv/bin/python -m pytest`

## Chat (Claude)

Write to the bot in Hebrew or English ("what's missing from The Chef?", "get me season 3", "what came out tonight?").
Claude (claude-opus-5-5, low effort, prompt-cached) looks things up with read-only tools and answers in text; to act it
posts the usual cards (Download / Follow / queue buttons) and you tap. It never downloads or changes anything itself.
Uses `ANTHROPIC_API_KEY` from Home OS's `server/local.env` (or `TGSCOUT_ANTHROPIC_API_KEY` in secrets.env).
`/reset` starts a new conversation; one also starts after 45 minutes idle.
