"""Plex-format destinations + a resumable, drive-safe download queue."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Awaitable, Callable

from .catalog import Catalog
from .config import Settings
from .drive import DriveStuck, guarded  # noqa: F401  (re-exported)
from .parse import parse

log = logging.getLogger("tgscout.download")
CHUNK = 512 * 1024
# Telegram's file servers time out now and then ("Telegram is having internal issues … GetFileRequest"); Telethon gives
# up after 6 tries with "Request was unsuccessful 6 time(s)". Such a job waits and resumes from its .part instead of
# failing (and messaging the family); a try that got further starts the count over.
RETRY_DELAYS = (60, 120, 300, 600, 900, 1800)


def transient(e: BaseException) -> bool:
    if isinstance(e, (TimeoutError, ConnectionError)):
        return True
    if isinstance(e, ValueError) and "Request was unsuccessful" in str(e):
        return True
    try:
        from telethon.errors import FloodWaitError, ServerError, TimedOutError
        return isinstance(e, (ServerError, TimedOutError, FloodWaitError))
    except ImportError:  # pragma: no cover
        return False
_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
SPLIT_RE = re.compile(r"\.\d{3}$")


class _Pause(Exception):
    """Stop a running job but keep its .part so it resumes from there."""


def safe(name: str) -> str:
    """A single safe path component: no separators, no '..', no control chars."""
    s = _BAD.sub(" ", name).strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    return s[:120] or "Unknown"


def destination(s: Settings, title: dict, item: dict) -> Path:
    ext = (item.get("file_name") or "").rsplit(".", 1)
    ext = ext[1].lower() if len(ext) == 2 and len(ext[1]) <= 4 and not ext[1].isdigit() else None
    if not ext:  # Show.mkv.001 -> mkv
        m = re.search(r"\.([a-z0-9]{2,4})\.\d{3}$", item.get("file_name") or "", re.I)
        ext = m.group(1).lower() if m else "mp4"
    name = safe(title["name"])
    year = title.get("year")
    if title.get("folder"):
        base = s.media_root / title["folder"]
    else:
        # A new folder: "<Name> (<Year>) {tmdb-<id>}". The tag makes Plex match this exact title; without it Plex
        # guessed from the name and matched the Israeli "The Chef" to a 1993 British comedy.
        folder = f"{name} ({year})" if year else name
        if title.get("tmdb_id"):
            folder += f" {{tmdb-{int(title['tmdb_id'])}}}"
        base = s.lib_dir("episode" if title["kind"] == "show" else "movie", bool(title.get("kids"))) / folder
    # Never leave the library, whatever the catalog says.
    root = s.media_root.resolve()
    base = base.resolve()
    if base != root and root not in base.parents:
        raise ValueError(f"refusing destination outside the library: {base}")
    pt = f" - pt{item['part']}" if item.get("part") and not SPLIT_RE.search(item.get("file_name") or "") else ""
    if title["kind"] == "show":
        season = item.get("season") or 1
        ep = f"S{season:02}E{item['episode']:02}" if item.get("episode") is not None else f"S{season:02}E00"
        if item.get("episode_end"):
            ep += f"-E{item['episode_end']:02}"
        return base / f"Season {season:02}" / f"{name} - {ep}{pt}.{ext}"
    stem = f"{name} ({year})" if year else name
    return base / f"{stem}{pt}.{ext}"


def episodes_on_disk(folder: Path) -> set[tuple[int, int]]:
    """(season, episode) pairs already in a show folder, any naming (Fauda_s05e01.mkv, Season 05/…)."""
    have: set[tuple[int, int]] = set()
    if not folder.is_dir():
        return have
    for root, _dirs, files in os.walk(folder):
        for f in files:
            p = parse(f)
            if p.episode is not None:
                for e in range(p.episode, (p.episode_end or p.episode) + 1):
                    have.add((p.season or 1, e))
    return have


class Downloader:
    """Job queue. `fetch(item)` must return an async iterator of bytes chunks starting at an offset."""

    def __init__(self, s: Settings, cat: Catalog, open_stream: Callable[[dict, int], Awaitable],
                 publish: Callable[[str, dict], None], on_done: Callable[[dict, Path], Awaitable] | None = None):
        self.s, self.cat, self.open_stream, self.publish, self.on_done = s, cat, open_stream, publish, on_done
        self.wake = asyncio.Event()
        self.cancelled: set[int] = set()
        self.pausing: set[int] = set()
        self.paused_reason: str | None = None
        self.retries: dict[int, int] = {}  # job id -> tries in a row that got nowhere
        self.not_before: dict[int, float] = {}  # job id -> don't claim before this time
        self.retry_delays = RETRY_DELAYS
        self._tasks: list[asyncio.Task] = []

    def start(self):
        # Jobs that were running when we stopped go back in the queue (their .part is resumed).
        self.cat.x("UPDATE jobs SET state='queued' WHERE state='running'")
        self._tasks = [asyncio.create_task(self._worker(i)) for i in range(self.s.concurrent)]
        self.wake.set()

    def enqueue(self, item_id: int, title: dict, reason: str, who: str | None = None) -> dict:
        existing = self.cat.one("SELECT * FROM jobs WHERE item_id=? AND state IN ('queued','running','done') ORDER BY id DESC", item_id)
        # A finished job only counts while its file is still there: a deleted episode can be asked for again.
        if existing and not (existing["state"] == "done" and not Path(existing["dest"]).exists()):
            return existing
        item = self.cat.item(item_id)
        dest = destination(self.s, title, item)
        jid = self.cat.x("INSERT INTO jobs (item_id, dest, reason, requested_by, total, created_at) VALUES (?,?,?,?,?,?)",
                         item_id, str(dest), reason, who, item.get("size") or 0, int(time.time()))
        self.cat.x("UPDATE items SET status='queued' WHERE id=?", item_id)
        job = self.cat.one("SELECT * FROM jobs WHERE id=?", jid)
        self.publish("job", job)
        self.wake.set()
        return job

    def _part(self, jid: int) -> Path:
        return self.s.incoming / f"job-{jid}.part"

    def _state(self, jid: int) -> str | None:
        r = self.cat.one("SELECT state FROM jobs WHERE id=?", jid)
        return r and r["state"]

    async def cancel(self, jid: int):
        """Stop and throw away what was downloaded. Works on queued, paused and running jobs."""
        st = self._state(jid)
        if st == "running":
            self.cancelled.add(jid)  # the worker notices on its next chunk
        elif st in ("queued", "paused"):
            job = self.cat.one("SELECT * FROM jobs WHERE id=?", jid)
            try:
                await guarded(lambda: self._part(jid).unlink(missing_ok=True))
            except DriveStuck:
                pass
            self._finish(job, "cancelled")

    def pause(self, jid: int):
        """Stop for now, keeping the partial file; resume() continues from it."""
        st = self._state(jid)
        if st == "running":
            self.pausing.add(jid)
        elif st == "queued":
            self.cat.x("UPDATE jobs SET state='paused' WHERE id=? AND state='queued'", jid)
            self.publish("job", self.cat.one("SELECT * FROM jobs WHERE id=?", jid))

    def resume(self, jid: int):
        self.not_before.pop(jid, None)
        self.retries.pop(jid, None)
        self.cancelled.discard(jid)
        self.pausing.discard(jid)
        if self.cat.x("UPDATE jobs SET state='queued', error=NULL, finished_at=NULL WHERE id=? AND state IN ('failed','cancelled','paused')", jid):
            self.cat.x("UPDATE items SET status='queued' WHERE id=(SELECT item_id FROM jobs WHERE id=?)", jid)
            self.publish("job", self.cat.one("SELECT * FROM jobs WHERE id=?", jid))
        self.wake.set()

    retry = resume

    def pause_all(self) -> int:
        n = 0
        for j in self.cat.q("SELECT id FROM jobs WHERE state IN ('queued','running')"):
            self.pause(j["id"]); n += 1
        return n

    def resume_all(self) -> int:
        n = 0
        for j in self.cat.q("SELECT id FROM jobs WHERE state='paused'"):
            self.resume(j["id"]); n += 1
        return n

    def _claim(self) -> dict | None:
        now = time.time()
        row = next((j for j in self.cat.q("SELECT * FROM jobs WHERE state='queued' ORDER BY id")
                    if self.not_before.get(j["id"], 0) <= now), None)
        if not row:
            return None
        if self.cat.x("UPDATE jobs SET state='running', started_at=? WHERE id=? AND state='queued'",
                      int(time.time()), row["id"]) != 1:
            return None
        return self.cat.one("SELECT * FROM jobs WHERE id=?", row["id"])

    async def _worker(self, n: int):
        while True:
            if self.paused_reason:
                await asyncio.sleep(60)
                self.paused_reason = None  # try again; a stuck drive pauses us again quickly
            job = self._claim()
            if not job:
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), 30)
                except asyncio.TimeoutError:
                    pass
                continue
            await self._run(job)

    def _finish(self, job: dict, state: str, error: str | None = None):
        self.retries.pop(job["id"], None)
        self.not_before.pop(job["id"], None)
        self.cat.x("UPDATE jobs SET state=?, error=?, finished_at=? WHERE id=?", state, error, int(time.time()), job["id"])
        if state == "done":
            self.cat.x("UPDATE items SET status='downloaded' WHERE id=?", job["item_id"])
        elif state == "failed":
            self.cat.x("UPDATE items SET status='new' WHERE id=? AND status='queued'", job["item_id"])
        elif state == "cancelled":  # "I don't want this one": follow/gap-fill must not bring it back
            self.cat.x("UPDATE items SET status='cancelled' WHERE id=? AND status!='downloaded'", job["item_id"])
        self.publish("job", self.cat.one("SELECT * FROM jobs WHERE id=?", job["id"]))

    async def _run(self, job: dict):
        item = self.cat.item(job["item_id"])
        dest = Path(job["dest"])
        part = self.s.incoming / f"job-{job['id']}.part"
        offset = done = 0
        try:
            await guarded(self.s.incoming.mkdir, 0o755, True, True)
            free = (await guarded(shutil.disk_usage, self.s.incoming)).free
            if free - (item.get("size") or 0) < self.s.min_free_bytes:
                return self._finish(job, "failed", f"Not enough space on the drive ({free / 1e9:.0f} GB free)")
            if await guarded(dest.exists):
                return self._finish(job, "done")
            have = await guarded(lambda: part.stat().st_size if part.exists() else 0)
            offset = have - have % CHUNK
            if offset != have:
                await guarded(os.truncate, part, offset)
            fh = await guarded(open, part, "ab")
            done, last_pub = offset, 0.0
            try:
                async for chunk in await self.open_stream(item, offset):
                    if job["id"] in self.cancelled:
                        raise asyncio.CancelledError
                    if job["id"] in self.pausing:
                        raise _Pause
                    await guarded(fh.write, chunk)
                    done += len(chunk)
                    if time.time() - last_pub > 1.5:
                        last_pub = time.time()
                        self.cat.x("UPDATE jobs SET bytes=? WHERE id=?", done, job["id"])
                        self.publish("progress", {"id": job["id"], "bytes": done, "total": job["total"]})
            finally:
                await guarded(fh.close)
            self.cat.x("UPDATE jobs SET bytes=? WHERE id=?", done, job["id"])
            await guarded(lambda: dest.parent.mkdir(parents=True, exist_ok=True))
            if SPLIT_RE.search(item.get("file_name") or ""):
                await self._maybe_join(job, item, part, dest)
            else:
                await guarded(os.replace, part, dest)
            self._finish(job, "done")
            log.info("done: %s", dest)
            if self.on_done:
                await self.on_done(job, dest)
        except _Pause:
            self.pausing.discard(job["id"])
            self.cat.x("UPDATE jobs SET state='paused' WHERE id=?", job["id"])
            self.publish("job", self.cat.one("SELECT * FROM jobs WHERE id=?", job["id"]))
        except asyncio.CancelledError:
            await guarded(lambda: part.unlink(missing_ok=True))
            self.cancelled.discard(job["id"])
            self._finish(job, "cancelled")
        except DriveStuck as e:
            log.error("drive stuck: %s — pausing the queue", e)
            self.paused_reason = str(e)
            self.cat.x("UPDATE jobs SET state='queued', error=? WHERE id=?", f"Drive not responding: {e}", job["id"])
        except Exception as e:  # noqa: BLE001
            jid = job["id"]
            n = (0 if done > offset else self.retries.get(jid, 0)) + 1
            if transient(e) and n <= len(self.retry_delays):
                wait = self.retry_delays[n - 1]
                log.warning("job %s: %s — retry %d/%d in %ds", jid, e, n, len(self.retry_delays), wait)
                self.retries[jid] = n
                self.not_before[jid] = time.time() + wait
                self.cat.x("UPDATE jobs SET state='queued', bytes=?, error=? WHERE id=?", done, f"Telegram hiccup; trying again in {max(1, wait // 60)} min", jid)
                self.publish("job", self.cat.one("SELECT * FROM jobs WHERE id=?", jid))
                asyncio.get_running_loop().call_later(wait + 0.01, self.wake.set)
                return
            log.exception("job %s failed", jid)
            self._finish(job, "failed", str(e)[:300])

    async def _maybe_join(self, job, item, part: Path, dest: Path):
        """Split uploads (Movie.mkv.001, .002, …): keep each piece next to the destination, then
        concatenate once every piece from 001 up to the highest seen is present."""
        piece = dest.with_name(dest.name + f".{item['part']:03}")
        await guarded(os.replace, part, piece)
        pieces = sorted(dest.parent.glob(dest.name + ".[0-9][0-9][0-9]"))
        nums = [int(p.suffix[1:]) for p in pieces]
        total = item.get("part_total") or max(nums)
        if nums != list(range(1, total + 1)):
            return  # wait for the rest
        def join():
            tmp = dest.with_name(dest.name + ".joining")
            with open(tmp, "wb") as out:
                for p in pieces:
                    with open(p, "rb") as f:
                        shutil.copyfileobj(f, out, 8 * 1024 * 1024)
            os.replace(tmp, dest)
            for p in pieces:
                p.unlink()
        await guarded(join, timeout=1800)
