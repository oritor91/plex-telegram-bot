"""API tests with a fake Telegram client (no network)."""
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from tgscout.catalog import Catalog
from tgscout.match import Matcher
from tgscout.service import Scout, make_app
from test_match import settings


class FakeClient:
    async def is_user_authorized(self):
        return True


@pytest.fixture
def scout(tmp_path, monkeypatch):
    s = settings(tmp_path)
    s.api_token, s.api_id, s.api_hash = "tok", 1, "x"
    (tmp_path / "shows/Fauda").mkdir(parents=True)
    monkeypatch.setattr("tgscout.service.make_client", lambda _s: FakeClient())
    cat = Catalog(":memory:")
    sc = Scout(s, cat)
    sc.matcher = Matcher(s, cat)
    cat.upsert_channel(-1001, "@chan", "Chan")
    now = int(time.time())
    for i, (fn, title_key) in enumerate([("Fauda.S05E01.mkv", "fauda"), ("Fauda.S05E02.mkv", "fauda"), ("mystery.mp4", None)]):
        cat.add_item({"channel_id": -1001, "msg_id": i + 1, "posted_at": now - i, "file_name": fn, "size": 100,
                      "kind": "episode" if title_key else "movie", "raw_title": "Fauda" if title_key else "mystery",
                      "title_key": title_key, "season": 5 if title_key else None, "episode": i + 1 if title_key else None})
    cat.upsert_title({"title_key": "fauda", "kind": "show", "name": "Fauda", "folder": "shows/Fauda"})
    return sc


async def client_for(sc):
    c = TestClient(TestServer(make_app(sc)))
    await c.start_server()
    return c


async def test_auth_required(scout):
    c = await client_for(scout)
    assert (await c.get("/new")).status == 401
    assert (await c.get("/health")).status == 200
    await c.close()


async def test_new_groups_and_download(scout):
    c = await client_for(scout)
    H = {"Authorization": "Bearer tok"}
    groups = await (await c.get("/new", headers=H)).json()
    keys = [g["key"] for g in groups]
    assert "fauda" in keys and "?mystery" in keys
    fauda = next(g for g in groups if g["key"] == "fauda")
    assert fauda["in_library"] and len(fauda["items"]) == 2
    assert fauda["items"][0]["link"] == "https://t.me/chan/1"

    # unmatched items can't be downloaded until mapped
    r = await c.post("/download", json={"item_id": 3}, headers=H)
    assert r.status == 400
    r = await c.post("/alias", json={"raw_title": "mystery", "name": "Mystery Movie", "kind": "movie"}, headers=H)
    assert (await r.json())["items"] == 1

    job = await (await c.post("/download", json={"item_id": 1, "who": "ori"}, headers=H)).json()
    assert job["state"] == "queued"
    assert job["dest"].endswith("shows/Fauda/Season 05/Fauda - S05E01.mkv")
    again = await (await c.post("/download", json={"item_id": 1}, headers=H)).json()
    assert again["id"] == job["id"]  # no duplicate jobs
    await c.close()


async def test_follow_gap_fill(scout):
    c = await client_for(scout)
    H = {"Authorization": "Bearer tok"}
    (scout.s.media_root / "shows/Fauda/Fauda_s05e01.mkv").touch()  # already have E01
    r = await (await c.post("/titles/fauda", json={"follow": True}, headers=H)).json()
    assert r["follow"] == 1 and r["queued"] == 1  # only E02
    jobs = await (await c.get("/jobs", headers=H)).json()
    assert [j["item"]["episode"] for j in jobs] == [2]
    await c.close()


async def test_search_respects_channel_flags(scout):
    c = await client_for(scout)
    H = {"Authorization": "Bearer tok"}
    scout.cat.upsert_channel(-1002, "@other", "Other")
    scout.cat.add_item({"channel_id": -1002, "msg_id": 9, "posted_at": 1, "file_name": "Fauda.S05E09.mkv", "size": 1,
                        "kind": "episode", "raw_title": "Fauda", "title_key": "fauda", "season": 5, "episode": 9})
    await c.post("/settings", json={"global_search": False}, headers=H)
    await c.post("/channels/-1001", json={"search": True}, headers=H)
    got = await (await c.get("/search?q=Fauda&live=0", headers=H)).json()
    assert {i["msg_id"] for i in got} == {1, 2}  # @other isn't searched
    await c.post("/channels/-1002", json={"search": True}, headers=H)
    got = await (await c.get("/search?q=Fauda&live=0", headers=H)).json()
    assert 9 in {i["msg_id"] for i in got}
    got = await (await c.get("/search?q=Fauda&live=0&channels=-1002", headers=H)).json()
    assert {i["msg_id"] for i in got} == {9}
    assert (await (await c.get("/settings", headers=H)).json()) == {"global_search": False}
    await c.close()


