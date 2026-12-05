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
