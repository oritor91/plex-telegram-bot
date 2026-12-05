"""YouTube sources for the kids library: full episodes from a channel, nothing else.

A video counts only if its title has the show's name and "עונה N פרק M", and it runs 15–40 minutes,
so clips, compilations and other shows on the same channel never land in Plex.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .drive import DriveStuck, guarded

if TYPE_CHECKING:
    from .config import Settings

log = logging.getLogger("tgscout.youtube")
NODE = "/opt/homebrew/bin/node"
FFMPEG = "/opt/homebrew/bin/ffmpeg"  # launchd's PATH has no /opt/homebrew/bin: without it streams aren't merged
LIST_TIMEOUT = 300
DL_TIMEOUT = 3600

EPISODE_RE = re.compile(r"עונה\s*(\d+)\s*פרק\s*(\d+)")


@dataclass(frozen=True)
class Source:
    url: str
    match: str
    show: str
    min_s: int = 900
    max_s: int = 2400
    extras: tuple[str, ...] = ()       # longer videos with one of these in the title go to Season 00
    extras_skip: tuple[str, ...] = ()  # ...unless they have one of these (e.g. LOFI music)


def parse_episode(title: str) -> tuple[int, int] | None:
    m = EPISODE_RE.search(title)
    return (int(m.group(1)), int(m.group(2))) if m else None


def accept(src: Source, title: str, duration: float | None) -> tuple[int, int] | None:
    if src.match not in title or duration is None or not src.min_s <= duration <= src.max_s:
        return None
    return parse_episode(title)


def is_extra(src: Source, title: str, duration: float | None) -> bool:
    """A marathon/special: longer than an episode, with an extras keyword, and none of the skip words."""
    return (bool(src.extras) and src.match in title and duration is not None and duration > src.max_s
            and any(k in title for k in src.extras) and not any(k in title for k in src.extras_skip))


EXTRA_RE = re.compile(r"S00E(\d+) \[([^\]]+)\]")


def extras_on_disk(season_dir: Path) -> dict[str, int]:
    """Video id -> special number, from 'Show - S00E101 [id].mp4' names."""
    out: dict[str, int] = {}
    if season_dir.is_dir():
        for f in season_dir.iterdir():
            if m := EXTRA_RE.search(f.name):
                out[m.group(2)] = int(m.group(1))
    return out


def dest_path(show_dir: Path, show: str, season: int, episode: int, ext: str) -> Path:
    return show_dir / f"Season {season:02}" / f"{show} - S{season:02}E{episode:02}.{ext}"


Runner = Callable[[list[str], float], Awaitable[tuple[int, str, str]]]


async def run_cmd(args: list[str], timeout: float) -> tuple[int, str, str]:
    """Run a command in its own process group; on timeout kill the whole group (yt-dlp's ffmpeg/node too)."""
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                start_new_session=True)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), 30)
        except asyncio.TimeoutError:
            log.error("youtube: %s didn't exit after kill", args[0])
        return -9, "", f"timed out after {timeout:.0f}s"
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


def _venv_bin(name: str) -> str:
    return str(Path(sys.executable).parent / name)