async def test_titles_rename_moves_queued_jobs(scout):
    c = await client_for(scout)
    H = {"Authorization": "Bearer tok"}
    job = await (await c.post("/download", json={"item_id": 2}, headers=H)).json()
    assert "/shows/Fauda/" in job["dest"]
    r = await (await c.post("/titles-rename", json={"old_folder": "shows/Fauda", "new_folder": "shows/פאודה",
                                                    "name": "פאודה"}, headers=H)).json()
    assert r == {"titles": 1, "jobs": 1, "running": 0}
    j = await (await c.get("/jobs", headers=H)).json()
    assert j[0]["dest"].endswith("shows/פאודה/Season 05/פאודה - S05E02.mkv")
    # a running download into the folder blocks the rename
    scout.cat.x("UPDATE jobs SET state='running'")
    r = await c.post("/titles-rename", json={"old_folder": "shows/פאודה", "new_folder": "shows/X", "name": "X"}, headers=H)
    assert r.status == 409
    bad = await c.post("/titles-rename", json={"old_folder": "shows/../..", "new_folder": "x", "name": "x"}, headers=H)
    assert bad.status == 400
    await c.close()


async def test_cancelled_episode_stays_cancelled(scout):
    c = await client_for(scout)
    H = {"Authorization": "Bearer tok"}
    r = await (await c.post("/titles/fauda", json={"follow": True}, headers=H)).json()
    assert r["queued"] == 2
    jobs = await (await c.get("/jobs", headers=H)).json()
    e2 = next(j for j in jobs if j["item"]["episode"] == 2)
    await c.post(f"/jobs/{e2['id']}/cancel", headers=H)
    # another channel posts the same episode, and follow runs again (as on every restart)
    scout.cat.add_item({"channel_id": -1001, "msg_id": 50, "posted_at": 9, "file_name": "Fauda.S05E02.720p.mkv", "size": 5,
                        "kind": "episode", "raw_title": "Fauda", "title_key": "fauda", "season": 5, "episode": 2})
    assert await scout.gap_fill("fauda") == 0
    jobs = await (await c.get("/jobs?active=1", headers=H)).json()
    assert [j["item"]["episode"] for j in jobs] == [1]
    # asking for it by hand still works
    again = await (await c.post("/download", json={"item_id": e2["item_id"]}, headers=H)).json()
    assert again["state"] == "queued"
    await c.close()


async def test_follow_specific_seasons(scout):
    c = await client_for(scout)
    H = {"Authorization": "Bearer tok"}
    add = lambda mid, s, e: scout.cat.add_item({"channel_id": -1001, "msg_id": mid, "posted_at": 5, "file_name": f"Fauda.S0{s}E0{e}.mkv",
                                                "size": 5, "kind": "episode", "raw_title": "Fauda", "title_key": "fauda", "season": s, "episode": e})
    add(30, 4, 1); add(31, 4, 2)  # an older season is posted too
    r = await (await c.post("/titles/fauda", json={"follow": True, "seasons": [5]}, headers=H)).json()
    assert r["follow"] == 1 and r["follow_seasons"] == "5" and r["queued"] == 2  # S05E01, S05E02 only
    # a new post of the unfollowed season is ignored, the followed season is queued
    sc, t = scout, scout.cat.title("fauda")
    assert await sc.follow_check(sc.cat.item(add(32, 4, 3)), t) is None
    assert (await sc.follow_check(sc.cat.item(add(33, 5, 3)), t))["state"] == "queued"
    # back to all seasons: season 4 fills in
    r = await (await c.post("/titles/fauda", json={"seasons": None}, headers=H)).json()
    assert r["follow_seasons"] is None and r["queued"] == 3
    await c.close()


async def test_done_download_remembers_new_folder(scout):
    scout.cat.upsert_title({"title_key": "chef", "kind": "show", "name": "The Chef", "year": 2020, "tmdb_id": 112646})
    iid = scout.cat.add_item({"channel_id": -1001, "msg_id": 70, "posted_at": 1, "file_name": "x.mp4", "size": 1,
                              "kind": "episode", "raw_title": "הטבח", "title_key": "chef", "season": 3, "episode": 1})
    dest = scout.s.media_root / "shows/The Chef (2020) {tmdb-112646}/Season 03/The Chef - S03E01.mp4"
    await scout._on_done({"id": 1, "item_id": iid}, dest)
    assert scout.cat.title("chef")["folder"] == "shows/The Chef (2020) {tmdb-112646}"


