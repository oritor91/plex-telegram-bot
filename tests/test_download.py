import asyncio
from pathlib import Path

import pytest

from tgscout.catalog import Catalog
from tgscout.download import CHUNK, Downloader, destination, episodes_on_disk, safe
from test_match import settings


def test_destination_show(tmp_path):
    s = settings(tmp_path)
    t = {"name": "Fauda", "kind": "show", "folder": "shows/Fauda"}
    d = destination(s, t, {"file_name": "x.mkv", "season": 5, "episode": 3})
    assert d == tmp_path / "shows/Fauda/Season 05/Fauda - S05E03.mkv"
    d = destination(s, t, {"file_name": "x.mp4", "season": 5, "episode": 3, "episode_end": 4})
    assert d.name == "Fauda - S05E03-E04.mp4"


def test_destination_new_kids_and_movie(tmp_path):
    s = settings(tmp_path)
    d = destination(s, {"name": "Kofiko", "kind": "show", "kids": 1}, {"file_name": "a.mp4", "season": 1, "episode": 2})
    assert d == tmp_path / "kids/Kofiko/Season 01/Kofiko - S01E02.mp4"
    d = destination(s, {"name": "Oppenheimer", "kind": "movie", "year": 2023}, {"file_name": "o.mkv.002", "part": 2})
    assert d == tmp_path / "movies/Oppenheimer (2023)/Oppenheimer (2023).mkv"
    d = destination(s, {"name": "Movie", "kind": "movie", "year": 2020}, {"file_name": "m.mp4", "part": 1})
    assert d.name == "Movie (2020) - pt1.mp4"


def test_no_traversal(tmp_path):
    s = settings(tmp_path)
    assert "/" not in safe("../../etc")
    with pytest.raises(ValueError):
        destination(s, {"name": "x", "kind": "show", "folder": "../../etc"}, {"file_name": "a.mp4", "episode": 1})


def test_episodes_on_disk(tmp_path):
    (tmp_path / "Season 05").mkdir()
    (tmp_path / "Fauda_s05e01.mkv").touch()
    (tmp_path / "Season 05/Fauda - S05E02-E03.mkv").touch()
    assert episodes_on_disk(tmp_path) == {(5, 1), (5, 2), (5, 3)}


