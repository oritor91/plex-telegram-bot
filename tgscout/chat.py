"""Chat with the bot: Claude answers questions about what's on Telegram and in the library.

Claude can look things up (search, what's new, a show's episodes, follows, the queue). It can't download or
change anything itself: its two "offer" tools post the bot's usual cards and buttons, and the person taps.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

import anthropic

from .download import DriveStuck, destination, episodes_on_disk, guarded

log = logging.getLogger("tgscout.chat")

MODEL = "claude-opus-5-5"
MAX_STEPS = 8          # tool rounds per message
IDLE_RESET = 45 * 60   # a conversation older than this starts fresh
MAX_MESSAGES = 60      # then too: keeps requests small (history is append-only, never trimmed mid-conversation)

SYSTEM = """You are the chat side of Telegram Scout, a family's media helper. Scout watches Telegram channels \
(mostly Israeli shows and movies, posted with Hebrew or English names), keeps a catalog of every video post, and \
downloads into the family's Plex library. The person writes in Hebrew or English; answer in the language they used.

What you can do:
- Look things up with the tools: search Telegram, see what's new, list a show's posted episodes and which are \
already in the library, see followed shows and the download queue.
- Offer things with offer_downloads, offer_follow and show_queue. These post cards with buttons in the chat; the \
person taps to download, follow, pause or cancel. You never download or change anything yourself, so don't say \
you did.

Every reply ends with a short text answer to what they asked; cards never replace it. Offer cards when they ask \
to get, download, follow or manage something, or when the answer is "it's missing" and a card is the obvious next \
step; then say in a line what you offered. A question like "what do I have" or "what's new" gets a text answer \
first, and at most a short offer.