async def test_titles_list_posted_seasons_and_downloads(scout):
    c = await client_for(scout)
    H = {"Authorization": "Bearer tok"}
    scout.cat.add_item({"channel_id": -1001, "msg_id": 80, "posted_at": 3, "file_name": "Fauda.S04E01.mkv", "size": 1,
                        "kind": "episode", "raw_title": "Fauda", "title_key": "fauda", "season": 4, "episode": 1})
    await c.post("/download", json={"item_id": 1}, headers=H)
    await c.post("/download", json={"item_id": 1}, headers=H)  # same post twice: still one job, counted once
    rows = await (await c.get("/titles", headers=H)).json()
    f = next(r for r in rows if r["title_key"] == "fauda")
    assert f["seasons_posted"] == [4, 5] and f["items"] == 3 and f["downloading"] == 1 and isinstance(f["id"], int)
    await c.close()


async def test_skipped_episodes_dont_come_back(scout):
    """Home OS deleted an episode on purpose: following must not download it again, until it's restored."""
    c = await client_for(scout)
    H = {"Authorization": "Bearer tok"}
    r = await (await c.post("/titles-skip", json={"folder": "shows/Fauda", "episodes": [[5, 2]], "skip": True}, headers=H)).json()
    assert r == {"title": "fauda", "episodes": 1}
    r = await (await c.post("/titles/fauda", json={"follow": True}, headers=H)).json()
    assert r["queued"] == 1  # only E01
    # restored in Home OS: it may download again
    await c.post("/titles-skip", json={"folder": "shows/Fauda", "episodes": [[5, 2]], "skip": False}, headers=H)
    assert await scout.gap_fill("fauda") == 1
    # a folder Scout doesn't know is fine, and bad input is refused
    r = await (await c.post("/titles-skip", json={"folder": "shows/Other", "episodes": [[1, 1]], "skip": True}, headers=H)).json()
    assert r == {"title": None, "episodes": 0}
    assert (await c.post("/titles-skip", json={"folder": "shows/Fauda", "episodes": [["x", 1]], "skip": True}, headers=H)).status == 400
    await c.close()


async def test_skip_finds_title_by_tmdb_id_in_folder(scout):
    c = await client_for(scout)
    H = {"Authorization": "Bearer tok"}
    scout.cat.x("UPDATE titles SET folder=NULL, tmdb_id=76773 WHERE title_key='fauda'")
    r = await (await c.post("/titles-skip", json={"folder": "shows/Fauda (2015) {tmdb-76773}", "episodes": [[5, 1]], "skip": True}, headers=H)).json()
    assert r == {"title": "fauda", "episodes": 1}
    await c.close()


async def test_notify_requires_token(scout):
    c = await client_for(scout)
    assert (await c.post("/notify", json={"to": "family", "text": "x"})).status == 401
    await c.close()


async def test_notify_needs_hook(scout):
    c = await client_for(scout)
    r = await c.post("/notify", json={"to": "family", "text": "x"}, headers={"Authorization": "Bearer tok"})
    assert r.status == 409 and "error" in await r.json()
    await c.close()


async def test_notify_calls_hook(scout):
    calls = []

    async def fake(to, text, buttons):
        calls.append((to, text, buttons))

    scout.notify_hook = fake
    c = await client_for(scout)
    H = {"Authorization": "Bearer tok"}
    btns = [[{"label": "Stop", "action": "nw:off"}]]
    r = await c.post("/notify", json={"to": "family", "text": "x", "buttons": btns}, headers=H)
    assert r.status == 200 and await r.json() == {"ok": True}
    assert calls == [("family", "x", btns)]
    assert (await c.post("/notify", json={"to": "family"}, headers=H)).status == 400
    assert (await c.post("/notify", json={"text": "x"}, headers=H)).status == 400
    assert (await c.post("/notify", json={"to": "family", "text": "x", "buttons": "no"}, headers=H)).status == 400
    await c.close()


async def test_notify_unknown_chat_is_409(scout):
    async def nobody(to, text, buttons):
        raise LookupError("no chat for shir")

    scout.notify_hook = nobody
    c = await client_for(scout)
    r = await c.post("/notify", json={"to": "shir", "text": "x"}, headers={"Authorization": "Bearer tok"})
    assert r.status == 409 and (await r.json())["error"] == "no chat for shir"
    await c.close()