def test_download_resume_and_finish(tmp_path):
    s = settings(tmp_path)
    cat = Catalog(":memory:")
    data = bytes(range(256)) * (CHUNK * 3 // 256 + 7)  # a bit over 3 chunks
    iid = cat.add_item({"channel_id": 1, "msg_id": 1, "posted_at": 0, "file_name": "f.mkv", "size": len(data),
                        "kind": "episode", "season": 1, "episode": 1})
    s.incoming.mkdir(parents=True)
    # A previous run left 1.5 chunks behind; the downloader must round down and resume from 1 chunk.
    (s.incoming / "job-1.part").write_bytes(data[: CHUNK + CHUNK // 2])
    offsets, events, done = [], [], []

    async def open_stream(item, offset):
        offsets.append(offset)
        async def gen():
            for i in range(offset, len(data), CHUNK):
                yield data[i:i + CHUNK]
        return gen()

    async def on_done(job, dest):
        done.append(dest)

    async def main():
        d = Downloader(s, cat, open_stream, lambda k, v: events.append(k), on_done)
        d.start()
        d.enqueue(iid, {"name": "Show", "kind": "show"}, "manual")
        for _ in range(100):
            await asyncio.sleep(0.02)
            if done:
                break
        for t in d._tasks:
            t.cancel()

    asyncio.run(main())
    assert offsets == [CHUNK]
    assert done and done[0].read_bytes() == data
    assert cat.one("SELECT state FROM jobs")["state"] == "done"
    assert cat.item(iid)["status"] == "downloaded"


def test_pause_resume_cancel(tmp_path):
    s = settings(tmp_path)
    cat = Catalog(":memory:")
    data = bytes(range(256)) * (CHUNK * 6 // 256)
    iid = cat.add_item({"channel_id": 1, "msg_id": 1, "posted_at": 0, "file_name": "f.mkv", "size": len(data),
                        "kind": "episode", "season": 1, "episode": 1})
    iid2 = cat.add_item({"channel_id": 1, "msg_id": 2, "posted_at": 0, "file_name": "g.mkv", "size": len(data),
                         "kind": "episode", "season": 1, "episode": 2})
    offsets, done = [], []

    async def open_stream(item, offset):
        offsets.append((item["id"], offset))
        async def gen():
            for i in range(offset, len(data), CHUNK):
                await asyncio.sleep(0.1)
                yield data[i:i + CHUNK]
        return gen()

    async def on_done(job, dest):
        done.append(dest)

    async def wait(pred, n=200):
        for _ in range(n):
            if pred():
                return True
            await asyncio.sleep(0.01)
        return False

    async def main():
        d = Downloader(s, cat, open_stream, lambda k, v: None, on_done)
        d.s.concurrent = 1
        d.start()
        t = {"name": "Show", "kind": "show"}
        j1 = d.enqueue(iid, t, "manual")
        j2 = d.enqueue(iid2, t, "manual")
        st = lambda j: cat.one("SELECT state FROM jobs WHERE id=?", j["id"])["state"]
        assert await wait(lambda: st(j1) == "running" and cat.one("SELECT bytes FROM jobs WHERE id=?", j1["id"]) is not None)
        await asyncio.sleep(0.1)
        d.pause(j1["id"])
        assert await wait(lambda: st(j1) == "paused")
        assert (s.incoming / f"job-{j1['id']}.part").stat().st_size >= CHUNK  # kept
        # job 2 starts once job 1 steps aside; cancel it while queued/running
        await d.cancel(j2["id"])
        assert await wait(lambda: st(j2) == "cancelled")
        assert not (s.incoming / f"job-{j2['id']}.part").exists()
        d.resume(j1["id"])
        assert await wait(lambda: st(j1) == "done", 1000)
        for task in d._tasks:
            task.cancel()

    asyncio.run(main())
    resumed = [o for i, o in offsets if i == iid]
    assert resumed[0] == 0 and resumed[-1] > 0  # second stream started where the first stopped
    assert done and done[0].read_bytes() == data


def test_new_folder_carries_tmdb_tag(tmp_path):
    s = settings(tmp_path)
    t = {"name": "The Chef", "kind": "show", "year": 2020, "tmdb_id": 112646}
    d = destination(s, t, {"file_name": "x.mp4", "season": 3, "episode": 2})
    assert d == tmp_path / "shows/The Chef (2020) {tmdb-112646}/Season 03/The Chef - S03E02.mp4"
    m = destination(s, {"name": "Oppenheimer", "kind": "movie", "year": 2023, "tmdb_id": 872585}, {"file_name": "o.mkv"})
    assert m.parent.name == "Oppenheimer (2023) {tmdb-872585}" and m.name == "Oppenheimer (2023).mkv"


def test_telegram_hiccup_retries_and_resumes(tmp_path):
    s = settings(tmp_path)
    cat = Catalog(":memory:")
    data = bytes(range(256)) * (CHUNK * 4 // 256)
    iid = cat.add_item({"channel_id": 1, "msg_id": 1, "posted_at": 0, "file_name": "f.mkv", "size": len(data),
                        "kind": "episode", "season": 1, "episode": 1})
    s.incoming.mkdir(parents=True)
    offsets, done, states = [], [], []
    fails = {"left": 3}

    async def open_stream(item, offset):
        offsets.append(offset)
        async def gen():
            for i in range(offset, len(data), CHUNK):
                if fails["left"] and i >= offset + CHUNK:  # one chunk of progress, then Telegram times out
                    fails["left"] -= 1
                    raise ValueError("Request was unsuccessful 6 time(s)")
                yield data[i:i + CHUNK]
        return gen()

    async def on_done(job, dest):
        done.append(dest)

    async def main():
        d = Downloader(s, cat, open_stream, lambda k, v: states.append(v.get("state")) if k == "job" else None, on_done)
        d.retry_delays = (0.01, 0.01)  # two tries in a row without progress would fail; progress resets the count
        d.start()
        d.enqueue(iid, {"name": "Show", "kind": "show"}, "manual")
        for _ in range(200):
            await asyncio.sleep(0.02)
            if done:
                break
        for t in d._tasks:
            t.cancel()

    asyncio.run(main())
    assert offsets == [0, CHUNK, 2 * CHUNK, 3 * CHUNK]
    assert done and done[0].read_bytes() == data
    assert "failed" not in states
    assert cat.one("SELECT state FROM jobs")["state"] == "done"


def test_hiccup_without_progress_fails_after_the_retries(tmp_path):
    s = settings(tmp_path)
    cat = Catalog(":memory:")
    iid = cat.add_item({"channel_id": 1, "msg_id": 1, "posted_at": 0, "file_name": "f.mkv", "size": CHUNK,
                        "kind": "episode", "season": 1, "episode": 1})
    s.incoming.mkdir(parents=True)
    calls = []

    async def open_stream(item, offset):
        calls.append(offset)
        async def gen():
            raise ValueError("Request was unsuccessful 6 time(s)")
            yield b""
        return gen()

    async def main():
        d = Downloader(s, cat, open_stream, lambda k, v: None, None)
        d.retry_delays = (0.01, 0.01)
        d.start()
        d.enqueue(iid, {"name": "Show", "kind": "show"}, "manual")
        for _ in range(100):
            await asyncio.sleep(0.02)
            if cat.one("SELECT state FROM jobs")["state"] == "failed":
                break
        for t in d._tasks:
            t.cancel()

    asyncio.run(main())
    assert len(calls) == 3
    assert cat.one("SELECT state FROM jobs")["state"] == "failed"


def test_done_job_with_deleted_file_can_be_asked_again(tmp_path):
    s = settings(tmp_path)
    cat = Catalog(":memory:")
    iid = cat.add_item({"channel_id": 1, "msg_id": 1, "posted_at": 0, "file_name": "f.mkv", "size": 1,
                        "kind": "episode", "season": 1, "episode": 1})
    d = Downloader(s, cat, None, lambda k, v: None, None)
    first = d.enqueue(iid, {"name": "Show", "kind": "show"}, "manual")
    cat.x("UPDATE jobs SET state='done' WHERE id=?", first["id"])
    Path(first["dest"]).parent.mkdir(parents=True)
    Path(first["dest"]).write_bytes(b"x")
    assert d.enqueue(iid, {"name": "Show", "kind": "show"}, "manual")["id"] == first["id"]  # still there: same job
    Path(first["dest"]).unlink()
    again = d.enqueue(iid, {"name": "Show", "kind": "show"}, "manual")
    assert again["id"] != first["id"] and again["state"] == "queued"
