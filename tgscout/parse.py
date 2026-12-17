"""Turn a Telegram file name and caption into title / season / episode / quality.

Pure functions only. Hebrew- and English-aware, built for the way Israeli
channels name their uploads ("שבאבניקים עונה 3 פרק 4", "Fauda.S04E02.1080p", ...).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

VIDEO_EXT = {"mkv", "mp4", "avi", "m4v", "mov", "ts", "webm", "wmv"}


@dataclass
class Parsed:
    title: str = ""
    season: int | None = None
    episode: int | None = None
    episode_end: int | None = None  # multi-episode files: E01-E03 -> episode=1, episode_end=3
    year: int | None = None
    quality: str | None = None  # 2160p / 1080p / 720p / 480p
    source: str | None = None  # WEB-DL / WEBRip / HDTV / BluRay
    part: int | None = None  # split uploads: "חלק 1", "part 2", ".001"
    part_total: int | None = None
    subs_he: bool = False  # מתורגם
    dubbed: bool = False  # מדובב
    ext: str | None = None
    tags: list[str] = field(default_factory=list)
    alt_title: str = ""  # the caption's title when the file name's differs: tried when the file name's doesn't match

    @property
    def kind(self) -> str:
        return "episode" if self.episode is not None or self.season is not None else "movie"


# --- markers ---------------------------------------------------------------
# Every pattern that marks "the title ends here". Order matters: most specific first.
_SXE = [
    # S02E05, S2E5, S02E05-E07, S02E05E06, S02 E05
    re.compile(r"\bS(?P<s>\d{1,2})[ ._-]?E(?P<e>\d{1,3})(?:[ ._-]?-?[ ._-]?E?(?P<e2>\d{1,3}))?(?!\d)", re.I),
    # 2x05
    re.compile(r"(?<![\dx])(?P<s>\d{1,2})x(?P<e>\d{2,3})(?!\d)", re.I),
    # עונה 2 פרק 5 / עונה 2, פרק 5 / עונה 2 - פרק 5-6
    re.compile(r"עונה\s*(?P<s>\d{1,2})\W{0,4}פרק(?:ים)?\s*(?P<e>\d{1,3})(?:\s*[-–]\s*(?P<e2>\d{1,3}))?"),
    # ע2 פ5 / ע'2 פ'5 / ע.2 פ.5
    re.compile(r"(?<![֐-׿])ע['׳.]?\s*(?P<s>\d{1,2})\s*פ['׳.]?\s*(?P<e>\d{1,3})(?!\d)"),
    # Season 2 Episode 5
    re.compile(r"\bSeason\W{0,2}(?P<s>\d{1,2})\W{0,4}Episode\W{0,2}(?P<e>\d{1,3})", re.I),
]
_EP_ONLY = [
    re.compile(r"פרק(?:ים)?\s*(?P<e>\d{1,3})(?:\s*[-–]\s*(?P<e2>\d{1,3}))?"),
    re.compile(r"\b(?:Ep(?:isode)?|E)[ ._-]?(?P<e>\d{1,3})(?!\d)", re.I),
]
_SEASON_ONLY = [
    re.compile(r"עונה\s*(?P<s>\d{1,2})"),
    re.compile(r"\bS(?P<s>\d{1,2})(?![\dE])\b", re.I),
    re.compile(r"\bSeason[ ._-]?(?P<s>\d{1,2})\b", re.I),
]
_YEAR = re.compile(r"(?:^|[\s.(\[_-])(?P<y>19[3-9]\d|20[0-4]\d)(?=$|[\s.)\]_-])")
_QUALITY = re.compile(r"\b(?P<q>2160p|4K|UHD|1080[pi]|720p|576p|480p|360p)\b", re.I)
_SOURCE = re.compile(r"\b(?P<src>WEB[ .-]?DL|WEB[ .-]?Rip|WEB|HDTV|Blu[ .-]?Ray|BDRip|BRRip|DVDRip|HDRip)\b", re.I)
_PART_HE = re.compile(r"חלק\s*(?P<p>\d{1,2})(?:\s*(?:מתוך|/)\s*(?P<t>\d{1,2}))?")
_PART_EN = re.compile(r"\b(?:part|pt|cd)[ ._-]?(?P<p>\d{1,2})(?:\s*(?:of|/)\s*(?P<t>\d{1,2}))?\b", re.I)
_SPLIT_EXT = re.compile(r"\.(?P<ext>[a-z0-9]{2,4})\.(?P<p>\d{3})$", re.I)  # Show.mkv.001
_SUBS = re.compile(r"מתורגמ|מתורגם|תרגום|Heb(?:rew)?[ ._-]?Subs?|HebSub", re.I)
_DUB = re.compile(r"מדובב|Heb(?:rew)?[ ._-]?Dub", re.I)

# Noise that is never part of a title.
_NOISE = [
    re.compile(r"https?://\S+|t\.me/\S+", re.I),
    re.compile(r"@\w+"),
    re.compile(r"#\w+"),
    re.compile(r"\[[^\]]*\]|\{[^}]*\}"),
    re.compile(r"\b(?:x26[45]|h\.?26[45]|HEVC|AVC|AAC(?:2\.0)?|DDP?5\.1|AC3|10bit|HDR10?|DV|NF|AMZN|DSNP|ATVP|HMAX|KAN|YES|HOT|Reshet|Keshet|PROPER|REPACK|COMPLETE|FINAL)\b", re.I),
    re.compile(r"(?:^|\s)-\s*[A-Za-z0-9]+$"),  # release group "-NTb"
]
_GENERIC_TITLE = re.compile(r"^(?:video|file|movie|img|vid|document|telegram|untitled|new|\d{5,}|\d{1,2})(?:[ _-]\d+)*$", re.I)
_HEB_NOISE_WORDS = re.compile(r"\b(?:לצפייה|ישירה|באיכות|גבוהה|ערוץ|הצטרפו|מלא|לצפיה|חדש|בלעדי|HD)\b", re.I)


def _strip_emoji(s: str) -> str:
    s = s.replace("\u20e3", "").replace("\ufe0f", "")  # keycap digits: 2⃣ -> 2
    return "".join(ch for ch in s if unicodedata.category(ch)[0] not in ("S", "C") or ch in "\n\t")


def _clean_title(raw: str) -> str:
    s = raw
    for rx in _NOISE:
        s = rx.sub(" ", s)
    s = _strip_emoji(s)
    s = _HEB_NOISE_WORDS.sub(" ", s)
    s = re.sub(r"[._]+", " ", s)
    s = re.sub(r"[()]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -–:|,~*'\"")
    return s.strip()


def _split_ext(name: str) -> tuple[str, str | None, int | None]:
    m = _SPLIT_EXT.search(name)
    if m:
        return name[: m.start()], m.group("ext").lower(), int(m.group("p"))
    m = re.search(r"\.([A-Za-z0-9]{2,4})$", name)
    if m and m.group(1).lower() in VIDEO_EXT | {"rar", "zip", "srt"}:
        return name[: m.start()], m.group(1).lower(), None
    return name, None, None


def _parse_one(text: str) -> tuple[Parsed, int]:
    """Parse one string. Returns the result and the index where the title ends."""
    p = Parsed()
    text = re.sub(r"[._]", " ", text)  # Fauda_s05e01 / Fauda.S05E01: make word boundaries work
    cut = len(text)

    for rx in _SXE:
        m = rx.search(text)
        if m:
            p.season, p.episode = int(m.group("s")), int(m.group("e"))
            e2 = m.groupdict().get("e2")
            if e2 and int(e2) > p.episode:
                p.episode_end = int(e2)
            cut = min(cut, m.start())
            break
    if p.episode is None:
        for rx in _EP_ONLY:
            m = rx.search(text)
            if m:
                p.episode = int(m.group("e"))
                e2 = m.groupdict().get("e2")
                if e2 and int(e2) > p.episode:
                    p.episode_end = int(e2)
                cut = min(cut, m.start())
                break
        for rx in _SEASON_ONLY:
            m = rx.search(text)
            if m:
                p.season = int(m.group("s"))
                cut = min(cut, m.start())
                break

    if m := _QUALITY.search(text):
        q = m.group("q").lower()
        p.quality = "2160p" if q in ("4k", "uhd", "2160p") else q.replace("i", "p")
        cut = min(cut, m.start())
    if m := _SOURCE.search(text):
        src = re.sub(r"[ .-]", "", m.group("src")).upper()
        p.source = {"WEBDL": "WEB-DL", "WEBRIP": "WEBRip", "BLURAY": "BluRay"}.get(src, src)
        cut = min(cut, m.start())
    for rx in (_PART_HE, _PART_EN):
        if m := rx.search(text):
            p.part = int(m.group("p"))
            p.part_total = int(m.group("t")) if m.group("t") else None
            cut = min(cut, m.start())
            break
    if _SUBS.search(text):
        p.subs_he = True
        cut = min(cut, _SUBS.search(text).start())
    if _DUB.search(text):
        p.dubbed = True
        cut = min(cut, _DUB.search(text).start())

    years = list(_YEAR.finditer(text))
    if years:
        # A year at the very start is usually part of the title ("1917", "2012").
        y = next((m for m in years if m.start("y") > 0), None)
        if y:
            p.year = int(y.group("y"))
            cut = min(cut, y.start())

    p.title = _clean_title(text[:cut])
    return p, cut


def _merge(a: Parsed, b: Parsed) -> Parsed:
    """Fill a's blanks from b."""
    for f in ("season", "episode", "episode_end", "year", "quality", "source", "part", "part_total"):
        if getattr(a, f) is None and getattr(b, f) is not None:
            setattr(a, f, getattr(b, f))
    a.subs_he = a.subs_he or b.subs_he
    a.dubbed = a.dubbed or b.dubbed
    if not a.title:
        a.title = b.title
    return a


