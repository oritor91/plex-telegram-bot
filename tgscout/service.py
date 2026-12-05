"""The long-running service: watcher + downloader + follow logic + local HTTP API (+ bot)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path

import aiohttp
from aiohttp import web
from telethon import TelegramClient, events
from telethon.tl.functions.messages import SearchGlobalRequest
from telethon.tl.types import InputMessagesFilterVideo, InputPeerEmpty
from telethon.utils import get_peer_id

from .catalog import Catalog
from .client import is_media, item_from_message, make_client
from .config import Settings
from . import drive
from .youtube import YouTubeSync
from .download import Downloader, destination, episodes_on_disk, guarded, DriveStuck
from .match import Matcher

log = logging.getLogger("tgscout")
BACKFILL_FIRST = 300  # messages read from a channel the first time we see it


class Hub:
    """Fan-out of events to SSE subscribers (Home OS) and in-process listeners (the bot)."""

    def __init__(self):
        self.subs: set[asyncio.Queue] = set()
        self.listeners: list = []

    def publish(self, kind: str, data: dict | None):
        if data is None:
            return
        for q in list(self.subs):
            if q.qsize() < 500:
                q.put_nowait((kind, data))
        for fn in self.listeners:
            try:
                fn(kind, data)
            except Exception:  # noqa: BLE001
                log.exception("listener failed")


class Scout:
    def __init__(self, s: Settings, cat: Catalog):
        self.s, self.cat = s, cat
        self.hub = Hub()
        self.client: TelegramClient = make_client(s)
        self.http: aiohttp.ClientSession | None = None
        self.matcher: Matcher | None = None
        self.dl = Downloader(s, cat, self._open_stream, self.hub.publish, self._on_done)
        self.watched: set[int] = set()
        self.started = time.time()
        self.drive_error: str | None = None
        self.notify_hook = None  # async (to, text, buttons) -> None; the bot sets it. Raises LookupError for "no such chat"

    # --- telegram -------------------------------------------------------------------
    async def _open_stream(self, item: dict, offset: int):
        msg = await self.client.get_messages(item["channel_id"], ids=item["msg_id"])  # fresh file reference
        if not msg or not msg.media:
            raise RuntimeError("The post was deleted from the channel")
        return self.client.iter_download(msg.media, offset=offset, request_size=512 * 1024, chunk_size=512 * 1024)

    async def ingest(self, msg, channel_id: int, auto=True) -> dict | None:
        if not is_media(msg):
            return None
        it, p = item_from_message(msg, channel_id)
        title = await self.matcher.resolve(p)
        if title:
            it["title_key"] = title["title_key"]
            it["kind"] = "episode" if title["kind"] == "show" else "movie"
        iid = self.cat.add_item(it)
        self.cat.set_last(channel_id, msg.id)
        if not iid:
            return self.cat.one("SELECT * FROM items WHERE channel_id=? AND msg_id=?", channel_id, msg.id)
        item = self.cat.item(iid)
        self.hub.publish("item", self.view_item(item, title))
        if auto and title and title["follow"]:
            await self.follow_check(item, title)
        return item

    async def follow_check(self, item: dict, title: dict) -> dict | None:
        if title["kind"] != "show" or item["episode"] is None or item["dubbed"] and not title["kids"]:
            return None
        only = self.cat.seasons_of(title)
        if only and (item["season"] or 1) not in only:
            return None  # following other seasons of this show
        if self.already_have(title, item["season"], item["episode"]) or self.was_cancelled(title, item["season"], item["episode"]):
            return None
        try:
            folder = destination(self.s, title, item).parent.parent
            have = await guarded(episodes_on_disk, folder, timeout=20)
        except DriveStuck:
            return None
        if (item["season"] or 1, item["episode"]) in have:
            return None
        return self.dl.enqueue(item["id"], title, "follow")

    def already_have(self, title: dict, season, episode) -> bool:
        return bool(self.cat.one(
            """SELECT 1 FROM jobs j JOIN items i ON i.id=j.item_id
               WHERE i.title_key=? AND i.season IS ? AND i.episode=? AND j.state IN ('queued','running','done')""",
            title["title_key"], season, episode))

    def was_cancelled(self, title: dict, season, episode) -> bool:
        """You cancelled this episode (from any channel's copy), or deleted it in Home OS: automatic downloads leave
        it alone. Download still works for it when you ask."""
        return bool(self.cat.one(
            """SELECT 1 FROM items WHERE title_key=? AND season IS ? AND episode=? AND status='cancelled'""",
            title["title_key"], season, episode)) or bool(self.cat.one(
            "SELECT 1 FROM skips WHERE title_key=? AND season=? AND episode=?", title["title_key"], season or 1, episode))

    async def gap_fill(self, title_key: str) -> int:
        """Queue every catalogued episode of a followed show that isn't on disk yet (best copy each)."""
        title = self.cat.title(title_key)
        if not title:
            return 0
        rows = self.cat.q("""SELECT * FROM items WHERE title_key=? AND episode IS NOT NULL AND status='new'
                             AND (part IS NULL OR part=1)
                             ORDER BY season, episode,
                               CASE quality WHEN '1080p' THEN 0 WHEN '720p' THEN 1 WHEN '2160p' THEN 2 ELSE 3 END,
                               size DESC""", title_key)
        n, seen = 0, set()
        for it in rows:
            k = (it["season"], it["episode"])
            if k in seen:
                continue
            seen.add(k)
            if await self.follow_check(it, title):
                n += 1
        return n

    async def watch_channel(self, ch: dict, limit: int | None = None):
        """Catch up on a channel from where we left off (or the last BACKFILL_FIRST posts)."""
        n = 0
        if ch["last_msg_id"] and limit is None:
            it = self.client.iter_messages(ch["id"], min_id=ch["last_msg_id"], reverse=True)
        else:
            it = self.client.iter_messages(ch["id"], limit=limit or BACKFILL_FIRST)
        async for msg in it:
            if await self.ingest(msg, ch["id"], auto=bool(ch["last_msg_id"])):
                n += 1
        log.info("caught up on %s: %d media posts", ch["title"], n)
        return n

    async def add_channel(self, ref: str, watch: bool = True) -> dict:
        """watch=True: read its new posts (and follow-downloads) and search it. watch=False: search only."""
        ent = await self.client.get_entity(int(ref) if ref.lstrip("-").isdigit() else ref)
        cid = get_peer_id(ent)
        self.cat.upsert_channel(cid, ref, getattr(ent, "title", ref))
        self.cat.x("UPDATE channels SET search=1" + (", enabled=1" if watch else "") + " WHERE id=?", cid)
        ch = self.cat.one("SELECT * FROM channels WHERE id=?", cid)
        if watch:
            self.watched.add(cid)
            asyncio.create_task(self.watch_channel(ch))
        return ch

    @property
    def global_search(self) -> bool:
        return self.cat.setting("global_search", "1") == "1"

    async def dialogs(self) -> list[dict]:
        """Channels and groups your account is in, marked watched or not, so they can be added with one tap."""
        watched = {c["id"]: c for c in self.cat.channels(False)}
        out = []
        async for d in self.client.iter_dialogs():
            if not (d.is_channel or d.is_group):
                continue
            uname = getattr(d.entity, "username", None)
            c = watched.get(d.id)
            out.append({"id": d.id, "title": d.name, "username": uname and f"@{uname}",
                        "watched": bool(c and c["enabled"]), "searched": bool(c and c["search"]), "unread": d.unread_count,
                        "last": int(d.date.timestamp()) if d.date else None})
        return out

    async def search(self, q: str, live: bool = True, only: set[int] | None = None) -> list[dict]:
        """Catalog matches plus a live search of the channels marked Search (or just `only`), and of all of
        Telegram when global search is on and no channel filter is given."""
        like = f"%{q}%"
        searched = [c for c in self.cat.q("SELECT * FROM channels WHERE search=1") if only is None or c["id"] in only]
        ids_ok = {c["id"] for c in searched}
        use_global = only is None and self.global_search
        rows = [r for r in self.cat.q("""SELECT i.* FROM items i LEFT JOIN titles t ON t.title_key=i.title_key
                             WHERE i.raw_title LIKE ? OR i.caption LIKE ? OR i.file_name LIKE ? OR t.name LIKE ? OR t.name_alt LIKE ?
                             ORDER BY i.posted_at DESC LIMIT 200""", like, like, like, like, like)
                if r["channel_id"] in ids_ok or use_global][:60]
        if live and q.strip():
            found = []
            try:
                for ch in searched:
                    try:
                        async for m in self.client.iter_messages(ch["id"], search=q, limit=15, filter=InputMessagesFilterVideo):
                            found.append((m, ch["id"]))
                    except Exception as e:  # noqa: BLE001  one bad channel shouldn't sink the search
                        log.warning("search in %s failed: %s", ch["title"], e)
                res = await self.client(SearchGlobalRequest(q=q, filter=InputMessagesFilterVideo(), min_date=None, max_date=None,
                                                            offset_rate=0, offset_peer=InputPeerEmpty(), offset_id=0, limit=30)) if use_global else None
                chats = {get_peer_id(c): c for c in res.chats} if res else {}
                for m in (res.messages if res else []):
                    cid = get_peer_id(m.peer_id)
                    if cid in chats and cid not in self.watched:
                        self.cat.upsert_channel(cid, getattr(chats[cid], "username", None) or str(cid), getattr(chats[cid], "title", ""))
                        self.cat.x("UPDATE channels SET enabled=0 WHERE id=? AND last_msg_id=0", cid)
                    found.append((m, cid))
            except Exception as e:  # noqa: BLE001
                log.warning("live search failed: %s", e)
            ids = {r["id"] for r in rows}
            for m, cid in found:
                if not hasattr(m, "file"):  # raw TL message from SearchGlobal: re-wrap
                    m = await self.client.get_messages(cid, ids=m.id)
                if m and (it := await self.ingest(m, cid, auto=False)) and it["id"] not in ids:
                    rows.append(it)
                    ids.add(it["id"])
        return [self.view_item(r) for r in rows]

    # --- views ----------------------------------------------------------------------
    def view_item(self, item: dict, title: dict | None = None) -> dict:
        title = title or (self.cat.title(item["title_key"]) if item.get("title_key") else None)
        ch = self.cat.one("SELECT title, ref FROM channels WHERE id=?", item["channel_id"]) or {}
        job = self.cat.one("SELECT id, state, bytes, total, error FROM jobs WHERE item_id=? ORDER BY id DESC LIMIT 1", item["id"])
        return {**{k: item[k] for k in ("id", "msg_id", "posted_at", "file_name", "size", "duration", "kind", "raw_title",
                                         "title_key", "season", "episode", "episode_end", "year", "quality", "source",
                                         "part", "part_total", "status")},
                "subs_he": bool(item["subs_he"]), "dubbed": bool(item["dubbed"]),
                "caption": (item.get("caption") or "")[:300],
                "channel": ch.get("title"), "link": self._link(ch.get("ref"), item),
                "title": title and {k: title[k] for k in ("title_key", "name", "name_alt", "kind", "year", "poster",
                                                          "folder", "follow", "follow_seasons", "kids", "tmdb_id")},
                "job": job}

    @staticmethod
    def _link(ref, item):
        if ref and ref.startswith("@"):
            return f"https://t.me/{ref[1:]}/{item['msg_id']}"
        cid = str(item["channel_id"])
        return f"https://t.me/c/{cid[4:] if cid.startswith('-100') else cid}/{item['msg_id']}"

    def fresh(self, days: int) -> list[dict]:
        """New posts grouped by title (unmatched ones grouped by their raw title)."""
        since = int(time.time()) - days * 86400
        rows = self.cat.q("SELECT * FROM items WHERE posted_at>=? ORDER BY posted_at DESC LIMIT 1000", since)
        groups: dict[str, dict] = {}
        for r in rows:
            k = r["title_key"] or f"?{r['raw_title'] or r['file_name']}"
            g = groups.get(k)
            if not g:
                v = self.view_item(r)
                g = groups[k] = {"key": k, "title": v["title"], "raw_title": r["raw_title"], "latest": r["posted_at"],
                                 "items": [], "in_library": bool(v["title"] and v["title"]["folder"])}
            g["items"].append(self.view_item(r) if len(g["items"]) < 40 else {"id": r["id"]})
        return sorted(groups.values(), key=lambda g: -g["latest"])

    # --- lifecycle --------------------------------------------------------------------
    async def _on_done(self, job: dict, dest: Path):
        item = self.cat.item(job["item_id"])
        title = self.cat.title(item["title_key"]) if item["title_key"] else None
        if title and not title["folder"]:
            # Remember the folder this title now lives in, so later episodes land in it whatever naming changes.
            top = dest.parent.parent if item["kind"] == "episode" else dest.parent
            try:
                self.cat.x("UPDATE titles SET folder=? WHERE title_key=? AND folder IS NULL",
                           str(top.relative_to(self.s.media_root)), title["title_key"])
                title = self.cat.title(title["title_key"])
            except ValueError:
                pass
        self.hub.publish("done", {"job": job["id"], "dest": str(dest), "title": title and title["name"],
                                  "season": item["season"], "episode": item["episode"], "kind": item["kind"],
                                  "library_dir": str(dest.parent.parent if item["kind"] == "episode" else dest.parent)})

    async def drive_check(self) -> str | None:
        """Can we write to the incoming folder? macOS privacy (Removable Volumes / Full Disk Access) can block
        a LaunchAgent silently; better to say so on /health than to fail the first download."""
        probe = self.s.incoming / ".write-check"
        def check():
            self.s.incoming.mkdir(parents=True, exist_ok=True)
            probe.write_text("ok")
            probe.unlink()
        try:
            await guarded(check, timeout=20)
            self.drive_error = None
        except Exception as e:  # noqa: BLE001
            self.drive_error = f"Can't write to {self.s.incoming}: {e}"
            log.error(self.drive_error)
        return self.drive_error

    async def start(self):
        await self.drive_check()
        self.http = aiohttp.ClientSession()
        self.matcher = Matcher(self.s, self.cat, self.http)
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise SystemExit("Not logged in. Run: python -m tgscout login")
        for ref in self.s.channels:  # channels listed in config.toml
            if not self.cat.one("SELECT 1 FROM channels WHERE ref=?", ref):
                try:
                    await self.add_channel(ref)
                except Exception as e:  # noqa: BLE001
                    log.error("can't add channel %s: %s", ref, e)
        self.watched = {c["id"] for c in self.cat.channels()}

        @self.client.on(events.NewMessage())
        async def on_new(ev):
            if ev.chat_id in self.watched:
                try:
                    await self.ingest(ev.message, ev.chat_id)
                except Exception:  # noqa: BLE001
                    log.exception("ingest failed")

        for ch in self.cat.channels():
            try:
                await self.watch_channel(ch)
            except Exception as e:  # noqa: BLE001
                log.error("catch-up failed for %s: %s", ch["title"], e)
        for t in self.cat.followed():
            await self.gap_fill(t["title_key"])
        self.dl.start()
        if self.s.youtube:  # kids library: daily full episodes from YouTube channels
            self.youtube_task = asyncio.create_task(YouTubeSync(self.s).loop())


# --- HTTP API ---------------------------------------------------------------------------
def make_app(sc: Scout) -> web.Application:
    s, cat = sc.s, sc.cat

    @web.middleware
    async def auth(req, handler):
        if req.path != "/health" and req.headers.get("Authorization") != f"Bearer {s.api_token}":
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            return await handler(req)
        except web.HTTPException:
            raise
        except (ValueError, KeyError) as e:
            return web.json_response({"error": str(e)}, status=400)
        except Exception as e:  # noqa: BLE001
            log.exception("api error")
            return web.json_response({"error": str(e)[:300]}, status=500)

    r = web.RouteTableDef()
    J = web.json_response

    @r.get("/health")
    async def health(_):
        return J({"ok": True, "authorized": await sc.client.is_user_authorized(), "uptime": int(time.time() - sc.started),
                  "channels": len(sc.watched), "paused": sc.dl.paused_reason, "drive_error": sc.drive_error or (f"media drive not responding ({drive.hung()} calls hung)" if drive.hung() else None),
                  "queue": cat.one("SELECT COUNT(*) n FROM jobs WHERE state IN ('queued','running')")["n"]})

    @r.post("/notify")
    async def notify(req):
        body = await req.json()
        if not isinstance(body, dict):
            raise ValueError("expected a JSON object")
        to, text, buttons = body.get("to"), body.get("text"), body.get("buttons")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text is required")
        if not isinstance(to, str) or not to:
            raise ValueError("to is required")
        if buttons is not None and not isinstance(buttons, list):
            raise ValueError("buttons must be a list of rows")
        if sc.notify_hook is None:
            return J({"error": "the bot isn't running"}, status=409)
        try:
            await sc.notify_hook(to, text, buttons)
        except LookupError as e:
            return J({"error": str(e)}, status=409)
        return J({"ok": True})

    @r.get("/new")
    async def new(req):
        return J(sc.fresh(int(req.query.get("days", 7))))

    @r.get("/catalog")
    async def catalog(req):
        q, args = "SELECT * FROM items WHERE 1=1", []
        if t := req.query.get("title"):
            q += " AND title_key=?"; args.append(t)
        if since := req.query.get("since"):
            q += " AND posted_at>=?"; args.append(int(since))
        q += " ORDER BY season, episode, posted_at DESC LIMIT ?"
        args.append(int(req.query.get("limit", 300)))
        return J([sc.view_item(i) for i in cat.q(q, *args)])

    @r.get("/search")
    async def search(req):
        only = {int(x) for x in req.query.get("channels", "").split(",") if x.strip().lstrip("-").isdigit()} or None
        return J(await sc.search(req.query.get("q", ""), req.query.get("live", "1") == "1", only))

    @r.get("/titles")
    async def titles(_):
        rows = cat.q("""SELECT t.rowid AS id, t.*, COUNT(DISTINCT i.id) items, MAX(i.posted_at) latest,
                                GROUP_CONCAT(DISTINCT COALESCE(i.season, CASE WHEN i.episode IS NOT NULL THEN 1 END)) seasons_posted,
                                SUM(CASE WHEN j.state IN ('queued','running','paused') THEN 1 ELSE 0 END) downloading
                         FROM titles t LEFT JOIN items i ON i.title_key=t.title_key
                         LEFT JOIN jobs j ON j.item_id=i.id GROUP BY t.title_key ORDER BY latest DESC""")
        for r in rows:  # "3,1,2" -> [1, 2, 3]
            r["seasons_posted"] = sorted({int(x) for x in (r["seasons_posted"] or "").split(",") if x.isdigit()})
        return J(rows)

    @r.post("/titles/{key}")
    async def set_title(req):
        key, b = req.match_info["key"], await req.json()
        if not cat.title(key):
            raise KeyError("unknown title")
        for f in ("follow", "kids"):
            if f in b:
                cat.x(f"UPDATE titles SET {f}=? WHERE title_key=?", int(bool(b[f])), key)
        if "seasons" in b:  # null/[] = all seasons, [3] or [2, 3] = only those
            seasons = sorted({int(x) for x in (b["seasons"] or []) if str(x).isdigit() and 0 <= int(x) < 100})
            cat.x("UPDATE titles SET follow_seasons=? WHERE title_key=?", ",".join(map(str, seasons)) or None, key)
        if isinstance(b.get("name"), str) and b["name"].strip():
            if cat.title(key)["folder"]:
                raise ValueError("This title is in the library; rename it from its title sheet")
            cat.x("UPDATE titles SET name=? WHERE title_key=?", b["name"].strip()[:120], key)
            for j in cat.q("SELECT j.* FROM jobs j JOIN items i ON i.id=j.item_id WHERE i.title_key=? AND j.state IN ('queued','paused','failed')", key):
                cat.x("UPDATE jobs SET dest=? WHERE id=?", str(destination(s, cat.title(key), cat.item(j["item_id"]))), j["id"])
        queued = await sc.gap_fill(key) if cat.title(key)["follow"] and ("follow" in b or "seasons" in b) else 0
        return J({**cat.title(key), "queued": queued})

    @r.post("/titles-rename")
    async def titles_rename(req):
        """Home OS renamed a library folder: point the title (and queued downloads) at the new folder and name.
        Refused while a download into that folder is running, since its file would land in the old folder."""
        b = await req.json()
        old_dir, new_dir, name = str(b["old_folder"]).strip("/"), str(b["new_folder"]).strip("/"), str(b["name"]).strip()
        if not (old_dir and new_dir and name) or ".." in old_dir.split("/") + new_dir.split("/"):
            raise ValueError("bad folders")
        old_abs, new_abs = str(s.media_root / old_dir), str(s.media_root / new_dir)
        running = [j for j in cat.q("SELECT * FROM jobs WHERE state='running'")
                   if j["dest"] == old_abs or j["dest"].startswith(old_abs + "/")]
        if b.get("check_only") or running:
            return J({"running": len(running)}, status=409 if running and not b.get("check_only") else 200)
        n_titles = cat.x("UPDATE titles SET name=?, folder=? WHERE folder=?", name, new_dir, old_dir)
        n_jobs = 0
        for j in cat.q("SELECT * FROM jobs WHERE state IN ('queued','paused','failed')"):
            if j["dest"].startswith(old_abs + "/"):
                item, title = cat.item(j["item_id"]), cat.title(cat.item(j["item_id"])["title_key"] or "")
                dest = destination(s, title, item) if title else Path(new_abs + j["dest"][len(old_abs):])
                cat.x("UPDATE jobs SET dest=? WHERE id=?", str(dest), j["id"]); n_jobs += 1
        if sc.matcher:
            sc.matcher._folders_at = 0  # re-list library folders on the next match
        return J({"titles": n_titles, "jobs": n_jobs, "running": 0})

    @r.post("/titles-skip")
    async def titles_skip(req):
        """Home OS deleted episodes of a library folder (skip=true), or restored them (skip=false). The title is found by
        its folder, else by the {tmdb-N} in the folder name; a folder Scout doesn't know needs nothing."""
        b = await req.json()
        folder = str(b["folder"]).strip("/")
        eps = [(int(s_), int(e)) for s_, e in b["episodes"]]
        t = cat.one("SELECT title_key FROM titles WHERE folder=?", folder)
        if not t and (m := re.search(r"\{tmdb-(\d+)\}", folder)):
            t = cat.one("SELECT title_key FROM titles WHERE tmdb_id=?", int(m.group(1)))
        if not t:
            return J({"title": None, "episodes": 0})
        for s_, e in eps:
            if b.get("skip", True):
                cat.x("INSERT OR IGNORE INTO skips VALUES (?,?,?)", t["title_key"], s_, e)
            else:
                cat.x("DELETE FROM skips WHERE title_key=? AND season=? AND episode=?", t["title_key"], s_, e)
        return J({"title": t["title_key"], "episodes": len(eps)})

    @r.get("/unmatched")
    async def unmatched(_):
        return J(cat.q("""SELECT raw_title, COUNT(*) n, MAX(posted_at) latest, MIN(id) sample FROM items
                          WHERE title_key IS NULL GROUP BY raw_title ORDER BY latest DESC LIMIT 100"""))

    @r.post("/alias")
    async def alias(req):
        """Map an unmatched post title to a title: {raw_title, title_key} or {raw_title, name, kind, kids}."""
        from .parse import title_key
        b = await req.json()
        key = b.get("title_key")
        if not key:
            key = title_key(b["name"])
            cat.upsert_title({"title_key": key, "kind": b.get("kind", "show"), "name": b["name"],
                              "kids": int(bool(b.get("kids")))})
        elif not cat.title(key):
            raise KeyError("unknown title")
        cat.put_alias(title_key(b["raw_title"]), key)
        n = cat.x("UPDATE items SET title_key=?, kind=? WHERE title_key IS NULL AND raw_title=?",
                  key, "episode" if cat.title(key)["kind"] == "show" else "movie", b["raw_title"])
        return J({"title": cat.title(key), "items": n})

    @r.post("/download")
    async def download(req):
        b = await req.json()
        item = cat.item(int(b["item_id"]))
        if not item:
            raise KeyError("unknown item")
        if not item["title_key"]:
            raise ValueError("This post isn't matched to a title yet; map it first")
        job = sc.dl.enqueue(item["id"], cat.title(item["title_key"]), b.get("reason", "manual"), b.get("who"))
        return J(job)

    @r.get("/jobs")
    async def jobs(req):
        active = req.query.get("active") == "1"
        rows = cat.q("SELECT * FROM jobs" + (" WHERE state IN ('queued','running')" if active else "") +
                     " ORDER BY id DESC LIMIT 100")
        return J([{**j, "item": sc.view_item(cat.item(j["item_id"]))} for j in rows])

    @r.post(r"/jobs/{id:\d+}/{action:cancel|retry|pause|resume}")
    async def job_action(req):
        jid, a = int(req.match_info["id"]), req.match_info["action"]
        if a == "cancel":
            await sc.dl.cancel(jid)
        elif a == "pause":
            sc.dl.pause(jid)
        else:
            sc.dl.resume(jid)
        return J(cat.one("SELECT * FROM jobs WHERE id=?", jid))

    @r.post("/jobs/{action:pause-all|resume-all}")
    async def jobs_all(req):
        n = sc.dl.pause_all() if req.match_info["action"] == "pause-all" else sc.dl.resume_all()
        return J({"changed": n})

    @r.get("/settings")
    async def get_settings(_):
        return J({"global_search": sc.global_search})

    @r.post("/settings")
    async def set_settings(req):
        b = await req.json()
        if "global_search" in b:
            cat.put_setting("global_search", "1" if b["global_search"] else "0")
        return J({"global_search": sc.global_search})

    @r.get("/dialogs")
    async def dialogs(_):
        return J(await sc.dialogs())

    @r.get("/channels")
    async def channels(_):
        return J(cat.q("""SELECT c.*, COUNT(i.id) items, MAX(i.posted_at) latest FROM channels c
                          LEFT JOIN items i ON i.channel_id=c.id GROUP BY c.id
                          ORDER BY c.enabled DESC, c.search DESC, latest DESC"""))

    @r.post("/channels")
    async def add_channel(req):
        b = await req.json()
        return J(await sc.add_channel(b["ref"], watch=b.get("watch", True) is not False))

    @r.post("/channels/{id}")
    async def set_channel(req):
        cid, b = int(req.match_info["id"]), await req.json()
        if "enabled" in b:
            # watching a channel implies searching it; switching Watch off leaves Search as it was
            cat.x("UPDATE channels SET enabled=?" + (", search=1" if b["enabled"] else "") + " WHERE id=?", int(bool(b["enabled"])), cid)
            (sc.watched.add if b["enabled"] else sc.watched.discard)(cid)
        if "search" in b:
            cat.x("UPDATE channels SET search=? WHERE id=?", int(bool(b["search"])), cid)
        if b.get("backfill"):
            ch = cat.one("SELECT * FROM channels WHERE id=?", cid)
            asyncio.create_task(sc.watch_channel(ch, int(b["backfill"])))
        return J(cat.one("SELECT * FROM channels WHERE id=?", cid))

    @r.get("/events")
    async def sse(req):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(req)
        q: asyncio.Queue = asyncio.Queue()
        sc.hub.subs.add(q)
        try:
            await resp.write(b": hello\n\n")
            while True:
                try:
                    kind, data = await asyncio.wait_for(q.get(), 25)
                    await resp.write(f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode())
                except asyncio.TimeoutError:
                    await resp.write(b": ping\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            sc.hub.subs.discard(q)
        return resp

    app = web.Application(middlewares=[auth])
    app.add_routes(r)
    return app


async def main(s: Settings, cat: Catalog):
    if not s.api_token:
        raise SystemExit("TGSCOUT_API_TOKEN missing from secrets.env")
    sc = Scout(s, cat)
    runner = web.AppRunner(make_app(sc))
    await runner.setup()
    await web.TCPSite(runner, s.api_host, s.api_port).start()
    log.info("API on http://%s:%d", s.api_host, s.api_port)
    await sc.start()
    if s.bot_token:
        from .bot import start_bot
        await start_bot(sc)
    else:
        log.warning("No TGSCOUT_BOT_TOKEN: the bot is off (API and watcher still run)")
    await sc.client.run_until_disconnected()
