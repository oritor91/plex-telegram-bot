"""Resolve a parsed post title to a canonical show/movie.

Order: remembered alias -> existing Plex folder (fuzzy, Hebrew or English) -> TMDB
(Hebrew original names match well) -> Sonarr/Radarr lookup. Every answer, including
"no match", is remembered so each raw title costs at most one network round-trip.
"""
from __future__ import annotations

import logging
import os
import re
import time

import aiohttp
from rapidfuzz import fuzz, process

from .catalog import Catalog
from .config import Settings
from .drive import DriveStuck, guarded
from .parse import Parsed, title_key

log = logging.getLogger("tgscout.match")
FUZZY_MIN = 88
_FOLDER_YEAR = re.compile(r"[ ._]*\((\d{4})\)\s*$")
# Plex reads an id in the folder name ("The Chef (2020) {tmdb-112646}") and matches exactly that title.
FOLDER_TAG = re.compile(r"\s*[{\[](?:tmdb|tvdb|imdb)-[\w]+[}\]]", re.I)


def folder_name_key(folder: str) -> tuple[str, int | None]:
    folder = FOLDER_TAG.sub("", folder).strip()
    m = _FOLDER_YEAR.search(folder)
    year = int(m.group(1)) if m else None
    base = folder[: m.start()] if m else folder
    return title_key(base.replace("_", " ").replace(".", " ")), year