How to answer:
- Short and plain, like a text message. No markdown, no tables, no headings. A few lines at most; the cards carry \
the details.
- Use the tools before answering questions about what exists; don't guess from memory. If a search finds \
nothing, say so and suggest another spelling (Hebrew vs English names) instead of offering something unrelated.
- "Episode", "season" and "the new one" refer to what's posted. A show's newest season is the highest season \
number among its posts.
- When offering episodes, pick the best copy of each (1080p over 720p over 2160p, then the larger file) and offer \
only episodes not already in the library unless asked. Offer at most 10 at a time.
- Following a show downloads its new episodes automatically; following specific seasons limits that to those \
seasons."""


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


TOOLS = [
    {"name": "search_telegram", "strict": True,
     "description": "Search posts for a show or movie by name (Hebrew or English). Searches the catalog, the "
                    "channels marked for search and, if enabled, all of Telegram. Returns posts with item ids.",
     "input_schema": _obj({"query": {"type": "string"}}, ["query"])},
    {"name": "whats_new", "strict": True,
     "description": "Titles posted in the watched channels recently, newest first, with their episode ranges.",
     "input_schema": _obj({"days": {"type": "integer", "description": "1 to 30"}}, ["days"])},
    {"name": "title_episodes", "strict": True,
     "description": "Every catalogued post of one title (by title_key from another tool), and which season/episode "
                    "pairs are already in the library.",
     "input_schema": _obj({"title_key": {"type": "string"}}, ["title_key"])},
    {"name": "list_followed", "strict": True,
     "description": "Shows that download new episodes automatically, and which seasons.",
     "input_schema": _obj({}, [])},
    {"name": "queue_status", "strict": True,
     "description": "Downloads running, queued, paused, and those finished or failed in the last day.",
     "input_schema": _obj({}, [])},
    {"name": "offer_downloads", "strict": True,
     "description": "Post one card per item with a Download button. Nothing downloads until the person taps.",
     "input_schema": _obj({"item_ids": {"type": "array", "items": {"type": "integer"}}}, ["item_ids"])},
    {"name": "offer_follow", "strict": True,
     "description": "Post a button to follow a show: all seasons (empty list) or only the given seasons.",
     "input_schema": _obj({"title_key": {"type": "string"},
                           "seasons": {"type": "array", "items": {"type": "integer"}}}, ["title_key", "seasons"])},
    {"name": "show_queue", "strict": True,
     "description": "Post the download queue with pause / resume / cancel buttons.",
     "input_schema": _obj({}, [])},
]
OFFERS = {"offer_downloads", "offer_follow", "show_queue"}


@dataclass
class Conversation:
    messages: list = field(default_factory=list)
    at: float = field(default_factory=time.time)


def _ago(ts: int) -> str:
    s = time.time() - ts
    return "just now" if s < 120 else f"{int(s // 60)} min ago" if s < 3600 else f"{int(s // 3600)} h ago" if s < 86400 else f"{int(s // 86400)} d ago"


def _brief(v: dict) -> dict:
    """A post as the model sees it: compact, no captions or file paths."""
    t = v.get("title") or {}
    out = {"item_id": v["id"], "title": t.get("name") or v.get("raw_title") or v.get("file_name"),
           "title_key": v.get("title_key"), "kind": v["kind"], "season": v.get("season"), "episode": v.get("episode"),
           "episode_end": v.get("episode_end"), "year": v.get("year"), "quality": v.get("quality"),
           "size_gb": round((v.get("size") or 0) / 1e9, 2), "channel": v.get("channel"), "posted": _ago(v["posted_at"]),
           "in_library_folder": t.get("folder"), "matched": bool(t)}
    if v.get("subs_he"): out["hebrew_subs"] = True
    if v.get("dubbed"): out["dubbed"] = True
    if v.get("job"): out["download"] = v["job"]["state"]
    elif v.get("status") == "cancelled": out["download"] = "cancelled earlier"
    return {k: x for k, x in out.items() if x is not None}


class Chat:
    def __init__(self, sc, api_key: str):
        self.sc, self.cat = sc, sc.cat
        self.client = anthropic.AsyncAnthropic(api_key=api_key or None, max_retries=2, timeout=120)
        self.convos: dict[int, Conversation] = {}

    def reset(self, chat_id: int):
        self.convos.pop(chat_id, None)

    # --- read tools --------------------------------------------------------------------------
    async def _read(self, name: str, i: dict) -> str:
        sc, cat = self.sc, self.cat
        if name == "search_telegram":
            rows = await sc.search(str(i["query"])[:80])
            return json.dumps([_brief(v) for v in rows[:30]], ensure_ascii=False) or "[]"
        if name == "whats_new":
            groups = sc.fresh(max(1, min(30, int(i["days"]))))
            out = []
            for g in groups[:30]:
                eps = sorted({(x.get("season") or 1, x["episode"]) for x in g["items"] if x.get("episode") is not None})
                t = g["title"] or {}
                out.append({"title": t.get("name") or g["raw_title"], "title_key": g["title"] and g["key"],
                            "in_library": g["in_library"], "following": bool(t.get("follow")),
                            "episodes": [f"S{s:02}E{e:02}" for s, e in eps][-12:], "posts": len(g["items"]),
                            "latest": _ago(g["latest"])})
            return json.dumps(out, ensure_ascii=False)
        if name == "title_episodes":
            t = cat.title(str(i["title_key"]))
            if not t:
                return "No title with that title_key. Use title_key exactly as another tool returned it."
            rows = cat.q("SELECT * FROM items WHERE title_key=? ORDER BY season, episode, posted_at DESC LIMIT 200", t["title_key"])
            have: set = set()
            if t["kind"] == "show" and rows:
                try:
                    have = await guarded(episodes_on_disk, destination(sc.s, t, rows[0]).parent.parent, timeout=20)
                except (DriveStuck, ValueError):
                    pass
            return json.dumps({"title": t["name"], "other_name": t["name_alt"], "kind": t["kind"], "year": t["year"],
                               "in_library_folder": t["folder"], "following": bool(t["follow"]),
                               "following_seasons": t.get("follow_seasons") or ("all" if t["follow"] else None),
                               "in_library": [f"S{s:02}E{e:02}" for s, e in sorted(have)],
                               "posts": [_brief(sc.view_item(r, t)) for r in rows]}, ensure_ascii=False)
        if name == "list_followed":
            return json.dumps([{"title": t["name"], "title_key": t["title_key"], "seasons": t.get("follow_seasons") or "all"}
                               for t in cat.followed()], ensure_ascii=False)
        if name == "queue_status":
            jobs = cat.q("""SELECT * FROM jobs WHERE state IN ('queued','running','paused') OR finished_at>?
                            ORDER BY id DESC LIMIT 30""", int(time.time()) - 86400)
            out = []
            for j in jobs:
                v = _brief(sc.view_item(cat.item(j["item_id"])))
                out.append({"title": v["title"], "season": v.get("season"), "episode": v.get("episode"), "state": j["state"],
                            "percent": round(100 * j["bytes"] / j["total"]) if j["total"] else 0, "error": j["error"]})
            return json.dumps(out, ensure_ascii=False) or "[]"
        raise ValueError(f"unknown tool {name}")

    # --- the loop ------------------------------------------------------------------------------
    async def ask(self, chat_id: int, text: str, offer) -> str:
        """offer(name, input) posts cards/buttons and returns a short description for the model."""
        c = self.convos.get(chat_id)
        if not c or time.time() - c.at > IDLE_RESET or len(c.messages) > MAX_MESSAGES:
            c = self.convos[chat_id] = Conversation()
        c.at = time.time()
        c.messages.append({"role": "user", "content": text[:2000]})
        offered = False
        for _ in range(MAX_STEPS):
            try:
                resp = await self.client.beta.messages.create(
                    model=MODEL,
                    max_tokens=16000,
                    output_config={"effort": "low"},  # chat: quick and cheap
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",  # on a policy decline the API retries on another model in the same call
                    system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
                    cache_control={"type": "ephemeral"},  # also cache the conversation so tool rounds reuse it
                    tools=TOOLS,
                    messages=c.messages,
                )
            except anthropic.RateLimitError:
                self.reset(chat_id)  # never leave history half-way through a tool round
                return "Too many questions at once; try again in a minute."
            except anthropic.APIStatusError as e:
                log.error("claude error %s: %s", e.status_code, e.message)
                self.reset(chat_id)
                return "I couldn't reach Claude just now. Try again in a bit."
            except anthropic.APIConnectionError:
                self.reset(chat_id)
                return "No connection to Claude right now."
            log.info("claude usage: in=%s cached=%s out=%s", resp.usage.input_tokens,
                     resp.usage.cache_read_input_tokens, resp.usage.output_tokens)
            c.messages.append({"role": "assistant", "content": resp.content})  # whole content, append-only
            text_out = "\n".join(b.text for b in resp.content if b.type == "text").strip()
            if resp.stop_reason == "refusal":
                self.reset(chat_id)
                return "Sorry, I can't help with that one."
            if resp.stop_reason == "pause_turn":
                continue
            uses = [b for b in resp.content if b.type == "tool_use"]
            if not uses:
                return text_out or ("" if offered else "I'm not sure what to say to that. Try asking about a show or movie.")
            results = []
            for u in uses:
                try:
                    if u.name in OFFERS:
                        content, offered = await offer(u.name, u.input), True
                    else:
                        content = await self._read(u.name, u.input)
                    results.append({"type": "tool_result", "tool_use_id": u.id, "content": content})
                except Exception as e:  # noqa: BLE001  a failed tool is reported to the model, not dropped
                    log.warning("tool %s failed: %s", u.name, e)
                    results.append({"type": "tool_result", "tool_use_id": u.id, "content": str(e)[:300], "is_error": True})
            c.messages.append({"role": "user", "content": results})
        return "That took too many steps; try asking more specifically."
