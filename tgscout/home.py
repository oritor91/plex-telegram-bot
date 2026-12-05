"""Helpers for the Home OS front end: sessions, buttons, text splitting, addressing."""
from __future__ import annotations

import asyncio
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass

import aiohttp


class HomeOSError(Exception):
    pass


class HomeOS:
    """Client for Home OS's Telegram routes (Bearer token + x-profile on every call)."""

    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.token = token
        self._http: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._http and not self._http.closed:
            await self._http.close()

    async def _request(self, method: str, path: str, profile: str, *, timeout: float = 30,
                       json: dict | None = None, data: bytes | None = None,
                       content_type: str | None = None) -> dict:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        headers = {"Authorization": f"Bearer {self.token}", "x-profile": profile}
        if content_type:
            headers["Content-Type"] = content_type
        try:
            async with self._http.request(method, self.url + path, headers=headers, json=json, data=data,
                                          timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                try:
                    payload = await r.json(content_type=None)
                except ValueError:
                    payload = None
                if r.status >= 400:
                    msg = payload.get("error") if isinstance(payload, dict) else None
                    raise HomeOSError(str(msg or f"Home OS answered {r.status}"))
                return payload if isinstance(payload, dict) else {}
        except (aiohttp.ClientError, TimeoutError) as e:
            raise HomeOSError(f"Home OS isn't answering: {e or type(e).__name__}") from e

    async def call(self, method: str, path: str, profile: str, body: dict | None = None) -> dict:
        return await self._request(method, path, profile, json=body)

    async def chat(self, profile: str, session: str | None, text: str) -> dict:
        return await self._request("POST", "/api/telegram/agent/chat", profile, timeout=120,
                                   json={"session": session, "text": text})

    async def confirm(self, profile: str, session: str, approved: list[str]) -> dict:
        return await self._request("POST", "/api/telegram/agent/confirm", profile, timeout=120,
                                   json={"session": session, "approved": approved})

    async def action(self, profile: str, action: str) -> str:
        r = await self._request("POST", "/api/telegram/agent/action", profile, timeout=120,
                                json={"action": action})
        return r.get("text", "")

    async def stt(self, profile: str, audio: bytes) -> str:
        r = await self._request("POST", "/api/telegram/stt", profile, data=audio, content_type="audio/ogg")
        return r.get("text", "")


class Sessions:
    """One Ask session per (chat, user), forgotten after `idle` seconds of silence.

    Updates run concurrently, so a person's Ask turns in a chat are serialised with lock(), and reset()
    bumps a generation: a set() made for an older generation (a call that was in flight) is dropped."""

    def __init__(self, idle: float = 45 * 60):
        self.idle = idle
        self._s: dict[tuple[int, int], tuple[str, float]] = {}
        self._gen: dict[tuple[int, int], int] = {}
        self._locks: dict[tuple[int, int], asyncio.Lock] = {}

    def lock(self, chat: int, user: int) -> asyncio.Lock:
        return self._locks.setdefault((chat, user), asyncio.Lock())

    def generation(self, chat: int, user: int) -> int:
        return self._gen.get((chat, user), 0)

    def get(self, chat: int, user: int, now: float) -> str | None:
        hit = self._s.get((chat, user))
        if not hit:
            return None
        session, last = hit
        if now - last > self.idle:
            del self._s[(chat, user)]
            return None
        return session

    def set(self, chat: int, user: int, session: str, now: float, gen: int | None = None) -> None:
        if gen is not None and gen != self.generation(chat, user):
            return  # reset (or switched) while this turn was in flight
        self._s[(chat, user)] = (session, now)

    def reset(self, chat: int, user: int) -> None:
        self._s.pop((chat, user), None)
        self._gen[(chat, user)] = self.generation(chat, user) + 1


async def ask_turn(sessions: Sessions, homeos: "HomeOS", profile: str, chat: int, user: int, text: str,
                   clock=time.time) -> tuple[dict, str | None]:
    """One Ask turn: this person's turns in this chat run one after another, each continuing the last one's session."""
    async with sessions.lock(chat, user):
        gen = sessions.generation(chat, user)
        session = sessions.get(chat, user, clock())
        r = await homeos.chat(profile, session, text)
        session = r.get("session") or session
        if session:
            sessions.set(chat, user, session, clock(), gen)
        return r, session


class Buttons:
    """Payloads behind inline buttons, keyed by a short token; the oldest fall off past `cap`."""

    def __init__(self, cap: int = 500):
        self.cap = cap
        self._p: OrderedDict[str, dict] = OrderedDict()
        self._claimed: set[str] = set()
        self._done: OrderedDict[str, None] = OrderedDict()  # recently used up, to say "Already answered"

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
        if self._p.pop(key, None) is not None:
            self._done[key] = None
            while len(self._done) > self.cap:
                self._done.popitem(last=False)
        self._claimed.discard(key)

    def answered(self, key: str) -> bool:
        """True while a tap on it is in flight or after it was used up (vs. never known / fallen off)."""
        return key in self._claimed or key in self._done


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


MAX_VOICE_SECONDS = 120
VOICE_TOO_LONG = "That's over 2 minutes; send a shorter one."


def voice_verdict(duration: int | None, chat_type: str, chat_id: int, family_chat: int, reply_to_bot: bool) -> str:
    """What to do with a voice note: "ignore" (not for the bot), "too_long" or "transcribe"."""
    # A voice note has no text, so only private chat or a reply to the bot addresses it (placeholder text stands in).
    if addressed("voice", chat_type, chat_id, family_chat, "", reply_to_bot) is None:
        return "ignore"
    return "too_long" if (duration or 0) > MAX_VOICE_SECONDS else "transcribe"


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
        rows = [[(str(p.get("summary") or "Do it")[:40], key([p["id"]]))] for p in proposals]
        rows.append([("All", key(all_ids)), ("None", key([]))])
    for payload in payloads:
        payload["group"] = list(keys)
    return rows


def alert_rows(buttons, put) -> list[list[tuple[str, str]]] | None:
    """Button rows of (label, key) for a Home OS alert: [[{label, action}]]. A discuss:<session> action
    switches the tapper's Ask session; every other action is run in Home OS as the tapper. Raises ValueError."""
    if buttons is None:
        return None
    if not isinstance(buttons, list):
        raise ValueError("buttons must be a list of rows")
    rows = []
    for row in buttons:
        if not isinstance(row, list):
            raise ValueError("buttons must be a list of rows")
        out = []
        for b in row:
            label, action = (b.get("label"), b.get("action")) if isinstance(b, dict) else (None, None)
            if not (isinstance(label, str) and label and isinstance(action, str) and action):
                raise ValueError("each button needs a label and an action")
            if action.startswith("discuss:"):
                payload = {"k": "discuss", "session": action[len("discuss:"):]}
            else:
                payload = {"k": "act", "action": action}
            out.append((label, put(payload)))
        rows.append(out)
    return rows or None


def answer_parts(r: dict, profile: str, session: str | None, put) -> tuple[list[str], list[list[tuple[str, str]]] | None]:
    """A Home OS reply as message parts, plus proposal button rows for the last part (None without proposals)."""
    parts = split_text(r.get("text") or "")
    proposals = [p for p in (r.get("proposals") or []) if isinstance(p, dict) and p.get("id")]
    rows = proposal_rows(proposals, profile, session, put) if proposals and session else None
    return parts, rows


@dataclass
class Tap:
    """What the bot should do after an h:<key> button tap."""
    toast: str = ""              # callback answer text
    alert: bool = False          # show the toast as a pop-up
    drop_keyboard: bool = False  # remove the buttons from the tapped message
    append: str = ""             # add this line to the tapped message (an alert's action outcome)
    answer: dict | None = None   # a Home OS reply to send (after a confirm)
    session: str | None = None   # its session
    say: str = ""                # a plain reply


async def resolve_tap(key: str, buttons: Buttons, homeos: HomeOS, sessions: Sessions, profile: str,
                      chat: int, user: int, now: float) -> Tap:
    """Run a tap on a Home OS button as `profile`. Home OS itself refuses the wrong person; then the
    button is released so its owner can still use it."""
    p = buttons.claim(key)
    if p is None:
        return Tap(toast="Already answered" if buttons.answered(key) else "That button expired")
    kind = p.get("k")
    try:
        if kind == "ask":
            async with sessions.lock(chat, user):
                gen = sessions.generation(chat, user)
                r = await homeos.confirm(profile, p["session"], p["ids"])
                for k in {key, *(p.get("group") or [])}:
                    buttons.done(k)
                session = r.get("session") or p["session"]
                sessions.set(chat, user, session, now, gen)
            return Tap(drop_keyboard=True, answer=r, session=session)
        if kind == "act":
            text = await homeos.action(profile, p["action"])
            buttons.done(key)
            return Tap(append=f"\n— {profile.capitalize()}: {text or 'Done.'}")
        if kind == "discuss":
            buttons.release(key)  # either parent can tap it, any number of times
            sessions.reset(chat, user)  # a switch: a turn still in flight must not put its session back
            sessions.set(chat, user, p["session"], now)
            return Tap(say="Go ahead, I'm listening.")
    except HomeOSError as e:
        buttons.release(key)
        owner = p.get("owner")
        if kind == "ask" and owner and owner != profile:
            return Tap(toast=f"Only {owner.capitalize()} can answer this", alert=True)
        return Tap(toast=str(e)[:190], alert=True)
    buttons.done(key)
    return Tap(toast="That button expired")


class Ack:
    """Answers a button tap exactly once. Telegram refuses answers that come too late (~15 s), and Home OS can
    take up to 2 minutes, so a "Working…" toast goes out after `after` seconds; the real outcome then has to be
    sent as a message (finish() returns False)."""

    def __init__(self, answer, after: float = 5.0):
        self._answer = answer  # async (text: str | None, show_alert: bool) -> None
        self.after = after
        self._done = False
        self._timer: asyncio.Task | None = None

    def start(self) -> None:
        self._timer = asyncio.create_task(self._early())

    async def _early(self) -> None:
        await asyncio.sleep(self.after)
        await self._send("Working…", False)

    async def _send(self, text: str | None, alert: bool) -> bool:
        if self._done:
            return False
        self._done = True
        try:
            await self._answer(text, alert)
            return True
        except Exception:  # noqa: BLE001  (query too old: the caller says it in a message)
            return False

    async def finish(self, text: str | None, alert: bool = False) -> bool:
        """Answer with the outcome; False when the tap was already answered or the answer failed."""
        if self._timer:
            self._timer.cancel()
        return await self._send(text, alert)