class Matcher:
    def __init__(self, s: Settings, cat: Catalog, http: aiohttp.ClientSession | None = None):
        self.s, self.cat, self.http = s, cat, http
        self.folders: dict[str, dict] = {}  # key -> {folder, kind, kids, year}
        self._folders_at = 0.0
        self._miss: dict[str, float] = {}  # raw key -> when we last failed to match it

    async def refresh_folders(self, max_age=600) -> None:
        if time.time() - self._folders_at < max_age and self.folders:
            return
        def scan():
            out = {}
            for kind in ("episode", "movie"):
                for kids in (False, True):
                    d = self.s.lib_dir(kind, kids)
                    try:
                        names = os.listdir(d)
                    except OSError:
                        continue
                    for n in names:
                        if n.startswith("."):
                            continue
                        k, y = folder_name_key(n)
                        if k:
                            out.setdefault(k, {"folder": str((d / n).relative_to(self.s.media_root)),
                                               "name": _FOLDER_YEAR.sub("", FOLDER_TAG.sub("", n).strip()).replace("_", " ").strip(),
                                               "kind": "show" if kind == "episode" else "movie",
                                               "kids": kids, "year": y})
            return out
        try:  # the media drive can wedge; never let that hang the caller
            self.folders = await guarded(scan, timeout=15)
            self._folders_at = time.time()
        except DriveStuck as e:
            log.warning("listing library folders failed (%s); keeping the old index", e)

    def _local(self, key: str, kind: str | None) -> dict | None:
        if key in self.folders:
            return self.folders[key]
        cands = {k: v for k, v in self.folders.items() if kind is None or v["kind"] == kind}
        hit = process.extractOne(key, list(cands), scorer=fuzz.token_sort_ratio, score_cutoff=FUZZY_MIN)
        return cands[hit[0]] if hit else None

    async def _tmdb_get(self, path: str, params: dict) -> dict:
        async with self.http.get("https://api.themoviedb.org/3" + path, params=params,
                                 headers={"Authorization": f"Bearer {self.s.tmdb_token}"},
                                 timeout=aiohttp.ClientTimeout(total=10)) as r:
            return await r.json()

    async def _tmdb(self, raw: str, kind: str, year: int | None) -> dict | None:
        """Search TMDB in Hebrew and English. Channels post foreign titles under their Hebrew release
        names (מקמאפיה = McMafia), which only the he-IL search sees. Accept a result only when the post
        title really is that title in some language; prefer one whose year matches."""
        if not (self.http and self.s.tmdb_token):
            return None
        path = "/search/" + ("tv" if kind == "show" else "movie")
        rk = title_key(raw)
        best = None
        for lang in ("he-IL", "en-US"):
            params = {"query": raw, "language": lang}
            try:
                res = (await self._tmdb_get(path, params)).get("results", [])
            except Exception as e:  # noqa: BLE001
                log.info("tmdb lookup failed for %r: %s", raw, e)
                return None
            for x in res[:8]:
                names = [x.get("name") or x.get("title") or "", x.get("original_name") or x.get("original_title") or ""]
                score = max(fuzz.token_sort_ratio(rk, title_key(n)) for n in names if n) if any(names) else 0
                if score < FUZZY_MIN:
                    continue
                date = x.get("first_air_date") or x.get("release_date") or ""
                y = int(date[:4]) if date[:4].isdigit() else None
                rank = (score >= 99) + (2 if year and y == year else 0) - (3 if year and y and abs(y - year) > 1 else 0)
                if best is None or rank > best[0]:
                    best = (rank, x, y)
            if best and best[0] >= 1:
                break
        if not best or best[0] < 0:
            return None
        _, x, y = best
        try:  # the English name for the folder
            en = await self._tmdb_get(("/tv/" if kind == "show" else "/movie/") + str(x["id"]), {"language": "en-US"})
        except Exception:  # noqa: BLE001
            en = {}
        name = en.get("name") or en.get("title") or x.get("original_name") or x.get("original_title")
        orig = x.get("original_name") or x.get("original_title") or ""
        alt = raw if title_key(raw) != title_key(name) else (orig if orig != name else None)
        poster = en.get("poster_path") or x.get("poster_path")
        return {"name": name, "name_alt": alt, "tmdb_id": x["id"], "year": y,
                "poster": f"https://image.tmdb.org/t/p/w342{poster}" if poster else None}

    async def resolve(self, p: Parsed) -> dict | None:
        """Returns the titles row (inserted/updated) or None when unmatched."""
        if not p.title:
            return None
        parts = [x.strip() for x in re.split(r"\s[/|]\s", p.title) if x.strip()]
        if len(parts) > 1:  # "פגוש את הפוקרס / פגוש את ההורים 2": two names for one title
            import dataclasses
            for part in parts:
                if t := await self._resolve_one(dataclasses.replace(p, title=part)):
                    self.cat.put_alias(title_key(p.title), t["title_key"])
                    return t
            return None
        if t := await self._resolve_one(p):
            return t
        if p.alt_title:  # the file name was junk or unknown: try the caption's title
            import dataclasses
            return await self._resolve_one(dataclasses.replace(p, title=p.alt_title, alt_title=""))
        return None

    async def _resolve_one(self, p: Parsed) -> dict | None:
        raw_key = title_key(p.title)
        kind = "show" if p.kind == "episode" else "movie"
        if (k := self.cat.resolve_alias(raw_key)) and (t := self.cat.title(k)):
            return t
        if time.time() - self._miss.get(raw_key, 0) < 6 * 3600:
            return None
        await self.refresh_folders()

        local = self._local(raw_key, kind)
        meta = None
        if not local:
            meta = await self._tmdb(p.title, kind, p.year if kind == "movie" else None)
            if meta:  # the English (or original) name may match a folder we already have
                local = self._local(title_key(meta["name"]), kind) or (
                    meta["name_alt"] and self._local(title_key(meta["name_alt"]), kind))
        if not local and not meta:
            self._miss[raw_key] = time.time()
            return None

        if local:
            canon = folder_name_key(os.path.basename(local["folder"]))[0]
            row = {"title_key": canon, "kind": local["kind"], "name": local["name"], "folder": local["folder"],
                   "kids": int(local["kids"]), "year": local["year"]}
        else:
            canon = title_key(meta["name"])
            row = {"title_key": canon, "kind": kind, "name": meta["name"], "year": meta["year"]}
        if meta:
            row |= {"name_alt": meta["name_alt"], "tmdb_id": meta["tmdb_id"], "poster": meta["poster"]}
        elif p.title and title_key(p.title) != canon:
            row["name_alt"] = p.title
        self.cat.upsert_title(row)
        self.cat.put_alias(raw_key, canon)
        return self.cat.title(canon)