def _usable(title: str) -> bool:
    return bool(title) and not _GENERIC_TITLE.match(title) and len(title) >= 2


def parse(file_name: str | None, caption: str | None = None) -> Parsed:
    """Parse a Telegram upload. The file name wins for title when it looks real;
    otherwise the caption's first meaningful line does. Numbers are merged from both."""
    fn_base, ext, split_part = _split_ext(file_name or "")
    from_file, _ = _parse_one(fn_base) if fn_base else (Parsed(), 0)
    from_file.ext = ext
    if split_part is not None and from_file.part is None:
        from_file.part = split_part

    from_cap = Parsed()
    if caption:
        lines = [ln for ln in caption.splitlines() if _clean_title(ln)]
        # Prefer the first line that carries a title; fall back to the whole caption for numbers.
        for ln in lines[:4]:
            cand, _ = _parse_one(ln)
            if _usable(cand.title):
                from_cap = _merge(cand, _parse_one(" ".join(lines))[0])
                break
        else:
            from_cap = _parse_one(" ".join(lines))[0]

    if not _usable(from_file.title):
        from_file.title = from_cap.title if _usable(from_cap.title) else ""
    elif _usable(from_cap.title) and title_key(from_cap.title) != title_key(from_file.title):
        # Uploaders rename files to junk ("6_c4748edb", "direct_1797172195.variant-1") while the caption stays clean.
        from_file.alt_title = from_cap.title
    result = _merge(from_file, from_cap)
    if result.episode is not None and result.season is None:
        result.season = 1
    return result


def title_key(title: str) -> str:
    """Normalised key for grouping: lowercase, no punctuation, Hebrew niqqud removed."""
    s = unicodedata.normalize("NFKD", title)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^\w֐-׿]+", " ", s.lower())
    s = re.sub(r"^(?:the|ה)\s+", "", s.strip())
    return re.sub(r"\s+", " ", s).strip()