class YouTubeSync:
    def __init__(self, s: Settings, run: Runner = run_cmd, ytdlp: str | None = None):
        self.s, self.run = s, run
        self.ytdlp = ytdlp or _venv_bin("yt-dlp")
        self.js = ["--js-runtimes", f"node:{NODE}"] if os.path.exists(NODE) else []

    async def list_videos(self, src: Source) -> list[dict]:
        rc, out, err = await self.run([self.ytdlp, "--flat-playlist", "-J", *self.js, src.url], LIST_TIMEOUT)
        if rc != 0:
            log.error("youtube: listing %s failed (%s): %s", src.url, rc, err.strip()[-300:])
            return []
        try:
            entries = json.loads(out).get("entries") or []
        except (ValueError, AttributeError) as e:
            log.error("youtube: listing %s returned bad JSON: %s", src.url, e)
            return []
        return [{"id": e["id"], "title": e.get("title") or "", "duration": e.get("duration")}
                for e in entries if isinstance(e, dict) and e.get("id")]

    async def sync(self, src: Source) -> list[Path]:
        """Download every accepted episode not already in the show folder. Never raises."""
        from .download import episodes_on_disk  # download imports config, which imports this module

        placed: list[Path] = []
        try:
            videos = await self.list_videos(src)
            show_dir = self.s.lib_dir("episode", kids=True) / src.show
            have = await guarded(episodes_on_disk, show_dir)
            extras = await guarded(extras_on_disk, show_dir / "Season 00") if src.extras else {}
            for v in videos:
                ep = accept(src, v["title"], v["duration"])
                extra = ep is None and is_extra(src, v["title"], v["duration"])
                if ep is None and not extra:
                    if src.match in v["title"]:
                        log.info("youtube: skipped %r (%s s)", v["title"], v["duration"])
                    continue
                if (ep in have) if ep else (v["id"] in extras):
                    continue
                if (await guarded(shutil.disk_usage, self.s.media_root)).free < self.s.min_free_bytes:
                    log.warning("youtube: drive is low on space; stopping for today")
                    break
                if ep:
                    dest = dest_path(show_dir, src.show, *ep, "mp4")
                else:
                    n = max(extras.values(), default=100) + 1
                    dest = show_dir / "Season 00" / f"{src.show} - S00E{n:03} [{v['id']}].mp4"
                if path := await self._download(v["id"], dest):
                    placed.append(path)
                    if ep:
                        have.add(ep)
                    else:
                        extras[v["id"]] = n
                    log.info("youtube: %s %r -> %s", src.show, v["title"], path)
        except DriveStuck as e:
            log.error("youtube: drive problem, giving up for today: %s", e)
        except Exception:  # noqa: BLE001  never take Scout down
            log.exception("youtube: sync of %s failed", src.url)
        return placed

    async def _download(self, vid: str, dest: Path) -> Path | None:
        await guarded(os.makedirs, self.s.incoming, 0o755, True)
        await guarded(self._clear_incoming, vid)  # leftovers of a killed run must never be mistaken for the result
        out = self.s.incoming / f"yt-{vid}.mp4"
        rc, _out, err = await self.run(
            [self.ytdlp, "-f", "bv*[height<=1080][vcodec^=avc1]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]", "--merge-output-format", "mp4",
             "--remux-video", "mp4", "--ffmpeg-location", FFMPEG, "--no-playlist", "--no-progress", *self.js,
             "-o", str(self.s.incoming / f"yt-{vid}.%(ext)s"), f"https://www.youtube.com/watch?v={vid}"], DL_TIMEOUT)
        if rc != 0:
            log.error("youtube: download of %s failed (%s): %s", vid, rc, err.strip()[-300:])
            await guarded(self._clear_incoming, vid)
            return None
        if not await guarded(out.is_file):
            log.error("youtube: %s finished but %s is missing", vid, out.name)
            await guarded(self._clear_incoming, vid)
            return None
        await guarded(os.makedirs, dest.parent, 0o755, True)
        await guarded(shutil.move, str(out), str(dest), timeout=600)
        await guarded(self._clear_incoming, vid)
        return dest

    def _clear_incoming(self, vid: str) -> None:
        for p in self.s.incoming.glob(f"yt-{vid}.*"):
            p.unlink(missing_ok=True)

    async def update(self) -> None:
        rc, _out, err = await self.run([sys.executable, "-m", "pip", "install", "-q", "-U", "yt-dlp[default]"], 600)
        if rc != 0:
            log.warning("youtube: yt-dlp update failed: %s", err.strip()[-300:])

    async def loop(self, interval_s: float = 86400, first_delay_s: float = 120) -> None:
        await asyncio.sleep(first_delay_s)
        while True:
            try:
                await self.update()
                for src in self.s.youtube:
                    await self.sync(src)
            except Exception:  # noqa: BLE001
                log.exception("youtube: daily run failed")
            await asyncio.sleep(interval_s)
