"""The Telegram bot: a thin, whitelisted remote for the scout.

Send it a t.me link (one per line) or forward a video, and it shows what it understood
with Download / Follow buttons. /new /search /follow /queue /shows /notify /poll.
"""
from __future__ import annotations

import html
import logging
import os
import re
import time

from telegram import BotCommand, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler,
                          filters)

log = logging.getLogger("tgscout.bot")
LINK = re.compile(r"https?://(?:t\.me|telegram\.me)/(?:(?P<c>c)/)?(?P<chat>[\w\d]+)/(?:\d+/)?(?P<msg>\d+)")


def _se(it: dict) -> str:
    if it.get("episode") is None:
        return str(it.get("year") or "")
    s = f"S{(it.get('season') or 1):02}E{it['episode']:02}"
    return s + (f"-E{it['episode_end']:02}" if it.get("episode_end") else "")


def _name(it: dict) -> str:
    return (it.get("title") or {}).get("name") or it.get("raw_title") or it.get("file_name") or "?"


def _bar(done: int, total: int, width=12) -> str:
    f = int(width * done / total) if total else 0
    return "▓" * f + "░" * (width - f) + f" {100 * done // total if total else 0}%"


def _card(it: dict) -> tuple[str, Kb]:
    size = f"{(it.get('size') or 0) / 1e9:.2f} GB"
    bits = [b for b in (it.get("quality"), size, "מתורגם" if it.get("subs_he") else None,
                        "מדובב" if it.get("dubbed") else None) if b]
    t = it.get("title")
    if t and t.get("follow") and t.get("follow_seasons"):
        bits.append("following S" + ", S".join(f"{int(x):02}" for x in t["follow_seasons"].split(",")))
    where = (f"→ {html.escape(t['folder'])}" if t and t.get("folder") else "→ new in Plex") if t else "⚠️ not matched to a title"
    text = f"<b>{html.escape(_name(it))}</b> {_se(it)}\n{' · '.join(bits)}\n{where}"
    rows = []
    if t:
        rows.append([Btn("⬇️ Download", callback_data=f"dl:{it['id']}"),
                     Btn("⭐ Unfollow" if t.get("follow") else "☆ Follow", callback_data=f"fo:{it['id']}")])
        if t.get("kind") == "show" and it.get("season") is not None and not t.get("follow"):
            rows.append([Btn(f"☆ Follow S{it['season']:02} only", callback_data=f"fs:{it['id']}")])
    else:
        rows.append([Btn("➕ New show", callback_data=f"mk:{it['id']}:show"),
                     Btn("➕ New movie", callback_data=f"mk:{it['id']}:movie")])
    if it.get("job"):
        text += f"\nJob: {it['job']['state']}"
    return text, Kb(rows)


