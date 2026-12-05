"""Helpers for the Home OS front end: sessions, buttons, text splitting, addressing."""
from __future__ import annotations

import secrets
from collections import OrderedDict


class HomeOSError(Exception):
    pass


class Sessions:
    """One Ask session per (chat, user), forgotten after `idle` seconds of silence."""

    def __init__(self, idle: float = 45 * 60):
        self.idle = idle
        self._s: dict[tuple[int, int], tuple[str, float]] = {}

    def get(self, chat: int, user: int, now: float) -> str | None:
        hit = self._s.get((chat, user))
        if not hit:
            return None
        session, last = hit
        if now - last > self.idle:
            del self._s[(chat, user)]
            return None
        return session

    def set(self, chat: int, user: int, session: str, now: float) -> None:
        self._s[(chat, user)] = (session, now)

    def reset(self, chat: int, user: int) -> None:
        self._s.pop((chat, user), None)


class Buttons:
    """Payloads behind inline buttons, keyed by a short token; the oldest fall off past `cap`."""

    def __init__(self, cap: int = 500):
        self.cap = cap
        self._p: OrderedDict[str, dict] = OrderedDict()
        self._claimed: set[str] = set()

    def put(self, payload: dict) -> str:
        key = secrets.token_urlsafe(6)  # 8 url-safe chars
        while key in self._p:
            key = secrets.token_urlsafe(6)
        self._p[key] = payload
        while len(self._p) > self.cap:
            old, _ = self._p.popitem(last=False)
            self._claimed.discard(old)
        return key

    def claim(self, key: str) -> dict | None:
        if key not in self._p or key in self._claimed:
            return None
        self._claimed.add(key)
        return self._p[key]

    def release(self, key: str) -> None:
        self._claimed.discard(key)

    def done(self, key: str) -> None:
        self._p.pop(key, None)
        self._claimed.discard(key)


def split_text(text: str, limit: int = 4000) -> list[str]:
    if not text or not text.strip():
        return ["(no answer)"]
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            parts.append(text[:limit])
            text = text[limit:]
        else:
            parts.append(text[:cut])
            text = text[cut + 1:]
    parts.append(text)
    return parts


def addressed(text: str | None, chat_type: str, chat_id: int, family_chat: int,
              bot_username: str, reply_to_bot: bool) -> str | None:
    """The text meant for the bot, or None when the message isn't for it."""
    if not text:
        return None
    if chat_type == "private":
        return text.strip()
    if family_chat and chat_id == family_chat:
        mention = f"@{bot_username}"
        if mention.lower() in text.lower() or reply_to_bot:
            lower, i = text.lower(), text.lower().find(mention.lower())
            if i >= 0:
                text = text[:i] + text[i + len(mention):]
            return text.strip()
    return None


def proposal_rows(proposals: list[dict], owner: str, session: str, put) -> list[list[tuple[str, str]]]:
    """Button rows of (label, key). Every payload also lists "group", all keys of the message,
    so using one button can retire its siblings (payloads are stored by reference)."""
    keys: list[str] = []
    payloads: list[dict] = []

    def key(ids: list[str]) -> str:
        payload = {"k": "ask", "owner": owner, "session": session, "ids": ids}
        k = put(payload)
        keys.append(k)
        payloads.append(payload)
        return k

    all_ids = [p["id"] for p in proposals]
    if len(proposals) == 1:
        rows = [[("✅ Yes", key(all_ids)), ("No", key([]))]]
    else:
        rows = [[(str(p.get("summary", ""))[:40], key([p["id"]]))] for p in proposals]
        rows.append([("All", key(all_ids)), ("None", key([]))])
    for payload in payloads:
        payload["group"] = list(keys)
    return rows
