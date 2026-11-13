"""Telethon user-account client + helpers to turn a message into a catalog item."""
from __future__ import annotations

import re

from telethon import TelegramClient
from telethon.tl.custom import Message

from .config import Settings
from .parse import VIDEO_EXT, Parsed, parse, title_key

_SPLIT = re.compile(r"\.\d{3}$")


def make_client(s: Settings) -> TelegramClient:
    if not (s.api_id and s.api_hash):
        raise SystemExit("TGSCOUT_API_ID / TGSCOUT_API_HASH missing from secrets.env (get them at my.telegram.org)")
    return TelegramClient(str(s.session_path), s.api_id, s.api_hash,
                          device_model="Telegram Scout", system_version="macOS", app_version="1.0",
                          flood_sleep_threshold=120)


def is_media(m: Message) -> bool:
    f = m.file
    if not f or m.photo or m.sticker or m.voice or m.audio or m.gif:
        return False
    name = (f.name or "").lower()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    return bool(m.video) or (f.mime_type or "").startswith("video/") or ext in VIDEO_EXT or bool(_SPLIT.search(name))


def item_from_message(m: Message, channel_id: int) -> tuple[dict, "Parsed"]:
    f = m.file
    p = parse(f.name, m.message)
    return {
        "channel_id": channel_id, "msg_id": m.id, "posted_at": int(m.date.timestamp()),
        "file_name": f.name, "size": f.size, "mime": f.mime_type, "duration": int(f.duration or 0) if f.duration else None,
        "caption": (m.message or "")[:1000], "kind": p.kind, "raw_title": p.title or None,
        "title_key": None, "season": p.season, "episode": p.episode, "episode_end": p.episode_end, "year": p.year,
        "quality": p.quality, "source": p.source, "part": p.part, "part_total": p.part_total,
        "subs_he": int(p.subs_he), "dubbed": int(p.dubbed),
    }, p


def raw_key(p) -> str:
    return title_key(p.title) if p.title else ""
