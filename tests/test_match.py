import asyncio
from pathlib import Path

import pytest

from tgscout.catalog import Catalog
from tgscout.config import Settings
from tgscout.match import Matcher, folder_name_key
from tgscout.parse import parse


def settings(root: Path) -> Settings:
    return Settings(api_id=0, api_hash="", bot_token="", api_token="", allowed_users=[], announce_chat="",
                    media_root=root, incoming=root / ".in",
                    dirs={"shows": "shows", "movies": "movies", "kids_shows": "kids", "kids_movies": "kids-movies"},
                    min_free_bytes=0, api_host="", api_port=0, concurrent=1, sonarr=("", ""), radarr=("", ""))


@pytest.fixture
def lib(tmp_path):
    for d in ("shows/Fauda", "shows/bad_boy(2024)", "shows/The Bear", "kids/Kofiko", "movies/Oppenheimer (2023)"):
        (tmp_path / d).mkdir(parents=True)
    return tmp_path


def test_folder_key():
    assert folder_name_key("bad_boy(2024)") == ("bad boy", 2024)
    assert folder_name_key("Oppenheimer (2023)") == ("oppenheimer", 2023)


def run(m, fn):
    return asyncio.run(m.resolve(parse(fn)))


def test_local_matches(lib):
    m = Matcher(settings(lib), Catalog(":memory:"))
    assert run(m, "Fauda.S05E01.mkv")["folder"] == "shows/Fauda"
    assert run(m, "Bad.Boy.S01E03.mp4")["folder"] == "shows/bad_boy(2024)"
    assert run(m, "Bear S03E01.mkv")["folder"] == "shows/The Bear"
    t = run(m, "Kofiko S01E02.mp4")
    assert t["kids"] == 1 and t["folder"] == "kids/Kofiko"
    assert run(m, "Oppenheimer.2023.1080p.mkv")["folder"] == "movies/Oppenheimer (2023)"


def test_unmatched_without_tmdb(lib):
    m = Matcher(settings(lib), Catalog(":memory:"))
    assert run(m, "Totally.Unknown.Show.S01E01.mkv") is None


def test_alias_remembered(lib):
    cat = Catalog(":memory:")
    m = Matcher(settings(lib), cat)
    run(m, "Fauda.S05E01.mkv")
    cat.put_alias("פאודה", "fauda")
    assert run(m, "פאודה עונה 5 פרק 2.mp4")["name"] == "Fauda"


def test_folder_key_ignores_plex_id_tag():
    assert folder_name_key("The Chef (2020) {tmdb-112646}") == ("chef", 2020)
    assert folder_name_key("Fauda [tvdb-291866]") == ("fauda", None)


def test_caption_title_when_file_name_is_junk(lib):
    m = Matcher(settings(lib), Catalog(":memory:"))
    cap = "Fauda - עונה 5 פרק 6\n\nאיכות: 1080p WEB-DL"
    for fn in ("6_c4748edb.mp4", "direct_1797172195.variant-1.mkv"):
        p = parse(fn, cap)
        t = asyncio.run(m.resolve(p))
        assert t and t["folder"] == "shows/Fauda", fn
        assert (p.season, p.episode) == (5, 6)
