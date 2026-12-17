"""CLI: python -m tgscout <command>

  login                      one-time interactive login of your Telegram account (run in a real terminal)
  channels list              channels you're in that post videos, with a rough count
  channels add <ref>...      watch these channels (@name, t.me link or numeric id)
  channels remove <ref>
  dryrun [--limit N]         parse + match the last N videos of each watched channel; downloads nothing
  rematch [--days N]         match again the unmatched posts of the last N days (file name, then caption)
  run                        the service (watcher, downloader, bot, API)
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import logging
import sys

import aiohttp

from . import config
from .catalog import Catalog
from .client import is_media, item_from_message, make_client
from .match import Matcher


async def cmd_login(s):
    c = make_client(s)
    await c.start()  # prompts for phone, code, 2FA password
    me = await c.get_me()
    print(f"Logged in as {me.first_name} (id {me.id}). Session: {s.session_path}.session")
    print(f'Tip: add "{me.id}" = "<ori or shir>" under [users] in {config.HOME / "config.toml"}')
    await c.disconnect()


async def _connected(s):
    c = make_client(s)
    await c.connect()
    if not await c.is_user_authorized():
        raise SystemExit("Not logged in. Run: python -m tgscout login")
    return c


async def cmd_channels(s, cat: Catalog, action: str, refs: list[str]):
    c = await _connected(s)
    try:
        if action == "list":
            async for d in c.iter_dialogs():
                if d.is_channel or d.is_group:
                    mark = "✓" if any(ch["id"] == d.id for ch in cat.channels(False)) else " "
                    uname = f"@{d.entity.username}" if getattr(d.entity, "username", None) else str(d.id)
                    print(f" {mark} {d.name[:40]:40} {uname}")
        elif action == "add":
            for ref in refs:
                ent = await c.get_entity(int(ref) if ref.lstrip("-").isdigit() else ref)
                from telethon.utils import get_peer_id
                cat.upsert_channel(get_peer_id(ent), ref, getattr(ent, "title", ref))
                print(f"watching {getattr(ent, 'title', ref)}")
        elif action == "remove":
            for ref in refs:
                n = cat.x("DELETE FROM channels WHERE ref=? OR title=? OR CAST(id AS TEXT)=?", ref, ref, ref)
                print(f"removed {n}")
    finally:
        await c.disconnect()


async def cmd_dryrun(s, cat: Catalog, limit: int):
    c = await _connected(s)
    chans = cat.channels()
    if not chans:
        raise SystemExit("No channels yet. Run: python -m tgscout channels add @name")
    stats = collections.Counter()
    unmatched = collections.Counter()
    async with aiohttp.ClientSession() as http:
        m = Matcher(s, cat, http)
        for ch in chans:
            print(f"\n=== {ch['title']} ===")
            seen = 0
            async for msg in c.iter_messages(ch["id"], limit=limit * 4):
                if not is_media(msg):
                    continue
                seen += 1
                it, p = item_from_message(msg, ch["id"])
                t = await m.resolve(p)
                se = f"S{p.season:02}E{p.episode:02}" if p.episode is not None else (str(p.year or "") or "movie")
                size = f"{(it['size'] or 0) / 1e9:.1f}GB"
                status = f"→ {t['name']} [{t.get('folder') or 'new'}]" if t else "→ ?? UNMATCHED"
                stats["matched" if t else "unmatched"] += 1
                if not t:
                    unmatched[p.title or f"<no title: {it['file_name']}>"] += 1
                print(f"  {msg.date:%m-%d} {se:9} {p.quality or '':6} {size:>7}  {(p.title or '')[:30]:30} {status}")
                if seen >= limit:
                    break
    await c.disconnect()
    total = sum(stats.values()) or 1
    print(f"\nMatched {stats['matched']}/{total} ({100 * stats['matched'] // total}%)")
    if unmatched:
        print("Unmatched titles (map them with: python -m tgscout alias '<post title>' '<folder or name>'):")
        for t, n in unmatched.most_common(30):
            print(f"  {n:3}× {t}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per poll, with the bot token in the URL
    ap = argparse.ArgumentParser(prog="tgscout")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    ch = sub.add_parser("channels")
    ch.add_argument("action", choices=["list", "add", "remove"])
    ch.add_argument("refs", nargs="*")
    dr = sub.add_parser("dryrun")
    dr.add_argument("--limit", type=int, default=40)
    al = sub.add_parser("alias")
    al.add_argument("post_title")
    al.add_argument("title")
    rm = sub.add_parser("rematch")
    rm.add_argument("--days", type=int, default=60)
    sub.add_parser("run")
    a = ap.parse_args()

    s = config.load()
    if a.cmd == "login":
        return asyncio.run(cmd_login(s))
    cat = Catalog(s.db_path)
    if a.cmd == "channels":
        return asyncio.run(cmd_channels(s, cat, a.action, a.refs))
    if a.cmd == "dryrun":
        return asyncio.run(cmd_dryrun(s, cat, a.limit))
    if a.cmd == "alias":
        from .match import folder_name_key
        from .parse import title_key
        canon = folder_name_key(a.title.split("/")[-1])[0]
        if not cat.title(canon):
            cat.upsert_title({"title_key": canon, "kind": "show", "name": a.title.split("/")[-1],
                              "folder": a.title if "/" in a.title else None})
        cat.put_alias(title_key(a.post_title), canon)
        return print(f"{a.post_title!r} → {canon!r}")
    if a.cmd == "rematch":
        return asyncio.run(cmd_rematch(s, cat, a.days))
    if a.cmd == "run":
        from .service import main as run
        return asyncio.run(run(s, cat))


async def cmd_rematch(s, cat, days: int):
    import time

    from .match import Matcher
    from .parse import parse
    rows = cat.q("SELECT * FROM items WHERE title_key IS NULL AND posted_at > ? ORDER BY posted_at DESC", int(time.time()) - days * 86400)
    n = 0
    async with aiohttp.ClientSession() as http:
        m = Matcher(s, cat, http)
        for it in rows:
            t = await m.resolve(parse(it["file_name"], it["caption"]))
            if t:
                cat.x("UPDATE items SET title_key=?, kind=? WHERE id=? AND title_key IS NULL", t["title_key"],
                      "episode" if t["kind"] == "show" else "movie", it["id"])
                n += 1
                print(f"  {it['id']}: {(it['file_name'] or '')[:40]} → {t['name']}")
    print(f"Matched {n} of {len(rows)} unmatched posts")


if __name__ == "__main__":
    sys.exit(main())
