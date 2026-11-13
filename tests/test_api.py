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
