"""YouTube sources: which videos count as episodes, where they go, and the daily sync."""
import importlib
from pathlib import Path

from tgscout.youtube import Source, accept, dest_path, parse_episode

PAW = "מפרץ ההרפתקאות 🐾: עונה 13 פרק 1 המלא! | ניק ג'וניור"
SRC = Source(url="u", match="מפרץ ההרפתקאות", show="PAW Patrol (2013)")


def test_parse_episode():
    assert parse_episode(PAW) == (13, 1)
    assert parse_episode("מפרץ ההרפתקאות - עונה 2 פרק 14") == (2, 14)
    assert parse_episode("מפרץ ההרפתקאות | שעה של הרפתקאות") is None


def test_accept_full_episode():
    assert accept(SRC, PAW, 1405) == (13, 1)


def test_accept_rejects_clips_compilations_and_unknown_length():
    assert accept(SRC, PAW, 600) is None
    assert accept(SRC, PAW, 3600) is None
    assert accept(SRC, PAW, None) is None


def test_accept_rejects_other_shows():
    assert accept(SRC, "שמרטפים: עונה 1 פרק 2", 1400) is None


def test_accept_window_is_inclusive():
    assert accept(SRC, PAW, 900) == (13, 1)
    assert accept(SRC, PAW, 2400) == (13, 1)


def test_dest_path(tmp_path):
    show_dir = tmp_path / "kids" / "PAW Patrol (2013)"
    assert dest_path(show_dir, "PAW Patrol (2013)", 13, 1, "mp4") == \
        tmp_path / "kids/PAW Patrol (2013)/Season 13/PAW Patrol (2013) - S13E01.mp4"


