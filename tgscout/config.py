"""Settings: config.toml (non-secret, editable) + secrets.env (chmod 600).

Both live in ~/Library/Application Support/tgscout/ unless TGSCOUT_HOME says otherwise.
Sonarr/Radarr keys are read from the same file Home OS uses (~/stacks/homepage/.env).
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .youtube import Source

HOME = Path(os.environ.get("TGSCOUT_HOME", Path.home() / "Library/Application Support/tgscout"))

DEFAULT_TOML = """\
# Telegram Scout settings. Secrets go in secrets.env next to this file, not here.

# Who may use the bot is set in the [users] table (Telegram id -> Home OS profile), e.g.
#   [users]
#   "123456789" = "ori"
#   "987654321" = "shir"
# Find an id by messaging @userinfobot. allowed_users is the legacy list: every id in it acts as Ori only.
allowed_users = []

# The family group chat id (0 = none).
family_chat = 0

# Channel the bot announces new arrivals in (leave empty to stay quiet).
announce_chat = "@plexmedia11"

[paths]
media_root = "/Volumes/Media/plex"
incoming = "/Volumes/Media/plex/.tgscout-incoming"
shows = "shows"
movies = "movies"
kids_shows = "kids"
kids_movies = "kids-movies"
min_free_gb = 30

[homeos]
url = "http://10.100.102.113:3100"

[api]
host = "127.0.0.1"
port = 3110

[download]
concurrent = 2

[arr]
env_file = "~/stacks/homepage/.env"
sonarr_url = "http://127.0.0.1:8989"
radarr_url = "http://127.0.0.1:7878"

# YouTube channels for the kids library: only full episodes (title has the show name and
# "עונה N פרק M", 15–40 minutes) are downloaded, once a day.
# [[youtube]]
# url = "https://www.youtube.com/channel/<id>/videos"
# match = "מפרץ ההרפתקאות"
# show = "PAW Patrol (2013)"

# Channels to watch. Add with:  python -m tgscout channels add @name
# [[channels]]
# ref = "@somechannel"

# Who is who: Telegram user id = name Home OS knows them by.
# Keep this table last, so the keys above stay top-level when you uncomment it.
# [users]
# "195287821" = "ori"
"""


def _read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return out


@dataclass
class Settings:
    api_id: int
    api_hash: str
    bot_token: str
    api_token: str  # shared secret for the local HTTP API (Home OS sends it as Bearer)
    allowed_users: list[int]
    announce_chat: str
    media_root: Path
    incoming: Path
    dirs: dict[str, str]
    min_free_bytes: int
    api_host: str
    api_port: int
    concurrent: int
    sonarr: tuple[str, str]  # (url, key)
    radarr: tuple[str, str]
    tmdb_token: str = ""
    anthropic_key: str = ""
    channels: list[str] = field(default_factory=list)
    users: dict[int, str] = field(default_factory=dict)
    family_chat: int = 0
    homeos_url: str = "http://10.100.102.113:3100"
    youtube: list[Source] = field(default_factory=list)

    @property
    def session_path(self) -> Path:
        return HOME / "user"  # Telethon appends .session

    @property
    def db_path(self) -> Path:
        return HOME / "tgscout.db"

    def lib_dir(self, kind: str, kids: bool = False) -> Path:
        key = ("kids_" if kids else "") + ("shows" if kind == "episode" else "movies")
        return self.media_root / self.dirs[key]


def load() -> Settings:
    HOME.mkdir(parents=True, exist_ok=True)
    toml_path = HOME / "config.toml"
    if not toml_path.exists():
        toml_path.write_text(DEFAULT_TOML)
    cfg = tomllib.loads(toml_path.read_text())
    sec = _read_env(HOME / "secrets.env") | {k: v for k, v in os.environ.items() if k.startswith("TGSCOUT_")}
    allowed = [int(x) for x in cfg.get("allowed_users", [])]
    users = {int(k): str(v) for k, v in cfg.get("users", {}).items()}
    for uid in allowed:
        users.setdefault(uid, "ori")
    p, arr = cfg.get("paths", {}), cfg.get("arr", {})
    arr_env = _read_env(Path(arr.get("env_file", "~/stacks/homepage/.env")).expanduser())
    return Settings(
        api_id=int(sec.get("TGSCOUT_API_ID", "0") or 0),
        api_hash=sec.get("TGSCOUT_API_HASH", ""),
        bot_token=sec.get("TGSCOUT_BOT_TOKEN", ""),
        api_token=sec.get("TGSCOUT_API_TOKEN", ""),
        allowed_users=allowed,
        announce_chat=cfg.get("announce_chat", ""),
        media_root=Path(p.get("media_root", "/Volumes/Media/plex")),
        incoming=Path(p.get("incoming", "/Volumes/Media/plex/.tgscout-incoming")),
        dirs={k: p.get(k, d) for k, d in
              (("shows", "shows"), ("movies", "movies"), ("kids_shows", "kids"), ("kids_movies", "kids-movies"))},
        min_free_bytes=int(float(p.get("min_free_gb", 30)) * 1e9),
        api_host=cfg.get("api", {}).get("host", "127.0.0.1"),
        api_port=int(cfg.get("api", {}).get("port", 3110)),
        concurrent=int(cfg.get("download", {}).get("concurrent", 2)),
        sonarr=(arr.get("sonarr_url", "http://127.0.0.1:8989"), arr_env.get("HOMEPAGE_VAR_SONARR_KEY", "")),
        radarr=(arr.get("radarr_url", "http://127.0.0.1:7878"), arr_env.get("HOMEPAGE_VAR_RADARR_KEY", "")),
        tmdb_token=sec.get("TGSCOUT_TMDB_TOKEN") or _read_env(Path(arr.get("homeos_env", "~/monitoring_ui/server/local.env")).expanduser()).get("TMDB_API_KEY", ""),
        anthropic_key=sec.get("TGSCOUT_ANTHROPIC_API_KEY") or _read_env(Path(arr.get("homeos_env", "~/monitoring_ui/server/local.env")).expanduser()).get("ANTHROPIC_API_KEY", ""),
        users=users,
        family_chat=int(cfg.get("family_chat", 0) or 0),
        homeos_url=cfg.get("homeos", {}).get("url", "http://10.100.102.113:3100"),
        channels=[c["ref"] for c in cfg.get("channels", []) if c.get("ref")],
        youtube=[Source(y["url"], y["match"], y["show"], int(float(y.get("min_minutes", 15)) * 60),
                        int(float(y.get("max_minutes", 40)) * 60), tuple(y.get("extras", ())),
                        tuple(y.get("extras_skip", ()))) for y in cfg.get("youtube", [])],
    )