async def start_bot(sc) -> Application:
    s, cat = sc.s, sc.cat
    app = Application.builder().token(s.bot_token).build()
    allowed = set(s.allowed_users)
    chat = None
    if s.anthropic_key:
        from .chat import Chat
        chat = Chat(sc, s.anthropic_key)

    def guard(fn):
        async def inner(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
            uid = update.effective_user.id if update.effective_user else None
            if uid not in allowed:
                log.warning("refused user %s", uid)
                if update.effective_message and update.effective_chat and update.effective_chat.type == "private":
                    await update.effective_message.reply_text(f"Not allowed. Your id is {uid}.")
                return
            try:
                await fn(update, ctx)
            except Exception as e:  # noqa: BLE001
                log.exception("bot handler failed")
                await update.effective_message.reply_text(f"Something went wrong: {str(e)[:200]}")
        return inner

    async def send_cards(update: Update, items: list[dict], empty="Nothing found."):
        if not items:
            return await update.effective_message.reply_text(empty)
        for it in items[:10]:
            text, kb = _card(it)
            await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb)

    async def resolve_links(text: str) -> list[dict]:
        out = []
        for m in LINK.finditer(text):
            chat = int("-100" + m["chat"]) if m["c"] else m["chat"]
            msg = await sc.client.get_messages(chat, ids=int(m["msg"]))
            if not msg:
                continue
            from telethon.utils import get_peer_id
            cid = get_peer_id(msg.peer_id)
            if not cat.one("SELECT 1 FROM channels WHERE id=?", cid):
                ent = await sc.client.get_entity(msg.peer_id)
                cat.upsert_channel(cid, f"@{ent.username}" if getattr(ent, "username", None) else str(cid), getattr(ent, "title", ""))
                cat.x("UPDATE channels SET enabled=0 WHERE id=? AND last_msg_id=0", cid)
            if it := await sc.ingest(msg, cid, auto=False):
                out.append(sc.view_item(it))
        return out

    @guard
    async def on_text(update: Update, ctx):
        text_in = update.message.text or ""
        items = await resolve_links(text_in)
        bare = re.findall(r"https?://t\.me/(?:s/)?([A-Za-z][\w]{3,})/?(?:\s|$)", text_in + " ")
        if bare and not items:
            return await update.message.reply_text(
                f"Watch @{bare[0]} for new shows and movies?",
                reply_markup=Kb([[Btn("👁 Watch this channel", callback_data=f"wn:{bare[0]}")]]))
        if not items and chat and text_in.strip() and not text_in.startswith("/"):
            return await ask_claude(update, ctx, text_in)
        if not items:
            return await update.message.reply_text("Send me t.me links (one per line), forward a video, or try /new.")
        await send_cards(update, items)

    async def ask_claude(update: Update, ctx, text: str):
        cid = update.effective_chat.id
        await ctx.bot.send_chat_action(cid, "typing")

        async def offer(name: str, i: dict) -> str:
            if name == "show_queue":
                await ctx.bot.send_message(cid, queue_text(), parse_mode="HTML", reply_markup=queue_kb())
                return "Posted the queue with pause/resume/cancel buttons."
            if name == "offer_downloads":
                ids = [int(x) for x in i["item_ids"]][:10]
                posted, skipped = [], []
                for iid in ids:
                    it = cat.item(iid)
                    if not it or not it["title_key"]:
                        skipped.append(iid)
                        continue
                    text_c, kb = _card(sc.view_item(it))
                    await ctx.bot.send_message(cid, text_c, parse_mode="HTML", reply_markup=kb)
                    posted.append(iid)
                note = f"Posted {len(posted)} card(s) with Download buttons."
                return note + (f" Not posted (unknown or not matched to a title): {skipped}." if skipped else "")
            if name == "offer_follow":
                t = cat.title(str(i["title_key"]))
                if not t or t["kind"] != "show":
                    raise ValueError("No show with that title_key")
                any_item = cat.one("SELECT id FROM items WHERE title_key=? ORDER BY posted_at DESC LIMIT 1", t["title_key"])
                if not any_item:
                    raise ValueError("That show has no posts yet")
                seasons = sorted({int(x) for x in i.get("seasons") or [] if 0 <= int(x) < 100})
                label = f"☆ Follow {t['name']}" + (f" · season{'s' if len(seasons) > 1 else ''} {', '.join(map(str, seasons))}" if seasons else " · all seasons")
                await ctx.bot.send_message(cid, label[2:] + "?", reply_markup=Kb([[Btn(label, callback_data=f"fz:{any_item['id']}:{','.join(map(str, seasons))}")]]))
                return "Posted a Follow button."
            raise ValueError(f"unknown offer {name}")

        reply = await chat.ask(cid, text, offer)
        if reply.strip():
            await update.message.reply_text(reply[:4000])

    @guard
    async def on_forward(update: Update, ctx):
        """A forwarded video: find the original post through the user account."""
        origin = update.message.forward_origin
        items = []
        if origin and getattr(origin, "chat", None) and getattr(origin, "message_id", None):
            cid = origin.chat.id
            msg = await sc.client.get_messages(cid, ids=origin.message_id)
            if msg:
                if not cat.one("SELECT 1 FROM channels WHERE id=?", cid):
                    cat.upsert_channel(cid, f"@{origin.chat.username}" if origin.chat.username else str(cid), origin.chat.title or "")
                    cat.x("UPDATE channels SET enabled=0 WHERE id=? AND last_msg_id=0", cid)
                if it := await sc.ingest(msg, cid, auto=False):
                    items.append(sc.view_item(it))
        if not items:  # hidden origin: the video also sits in my own chat with the bot
            me_bot = await ctx.bot.get_me()
            size = (update.message.video or update.message.document).file_size
            async for m in sc.client.iter_messages(me_bot.username, limit=15):
                if m.file and m.file.size == size:
                    cid = (await sc.client.get_input_entity(me_bot.username)).user_id
                    cat.upsert_channel(cid, f"@{me_bot.username}", "Forwarded to bot")
                    cat.x("UPDATE channels SET enabled=0 WHERE id=?", cid)
                    if it := await sc.ingest(m, cid, auto=False):
                        items.append(sc.view_item(it))
                    break
        await send_cards(update, items, "I couldn't reach that video. Send the t.me link instead.")
        await offer_watch(update, origin)

    async def offer_watch(update: Update, origin):
        chat = getattr(origin, "chat", None) if origin else None
        if not chat or chat.type not in ("channel", "supergroup", "group"):
            return
        row = cat.one("SELECT enabled FROM channels WHERE id=?", chat.id)
        if row and row["enabled"]:
            return
        await update.effective_message.reply_text(
            f"Watch <b>{html.escape(chat.title or str(chat.id))}</b> for new shows and movies?", parse_mode="HTML",
            reply_markup=Kb([[Btn("👁 Watch this channel", callback_data=f"wa:{chat.id}")]]))

    @guard
    async def on_forward_other(update: Update, ctx):
        """Any other forwarded post (text, photo): the only useful thing is to offer watching its channel."""
        await offer_watch(update, update.message.forward_origin)

    @guard
    async def cmd_watch(update: Update, ctx):
        ref = " ".join(ctx.args).strip()
        if not ref:
            return await update.message.reply_text(
                "Usage: /watch @channel or a t.me link.\nOr forward me any post from the channel, or open /channels → Browse.")
        m = re.match(r"https?://t\.me/(?:s/)?([\w\d_]+)/?$", ref)
        ch = await sc.add_channel(f"@{m.group(1)}" if m else ref)
        await update.message.reply_text(f"👁 Watching {ch['title']}. Reading its recent posts now; try /new in a minute.")

    # Night watch lives in Home OS: listen to the kids' rooms for a few hours while Ori is out (Home OS pushes alerts).
    homeos = os.environ.get("HOMEOS_URL", "http://10.100.102.113:3100")

    async def homeos_call(method: str, path: str, body: dict | None = None) -> dict:
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.request(method, homeos + path, json=body, headers={"x-profile": "ori"}) as r:
                data = await r.json(content_type=None)
                if r.status >= 400:
                    raise RuntimeError(data.get("error") or f"Home OS said {r.status}")
                return data

    def hm(ms) -> str:
        import datetime
        return datetime.datetime.fromtimestamp(ms / 1000).strftime("%H:%M")

    @guard
    async def cmd_nightwatch(update: Update, ctx):
        arg = " ".join(ctx.args).strip().lower()
        if arg in ("off", "stop"):
            await homeos_call("DELETE", "/api/nightwatch")
            return await update.message.reply_text("🌙 Night watch is off.")
        if arg in ("+1", "+1h", "more", "extend"):
            st = await homeos_call("POST", "/api/nightwatch/extend", {"minutes": 60})
            return await update.message.reply_text(f"🌙 Watching until {hm(st['until'])}.")
        if arg in ("", "status", "?"):
            st = await homeos_call("GET", "/api/nightwatch")
            if not st["armed"]:
                return await update.message.reply_text(
                    "🌙 Night watch is off.\n/nightwatch 3 — listen for 3 hours\n/nightwatch 23:30 — until a time\n/nightwatch +1 · /nightwatch off")
            ups = [e for e in st["episodes"] if not st["since"] or e["start"] >= st["since"]]
            return await update.message.reply_text(
                f"🌙 Watching until {hm(st['until'])}. " + (f"{len(ups)} wake-up(s) so far, {len(st['alerts'])} alert(s)." if ups else "All quiet so far."))
        body = {"until": arg} if re.fullmatch(r"\d{1,2}:\d{2}", arg) else {"hours": float(arg.rstrip("h"))} if re.fullmatch(r"\d+(\.\d+)?h?", arg) else None
        if body is None:
            return await update.message.reply_text("Usage: /nightwatch 3 (hours) · /nightwatch 23:30 · /nightwatch +1 · /nightwatch off")
        st = await homeos_call("POST", "/api/nightwatch", body)
        await update.message.reply_text(f"🌙 Night watch on until {hm(st['until'])}. You'll get a push only if it's a rough night.")

    def channels_view(browse: list[dict] | None = None):
        rows = cat.q("""SELECT c.*, COUNT(i.id) n FROM channels c LEFT JOIN items i ON i.channel_id=c.id
                        WHERE c.enabled=1 OR c.last_msg_id>0 GROUP BY c.id ORDER BY c.enabled DESC, c.title""")
        kb = [[Btn(("✅ " if r["enabled"] else "⏸ ") + (r["title"] or r["ref"])[:30] + f" · {r['n']}", callback_data=f"ch:{r['id']}")]
              for r in rows[:20]]
        if browse is not None:
            kb += [[Btn("➕ " + d["title"][:34], callback_data=f"wa:{d['id']}")] for d in browse[:15]]
            text = "Tap a channel to pause/resume it, or ➕ to start watching one you're in."
        else:
            kb.append([Btn("➕ Browse my channels", callback_data="br")])
            text = "Watched channels (tap to pause/resume):" if rows else "Not watching any channels yet."
        return text, Kb(kb)

    @guard
    async def cmd_channels(update: Update, ctx):
        text, kb = channels_view()
        await update.message.reply_text(text, reply_markup=kb)

    @guard
    async def cmd_new(update: Update, ctx):
        groups = sc.fresh(int(ctx.args[0]) if ctx.args and ctx.args[0].isdigit() else 2)
        if not groups:
            return await update.message.reply_text("Nothing new in the watched channels.")
        lines = []
        for g in groups[:25]:
            eps = sorted({_se(i) for i in g["items"] if "episode" in i and i.get("episode") is not None})
            name = (g["title"] or {}).get("name") or g["raw_title"] or "?"
            star = "⭐ " if g["title"] and g["title"]["follow"] else ""
            lib = " 📚" if g["in_library"] else ""
            lines.append(f"{star}<b>{html.escape(name)}</b>{lib} {', '.join(eps[:6])}{'…' if len(eps) > 6 else ''}")
        await update.message.reply_text("\n".join(lines) + "\n\n/search &lt;name&gt; for buttons", parse_mode="HTML")

    @guard
    async def cmd_search(update: Update, ctx):
        q = " ".join(ctx.args)
        if not q:
            return await update.message.reply_text("Usage: /search פאודה")
        await update.message.reply_text(f"Searching Telegram for “{q}”…")
        await send_cards(update, await sc.search(q))

    @guard
    async def cmd_follow(update: Update, ctx):
        text, kb = follow_list()
        await update.message.reply_text(text, reply_markup=kb)

    def _seasons_label(t: dict) -> str:
        fs = t.get("follow_seasons")
        return "all seasons" if not fs else "season" + ("s " if "," in fs else " ") + ", ".join(fs.split(","))

    def follow_list():
        rows = cat.q("SELECT rowid AS id, * FROM titles WHERE follow=1 ORDER BY name")
        if not rows:
            return "Not following anything. Tap ☆ Follow on a card, or ask me in plain words.", None
        return "Following (tap one to change it):", Kb([[Btn(f"★ {r['name']} · {_seasons_label(r)}", callback_data=f"fm:{r['id']}")] for r in rows])

    def follow_manage(rid: int):
        t = cat.one("SELECT rowid AS id, * FROM titles WHERE rowid=?", rid)
        posted = sorted({r["s"] for r in cat.q("SELECT DISTINCT COALESCE(season, 1) s FROM items WHERE title_key=? AND episode IS NOT NULL", t["title_key"])})
        picked = {int(x) for x in (t["follow_seasons"] or "").split(",") if x}
        on = bool(t["follow"])
        chips = [Btn(("✅ " if on and not picked else "") + "All", callback_data=f"ft:{rid}:all")]
        chips += [Btn(("✅ " if on and s in picked else "") + f"S{s:02}", callback_data=f"ft:{rid}:{s}") for s in posted]
        rows = [chips[i:i + 5] for i in range(0, len(chips), 5)]
        rows.append([Btn("⬇️ Get missing now", callback_data=f"ft:{rid}:fill"),
                     Btn("✖ Stop following" if on else "☆ Follow", callback_data=f"ft:{rid}:{'off' if on else 'all'}")])
        rows.append([Btn("‹ Back", callback_data="fl")])
        state = f"Following · {_seasons_label(t)}" if on else "Not following"
        return f"{t['name']}\n{state}\nTap seasons to choose which download by themselves.", Kb(rows)

    def queue_jobs():
        return cat.q("""SELECT * FROM jobs WHERE state IN ('queued','running','paused') OR finished_at>?
                        ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 WHEN 'paused' THEN 2 ELSE 3 END, id DESC
                        LIMIT 12""", int(time.time()) - 3600)

    def queue_text():
        jobs = queue_jobs()
        if not jobs:
            return "Queue is empty."
        icon = {"queued": "⏳", "running": "⬇️", "paused": "⏸", "done": "✅", "failed": "❌", "cancelled": "✖️"}
        out = []
        for n, j in enumerate(jobs, 1):
            it = sc.view_item(cat.item(j["item_id"]))
            line = f"{n}. {icon.get(j['state'], '•')} {html.escape(_name(it))} {_se(it)}"
            if j["state"] in ("running", "paused"):
                line += f"\n    {_bar(j['bytes'], j['total'])}"
            if j["error"]:
                line += f"\n    <i>{html.escape(j['error'][:80])}</i>"
            out.append(line)
        return "\n".join(out)

    def queue_kb():
        """One row per active job (pause/resume, cancel), then all-at-once and refresh."""
        rows = []
        for n, j in enumerate(queue_jobs(), 1):
            if j["state"] in ("running", "queued"):
                rows.append([Btn(f"{n}. ⏸ Pause", callback_data=f"jp:{j['id']}"), Btn(f"{n}. ✖ Cancel", callback_data=f"jc:{j['id']}")])
            elif j["state"] in ("paused", "failed"):
                rows.append([Btn(f"{n}. ▶ Resume", callback_data=f"jr:{j['id']}"), Btn(f"{n}. ✖ Cancel", callback_data=f"jc:{j['id']}")])
        rows.append([Btn("⏸ Pause all", callback_data="ja:pause"), Btn("▶ Resume all", callback_data="ja:resume"),
                     Btn("🔄", callback_data="q")])
        return Kb(rows)

    @guard
    async def cmd_queue(update: Update, ctx):
        await update.message.reply_text(queue_text(), parse_mode="HTML", reply_markup=queue_kb())

    @guard
    async def cmd_shows(update: Update, ctx):
        rows = cat.q("SELECT name, follow FROM titles WHERE kind='show' AND folder IS NOT NULL ORDER BY name")
        await update.message.reply_text("\n".join(("⭐ " if r["follow"] else "• ") + r["name"] for r in rows) or "No shows yet")

    @guard
    async def cmd_notify(update: Update, ctx):
        text = " ".join(ctx.args)
        if not text or not s.announce_chat:
            return await update.message.reply_text("Usage: /notify <message>")
        await ctx.bot.send_message(s.announce_chat, text)
        await update.message.reply_text("Sent.")

    @guard
    async def cmd_poll(update: Update, ctx):
        q = " ".join(ctx.args)
        if not q or not s.announce_chat:
            return await update.message.reply_text("Usage: /poll <question>")
        await ctx.bot.send_poll(s.announce_chat, q, ["כן", "לא"], is_anonymous=True)

    @guard
    async def on_button(update: Update, ctx):
        qy = update.callback_query
        data = qy.data or ""
        if data == "q" or data[:3] in ("jp:", "jr:", "jc:", "ja:"):
            kind, _, arg = data.partition(":")
            if kind == "jp":
                sc.dl.pause(int(arg)); await qy.answer("Pausing…")
            elif kind == "jr":
                sc.dl.resume(int(arg)); await qy.answer("Resumed")
            elif kind == "jc":
                await sc.dl.cancel(int(arg)); await qy.answer("Cancelled")
            elif kind == "ja":
                n = sc.dl.pause_all() if arg == "pause" else sc.dl.resume_all()
                await qy.answer(f"{'Paused' if arg == 'pause' else 'Resumed'} {n}")
            else:
                await qy.answer()
            if kind in ("jp", "jc", "ja"):
                import asyncio
                await asyncio.sleep(1.5)  # a running job stops on its next chunk
            try:
                await qy.edit_message_text(queue_text(), parse_mode="HTML", reply_markup=queue_kb())
            except Exception:  # noqa: BLE001  (message not modified)
                pass
            return
        if data == "fl" or data[:3] in ("fm:", "ft:"):
            kind, _, rest = data.partition(":")
            note = None
            if kind == "ft":
                rid_s, _, what = rest.partition(":")
                rid = int(rid_s)
                t = cat.one("SELECT rowid AS id, * FROM titles WHERE rowid=?", rid)
                picked = {int(x) for x in (t["follow_seasons"] or "").split(",") if x}
                if what == "off":
                    cat.x("UPDATE titles SET follow=0, follow_seasons=NULL WHERE rowid=?", rid); note = "Stopped following"
                elif what == "all":
                    cat.x("UPDATE titles SET follow=1, follow_seasons=NULL WHERE rowid=?", rid); note = "Following all seasons"
                elif what == "fill":
                    note = "Nothing missing" if not t["follow"] else None
                else:
                    s = int(what)
                    picked = {s} if not t["follow"] or not picked else (picked ^ {s})
                    if picked:
                        cat.x("UPDATE titles SET follow=1, follow_seasons=? WHERE rowid=?", ",".join(map(str, sorted(picked))), rid)
                        note = "Following season(s) " + ", ".join(map(str, sorted(picked)))
                    else:
                        cat.x("UPDATE titles SET follow=0, follow_seasons=NULL WHERE rowid=?", rid); note = "Stopped following"
                if what != "off" and cat.one("SELECT follow FROM titles WHERE rowid=?", rid)["follow"]:
                    n = await sc.gap_fill(t["title_key"])
                    note = (note + " · " if note else "") + (f"{n} episode(s) queued" if n else ("nothing missing" if what == "fill" else ""))
                await qy.answer((note or "").strip(" ·")[:190])
                text, kb = follow_manage(rid)
            elif kind == "fm":
                await qy.answer()
                text, kb = follow_manage(int(rest))
            else:
                await qy.answer()
                text, kb = follow_list()
            try:
                await qy.edit_message_text(text, reply_markup=kb)
            except Exception:  # noqa: BLE001  (not modified)
                pass
            return
        kind, _, rest = data.partition(":")
        if kind in ("ch", "wa", "wn", "br"):
            if kind == "ch":
                cid = int(rest)
                on = cat.one("SELECT enabled FROM channels WHERE id=?", cid)["enabled"]
                cat.x("UPDATE channels SET enabled=?" + ("" if on else ", search=1") + " WHERE id=?", 0 if on else 1, cid)
                (sc.watched.discard if on else sc.watched.add)(cid)
                await qy.answer("Paused" if on else "Watching again")
                text, kb = channels_view()
            elif kind == "br":
                await qy.answer("Loading your channels…")
                text, kb = channels_view([d for d in await sc.dialogs() if not d["watched"]])
            else:
                ch = await sc.add_channel(rest if kind == "wa" else f"@{rest}")
                await qy.answer(f"Watching {ch['title']}")
                return await qy.edit_message_text(f"👁 Watching {ch['title']}. Reading its recent posts now; try /new in a minute.")
            try:
                await qy.edit_message_text(text, reply_markup=kb)
            except Exception:  # noqa: BLE001
                pass
            return
        item_id = int(rest.split(":")[0])
        item = cat.item(item_id)
        if not item:
            return await qy.answer("That post is gone", show_alert=True)
        if kind == "mk":
            from .parse import title_key
            tkind = rest.split(":")[1]
            name = item["raw_title"] or (item["file_name"] or "Unknown").rsplit(".", 1)[0]
            key = title_key(name)
            cat.upsert_title({"title_key": key, "kind": tkind, "name": name, "year": item["year"]})
            cat.put_alias(title_key(item["raw_title"] or name), key)
            cat.x("UPDATE items SET title_key=?, kind=? WHERE id=? OR (title_key IS NULL AND raw_title=?)",
                  key, "episode" if tkind == "show" else "movie", item_id, item["raw_title"])
            await qy.answer(f"Created {name}")
        elif kind == "dl":
            job = sc.dl.enqueue(item_id, cat.title(item["title_key"]), "manual", f"tg:{update.effective_user.id}")
            await qy.answer("Queued ⬇️" if job["state"] == "queued" else f"Already {job['state']}")
        elif kind == "fz":
            t = cat.title(item["title_key"])
            seasons = rest.split(":", 1)[1] if ":" in rest else ""
            cat.x("UPDATE titles SET follow=1, follow_seasons=? WHERE title_key=?", seasons or None, t["title_key"])
            n = await sc.gap_fill(t["title_key"])
            await qy.answer(f"Following {t['name']}" + (f" · season(s) {seasons}" if seasons else "") + (f" — {n} episodes queued" if n else ""))
            return await qy.edit_message_text(f"★ Following {t['name']}" + (f" · season(s) {seasons}" if seasons else " · all seasons")
                                             + (f"\n{n} episode(s) queued" if n else ""))
        elif kind == "fs":
            t = cat.title(item["title_key"])
            season = item["season"] or 1
            cat.x("UPDATE titles SET follow=1, follow_seasons=? WHERE title_key=?", str(season), t["title_key"])
            n = await sc.gap_fill(t["title_key"])
            await qy.answer(f"Following {t['name']} season {season}" + (f" — {n} episodes queued" if n else ""))
        elif kind == "fo":
            t = cat.title(item["title_key"])
            cat.x("UPDATE titles SET follow=?, follow_seasons=NULL WHERE title_key=?", 0 if t["follow"] else 1, t["title_key"])
            n = await sc.gap_fill(t["title_key"]) if not t["follow"] else 0
            await qy.answer(("Unfollowed " if t["follow"] else "Following ") + t["name"] + (f" — {n} episodes queued" if n else ""))
        text, kb = _card(sc.view_item(cat.item(item_id)))
        try:
            await qy.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception:  # noqa: BLE001
            pass

    def on_event(kind: str, data: dict):
        if kind == "done" and s.announce_chat:
            name = data.get("title") or "New content"
            text = (f"📺 {name} S{(data.get('season') or 1):02}E{data['episode']:02} is in Plex"
                    if data.get("episode") is not None else f"🎥 {name} is in Plex")
            app.create_task(app.bot.send_message(s.announce_chat, text))
        elif kind == "job" and data.get("state") == "failed" and allowed:
            it = cat.item(data["item_id"]) or {}
            app.create_task(app.bot.send_message(next(iter(allowed)),
                                                 f"❌ Download failed: {it.get('raw_title') or it.get('file_name')}\n{data.get('error') or ''}"))

    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("follow", cmd_follow))
    app.add_handler(CommandHandler("watch", cmd_watch))
    app.add_handler(CommandHandler("nightwatch", cmd_nightwatch))

    @guard
    async def cmd_reset(update: Update, ctx):
        if chat:
            chat.reset(update.effective_chat.id)
        await update.message.reply_text("Fresh start. Ask me anything about shows and movies.")
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("channels", cmd_channels))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("shows", cmd_shows))
    app.add_handler(CommandHandler("notify", cmd_notify))
    app.add_handler(CommandHandler("poll", cmd_poll))
    app.add_handler(CommandHandler(["start", "help"], on_text))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.FORWARDED & (filters.VIDEO | filters.Document.ALL), on_forward))
    app.add_handler(MessageHandler(filters.FORWARDED, on_forward_other))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    sc.hub.listeners.append(on_event)

    await app.initialize()
    await app.bot.set_my_commands([
        BotCommand("new", "What's new in the watched channels"),
        BotCommand("search", "Search Telegram for a show or movie"),
        BotCommand("queue", "Downloads in progress"),
        BotCommand("follow", "Shows that download automatically"),
        BotCommand("channels", "Watched channels; browse and add yours"),
        BotCommand("watch", "Watch a channel: /watch @name"),
        BotCommand("nightwatch", "Listen to the kids while you're out: /nightwatch 3"),
        BotCommand("reset", "Start a new chat with Claude"),
        BotCommand("shows", "Shows in the library"),
        BotCommand("notify", "Post a message to the channel"),
        BotCommand("poll", "Post a yes/no poll to the channel"),
    ])
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    log.info("bot is up")
    return app
