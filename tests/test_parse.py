import pytest

from tgscout.parse import parse, title_key

CASES = [
    # (file_name, caption, expected subset)
    ("Fauda.S04E02.1080p.WEB-DL.H264-NTb.mkv", None,
     dict(title="Fauda", season=4, episode=2, quality="1080p", source="WEB-DL", ext="mkv")),
    ("The.Bear.S03E01-E03.720p.mkv", None, dict(title="The Bear", season=3, episode=1, episode_end=3)),
    ("Tehran 2x05.mp4", None, dict(title="Tehran", season=2, episode=5)),
    ("שבאבניקים עונה 3 פרק 4.mp4", None, dict(title="שבאבניקים", season=3, episode=4)),
    ("שבאבניקים - עונה 3, פרק 4 מתורגם.mp4", None, dict(title="שבאבניקים", season=3, episode=4, subs_he=True)),
    ("הזרף ע2 פ7.mkv", None, dict(title="הזרף", season=2, episode=7)),
    ("הזרף ע'2 פ'7.mkv", None, dict(title="הזרף", season=2, episode=7)),
    ("זגורי אימפריה פרק 12.mp4", None, dict(title="זגורי אימפריה", season=1, episode=12)),
    ("video_2024-11-28_21-30-38.mp4", "📺 מלאבי אקספרס עונה 1 פרק 3\nלצפייה ישירה @plexmedia11",
     dict(title="מלאבי אקספרס", season=1, episode=3)),
    ("IMG_0042.mp4", "Silo S02E10 1080p", dict(title="Silo", season=2, episode=10, quality="1080p")),
    ("Oppenheimer.2023.2160p.BluRay.mkv", None,
     dict(title="Oppenheimer", year=2023, quality="2160p", source="BluRay", season=None, episode=None)),
    ("1917.2019.1080p.mkv", None, dict(title="1917", year=2019)),
    ("מוסד 101 (2015) עונה 1 פרק 2.mp4", None, dict(title="מוסד 101", season=1, episode=2)),
    ("סרט הורדה מלא חלק 1 מתוך 2.mp4", None, dict(part=1, part_total=2)),
    ("Big.Movie.2022.mkv.002", None, dict(title="Big Movie", year=2022, part=2, ext="mkv")),
    ("Show.Name.S01E05.mp4", "#חדש @channel", dict(title="Show Name", season=1, episode=5)),
    ("[Kan] Hazoref Season 1 Episode 6 720p.mp4", None, dict(title="Hazoref", season=1, episode=6, quality="720p")),
    ("Bluey.S03E21.Hebrew.Dub.mp4", None, dict(title="Bluey", season=3, episode=21, dubbed=True)),
    ("מתוקה מדובב פרק 4.mp4", None, dict(title="מתוקה", episode=4, dubbed=True)),
    (None, "נוטוק עונה 2 פרק 1 🔥🔥", dict(title="נוטוק", season=2, episode=1)),
    ("x.mp4", "הזרים 2⃣ (2018) 1080p", dict(title="הזרים 2", year=2018)),
]


@pytest.mark.parametrize("fn,cap,want", CASES)
def test_parse(fn, cap, want):
    got = parse(fn, cap)
    for k, v in want.items():
        assert getattr(got, k) == v, f"{k}: {getattr(got, k)!r} != {v!r} for {fn!r}"


def test_kind():
    assert parse("Fauda.S01E01.mkv").kind == "episode"
    assert parse("Oppenheimer.2023.mkv").kind == "movie"


def test_title_key():
    assert title_key("The Bear") == title_key("bear")
    assert title_key("Fauda!") == "fauda"
    assert title_key("הזרף") == title_key("  הזרף ")
