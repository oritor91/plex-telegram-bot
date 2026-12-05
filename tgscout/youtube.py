"""YouTube sources for the kids library: full episodes from a channel, nothing else.

A video counts only if its title has the show's name and "עונה N פרק M", and it runs 15–40 minutes,
so clips, compilations and other shows on the same channel never land in Plex.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

EPISODE_RE = re.compile(r"עונה\s*(\d+)\s*פרק\s*(\d+)")


@dataclass(frozen=True)
class Source:
    url: str
    match: str
    show: str
    min_s: int = 900
    max_s: int = 2400


def parse_episode(title: str) -> tuple[int, int] | None:
    m = EPISODE_RE.search(title)
    return (int(m.group(1)), int(m.group(2))) if m else None


def accept(src: Source, title: str, duration: float | None) -> tuple[int, int] | None:
    if src.match not in title or duration is None or not src.min_s <= duration <= src.max_s:
        return None
    return parse_episode(title)


def dest_path(show_dir: Path, show: str, season: int, episode: int, ext: str) -> Path:
    return show_dir / f"Season {season:02}" / f"{show} - S{season:02}E{episode:02}.{ext}"
