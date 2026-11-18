"""SQLite catalog: channels, every media post seen, canonical titles, download jobs."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
  id INTEGER PRIMARY KEY,            -- Telegram peer id (-100…)
  ref TEXT NOT NULL,                 -- @username or invite link as the user gave it
  title TEXT, enabled INTEGER NOT NULL DEFAULT 1,
  last_msg_id INTEGER NOT NULL DEFAULT 0, added_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  channel_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, posted_at INTEGER NOT NULL,
  file_name TEXT, size INTEGER, mime TEXT, duration INTEGER, caption TEXT,
  kind TEXT NOT NULL,                -- episode | movie
  raw_title TEXT, title_key TEXT,    -- title_key NULL = unmatched
  season INTEGER, episode INTEGER, episode_end INTEGER, year INTEGER,
  quality TEXT, source TEXT, part INTEGER, part_total INTEGER, subs_he INTEGER, dubbed INTEGER,
  status TEXT NOT NULL DEFAULT 'new', -- new | queued | downloaded | ignored
  UNIQUE (channel_id, msg_id)
);
CREATE INDEX IF NOT EXISTS items_title ON items (title_key, season, episode);
CREATE INDEX IF NOT EXISTS items_posted ON items (posted_at);
CREATE TABLE IF NOT EXISTS titles (
  title_key TEXT PRIMARY KEY,
  kind TEXT NOT NULL,                -- show | movie
  name TEXT NOT NULL,                -- folder / display name
  name_alt TEXT,                     -- the other-language name if known
  year INTEGER, tvdb_id INTEGER, tmdb_id INTEGER, poster TEXT,
  folder TEXT,                       -- existing Plex folder, relative to media_root
  follow INTEGER NOT NULL DEFAULT 0, kids INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS aliases (alias_key TEXT PRIMARY KEY, title_key TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id INTEGER NOT NULL, dest TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'queued', -- queued | running | done | failed | cancelled | paused
  bytes INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0,
  error TEXT, reason TEXT,           -- reason: manual | follow | gap
  requested_by TEXT,
  created_at INTEGER NOT NULL, started_at INTEGER, finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs (state);
-- episodes deleted on purpose in Home OS: following never downloads them again (until restored there)
CREATE TABLE IF NOT EXISTS skips (title_key TEXT NOT NULL, season INTEGER NOT NULL, episode INTEGER NOT NULL,
  PRIMARY KEY (title_key, season, episode));
"""


class Catalog:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(channels)")}
        if "search" not in cols:  # channels included when searching; watched ones are, to start with
            self.db.execute("ALTER TABLE channels ADD COLUMN search INTEGER NOT NULL DEFAULT 0")
            self.db.execute("UPDATE channels SET search=1 WHERE enabled=1")
        self.db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if "follow_seasons" not in {r["name"] for r in self.db.execute("PRAGMA table_info(titles)")}:
            # NULL = every season; "3" or "2,3" = only those seasons download by themselves
            self.db.execute("ALTER TABLE titles ADD COLUMN follow_seasons TEXT")

    def setting(self, key: str, default: str) -> str:
        r = self.one("SELECT value FROM settings WHERE key=?", key)
        return r["value"] if r else default

    def put_setting(self, key: str, value: str) -> None:
        self.x("INSERT OR REPLACE INTO settings VALUES (?,?)", key, value)

    def q(self, sql: str, *args) -> list[dict]:
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        r = self.db.execute(sql, args).fetchone()
        return dict(r) if r else None

    def x(self, sql: str, *args) -> int:
        """INSERT: the new row id. Anything else: rows changed. (lastrowid keeps the last INSERT's id after an
        UPDATE, so `lastrowid or rowcount` made a job claim look failed whenever another job had been added since.)"""
        cur = self.db.execute(sql, args)
        return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount

    # --- channels
    def upsert_channel(self, cid: int, ref: str, title: str) -> None:
        self.x("""INSERT INTO channels (id, ref, title, added_at) VALUES (?,?,?,?)
                  ON CONFLICT(id) DO UPDATE SET ref=excluded.ref, title=excluded.title""",
               cid, ref, title, int(time.time()))

    def channels(self, enabled_only=True) -> list[dict]:
        return self.q("SELECT * FROM channels" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY title")

    def set_last(self, cid: int, msg_id: int) -> None:
        self.x("UPDATE channels SET last_msg_id=MAX(last_msg_id, ?) WHERE id=?", msg_id, cid)

    # --- items
    def add_item(self, it: dict) -> int | None:
        cols = ",".join(it)
        try:
            return self.x(f"INSERT INTO items ({cols}) VALUES ({','.join('?' * len(it))})", *it.values())
        except sqlite3.IntegrityError:
            return None  # already seen

    def item(self, item_id: int) -> dict | None:
        return self.one("SELECT * FROM items WHERE id=?", item_id)

    # --- titles
    def title(self, key: str) -> dict | None:
        return self.one("SELECT * FROM titles WHERE title_key=?", key)

    def resolve_alias(self, key: str) -> str | None:
        r = self.one("SELECT title_key FROM aliases WHERE alias_key=?", key)
        return r["title_key"] if r else None

    def put_alias(self, alias_key: str, title_key: str) -> None:
        self.x("INSERT OR REPLACE INTO aliases VALUES (?,?)", alias_key, title_key)

    def upsert_title(self, t: dict) -> None:
        cols = ",".join(t)
        upd = ",".join(f"{c}=COALESCE(excluded.{c}, {c})" for c in t if c not in ("title_key", "follow", "kids"))
        self.x(f"INSERT INTO titles ({cols}) VALUES ({','.join('?' * len(t))}) "
               f"ON CONFLICT(title_key) DO UPDATE SET {upd or 'title_key=title_key'}", *t.values())

    @staticmethod
    def seasons_of(title: dict | None) -> set[int] | None:
        raw = (title or {}).get("follow_seasons")
        return {int(x) for x in raw.split(",") if x.strip().isdigit()} or None if raw else None

    def followed(self) -> list[dict]:
        return self.q("SELECT * FROM titles WHERE follow=1 ORDER BY name")
