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