def test_config_youtube(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text(
        'allowed_users = []\n'
        '[[youtube]]\nurl = "https://y/videos"\nmatch = "מפרץ ההרפתקאות"\nshow = "PAW Patrol (2013)"\n'
        'min_minutes = 15\nmax_minutes = 40\n'
        '[users]\n"2" = "shir"\n')
    monkeypatch.setenv("TGSCOUT_HOME", str(tmp_path))
    import tgscout.config as c
    importlib.reload(c)
    try:
        s = c.load()
        assert s.youtube == [Source("https://y/videos", "מפרץ ההרפתקאות", "PAW Patrol (2013)", 900, 2400)]
        assert s.users == {2: "shir"}
    finally:
        monkeypatch.undo()
        importlib.reload(c)


def test_config_youtube_defaults_empty(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('allowed_users = []\n')
    monkeypatch.setenv("TGSCOUT_HOME", str(tmp_path))
    import tgscout.config as c
    importlib.reload(c)
    try:
        assert c.load().youtube == []
    finally:
        monkeypatch.undo()
        importlib.reload(c)


# --- sync ---------------------------------------------------------------------------------------
import json  # noqa: E402

import pytest  # noqa: E402

from tgscout import youtube  # noqa: E402
from tgscout.drive import DriveStuck  # noqa: E402
from tgscout.youtube import YouTubeSync  # noqa: E402
from test_match import settings  # noqa: E402

LISTING = [
    {"id": "ep1", "title": PAW, "duration": 1405},
    {"id": "comp", "title": "מפרץ ההרפתקאות: עונה 1 פרק 1 - שעה של פרקים", "duration": 3600},
    {"id": "clip", "title": "מפרץ ההרפתקאות: עונה 2 פרק 3 קטע", "duration": 120},
    {"id": "other", "title": "שמרטפים: עונה 1 פרק 2", "duration": 1400},
]


class FakeRun:
    """Stands in for yt-dlp: answers the listing call, and 'downloads' by writing incoming/yt-<id>.mp4."""

    def __init__(self, incoming: Path, listing=LISTING, list_out=None, dl_rc=0):
        self.incoming, self.listing, self.list_out, self.dl_rc = incoming, listing, list_out, dl_rc
        self.downloads: list[str] = []

    async def __call__(self, args, timeout):
        if "--flat-playlist" in args:
            return 0, self.list_out if self.list_out is not None else json.dumps({"entries": self.listing}), ""
        vid = args[-1].rsplit("=", 1)[-1]
        self.downloads.append(vid)
        if self.dl_rc == 0:
            self.incoming.mkdir(parents=True, exist_ok=True)
            (self.incoming / f"yt-{vid}.mp4").write_bytes(b"video")
        return self.dl_rc, "", "boom" if self.dl_rc else ""


@pytest.fixture
def env(tmp_path):
    s = settings(tmp_path)
    (tmp_path / "kids").mkdir()
    return s, tmp_path


def show_dir(root):
    return root / "kids" / "PAW Patrol (2013)"


async def test_sync_downloads_only_accepted(env):
    s, root = env
    run = FakeRun(s.incoming)
    await YouTubeSync(s, run=run).sync(SRC)
    assert run.downloads == ["ep1"]


async def test_download_lands_in_library(env):
    s, root = env
    placed = await YouTubeSync(s, run=FakeRun(s.incoming)).sync(SRC)
    target = show_dir(root) / "Season 13" / "PAW Patrol (2013) - S13E01.mp4"
    assert placed == [target] and target.read_bytes() == b"video"
    assert not list(s.incoming.glob("yt-*"))


async def test_sync_skips_episode_on_disk(env):
    s, root = env
    (show_dir(root) / "Season 13").mkdir(parents=True)
    (show_dir(root) / "Season 13" / "PAW Patrol (2013) - S13E01.mp4").write_bytes(b"old")
    run = FakeRun(s.incoming, listing=[{"id": "reupload", "title": PAW, "duration": 1400}])
    assert await YouTubeSync(s, run=run).sync(SRC) == []
    assert run.downloads == []


async def test_failed_download_leaves_library_clean(env):
    s, root = env
    assert await YouTubeSync(s, run=FakeRun(s.incoming, dl_rc=1)).sync(SRC) == []
    assert not show_dir(root).exists() or not any(show_dir(root).rglob("*.mp4"))


async def test_bad_listing_json(env):
    s, _ = env
    run = FakeRun(s.incoming, list_out="not json")
    assert await YouTubeSync(s, run=run).sync(SRC) == []
    assert run.downloads == []


async def test_low_disk_skips(env):
    s, _ = env
    s.min_free_bytes = 10**18
    run = FakeRun(s.incoming)
    assert await YouTubeSync(s, run=run).sync(SRC) == []
    assert run.downloads == []


async def test_drive_stuck(env, monkeypatch):
    s, _ = env

    async def stuck(*_a, **_k):
        raise DriveStuck("hung")
    monkeypatch.setattr(youtube, "guarded", stuck)
    run = FakeRun(s.incoming)
    assert await YouTubeSync(s, run=run).sync(SRC) == []
    assert run.downloads == []


async def test_list_videos_uses_flat_playlist(env):
    s, _ = env
    seen = []

    async def run(args, timeout):
        seen.append(args)
        return 0, json.dumps({"entries": LISTING[:1]}), ""
    assert await YouTubeSync(s, run=run).list_videos(SRC) == [{"id": "ep1", "title": PAW, "duration": 1405}]
    assert "--flat-playlist" in seen[0] and seen[0][-1] == "u"


# --- review fixes -----------------------------------------------------------------------------
async def test_download_passes_ffmpeg_location(env):
    s, _ = env
    seen = []
    base = FakeRun(s.incoming)

    async def run(args, timeout):
        seen.append(args)
        return await base(args, timeout)
    await YouTubeSync(s, run=run).sync(SRC)
    dl = [a for a in seen if "--flat-playlist" not in a][0]
    assert dl[dl.index("--ffmpeg-location") + 1] == youtube.FFMPEG


async def test_leftover_stream_files_never_reach_library(env):
    s, root = env
    s.incoming.mkdir(parents=True)
    (s.incoming / "yt-ep1.f137.mp4").write_bytes(b"silent video stream")
    (s.incoming / "yt-ep1.temp.mp4").write_bytes(b"half merge")
    placed = await YouTubeSync(s, run=FakeRun(s.incoming)).sync(SRC)
    assert placed[0].read_bytes() == b"video" and placed[0].suffix == ".mp4"
    assert not list(s.incoming.glob("yt-ep1*"))


async def test_update_installs_default_extras(env):
    s, _ = env
    seen = []

    async def run(args, timeout):
        seen.append(args)
        return 0, "", ""
    await YouTubeSync(s, run=run).update()
    assert "yt-dlp[default]" in seen[0]


async def test_run_cmd_timeout_kills_children(tmp_path):
    import os
    import time
    pidfile = tmp_path / "child.pid"
    t0 = time.monotonic()
    rc, _out, _err = await youtube.run_cmd(["/bin/sh", "-c", f"sleep 30 & echo $! > {pidfile}; wait"], 0.5)
    assert rc == -9 and time.monotonic() - t0 < 5
    pid = int(pidfile.read_text())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_download_prefers_h264_aac(env):
    s, _ = env
    seen = []
    base = FakeRun(s.incoming)

    async def run(args, timeout):
        seen.append(args)
        return await base(args, timeout)
    await YouTubeSync(s, run=run).sync(SRC)
    fmt = [a for a in seen if "--flat-playlist" not in a][0]
    fmt = fmt[fmt.index("-f") + 1]
    assert fmt.startswith("bv*[height<=1080][vcodec^=avc1]+ba[ext=m4a]/")


# --- marathons ("פרקים מלאים ברצף") as specials --------------------------------------------------
from tgscout.youtube import is_extra  # noqa: E402

XSRC = Source(url="u", match="מפרץ ההרפתקאות", show="PAW Patrol (2013)",
              extras=("פרקים מלאים", "ספיישל"), extras_skip=("LOFI", "מוזיקה"))
MARATHON = "מפרץ ההרפתקאות 🐾: פרקים מלאים ברצף! | 178 דקות | ניק ג'וניור"


def test_is_extra():
    assert is_extra(XSRC, MARATHON, 178 * 60)
    assert is_extra(XSRC, "מפרץ ההרפתקאות 🐾: גיבורי החילוץ | 45 דקות | ספיישל חנוכה", 2728)
    assert not is_extra(XSRC, "מפרץ ההרפתקאות 🐾 מוזיקה לרקע, להרגעה ולשינה נעימה 🌙 LOFI", 210 * 60)
    assert not is_extra(XSRC, PAW, 1405)                       # a regular episode, not an extra
    assert not is_extra(XSRC, "מפרץ ההרפתקאות: עוגה לדובים", 3000)  # long but no keyword
    assert not is_extra(SRC, MARATHON, 178 * 60)               # extras off unless configured
    assert not is_extra(XSRC, MARATHON, None)


async def test_sync_puts_marathons_in_season_00(env):
    s, root = env
    run = FakeRun(s.incoming, listing=[{"id": "mara1", "title": MARATHON, "duration": 10680}])
    placed = await YouTubeSync(s, run=run).sync(XSRC)
    assert placed == [show_dir(root) / "Season 00" / "PAW Patrol (2013) - S00E101 [mara1].mp4"]


async def test_marathons_not_redownloaded_and_numbered_on(env):
    s, root = env
    (show_dir(root) / "Season 00").mkdir(parents=True)
    (show_dir(root) / "Season 00" / "PAW Patrol (2013) - S00E101 [mara1].mp4").write_bytes(b"x")
    run = FakeRun(s.incoming, listing=[{"id": "mara1", "title": MARATHON, "duration": 10680},
                                       {"id": "mara2", "title": MARATHON, "duration": 9000}])
    placed = await YouTubeSync(s, run=run).sync(XSRC)
    assert run.downloads == ["mara2"]
    assert placed == [show_dir(root) / "Season 00" / "PAW Patrol (2013) - S00E102 [mara2].mp4"]


def test_config_youtube_extras(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text(
        'allowed_users = []\n[[youtube]]\nurl = "u"\nmatch = "m"\nshow = "S"\n'
        'extras = ["פרקים מלאים", "ספיישל"]\nextras_skip = ["LOFI"]\n')
    monkeypatch.setenv("TGSCOUT_HOME", str(tmp_path))
    import tgscout.config as c
    importlib.reload(c)
    try:
        y = c.load().youtube[0]
        assert y.extras == ("פרקים מלאים", "ספיישל") and y.extras_skip == ("LOFI",)
    finally:
        monkeypatch.undo()
        importlib.reload(c)
