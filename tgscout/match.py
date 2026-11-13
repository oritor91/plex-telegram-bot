"""Resolve a parsed post title to a canonical show/movie.

Order: remembered alias -> existing Plex folder (fuzzy, Hebrew or English) -> TMDB
(Hebrew original names match well) -> Sonarr/Radarr lookup. Every answer, including
"no match", is remembered so each raw title costs at most one network round-trip.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time

import aiohttp
from rapidfuzz import fuzz, process

from .catalog import Catalog
from .config import Settings
from .parse import Parsed, title_key

log = logging.getLogger("tgscout.match")
FUZZY_MIN = 88
_FOLDER_YEAR = re.compile(r"[ ._]*\((\d{4})\)\s*$")


def folder_name_key(folder: str) -> tuple[str, int | None]:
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
                                               "name": _FOLDER_YEAR.sub("", n).replace("_", " ").strip(),
                                               "kind": "show" if kind == "episode" else "movie",
                                               "kids": kids, "year": y})
            return out
        try:  # the media drive can wedge; never let that hang the caller
            self.folders = await asyncio.wait_for(asyncio.to_thread(scan), 15)
            self._folders_at = time.time()
        except asyncio.TimeoutError:
            log.warning("listing library folders timed out; keeping the old index")

    def _local(self, key: str, kind: str | None) -> dict | None:
        if key in self.folders:
            return self.folders[key]
        cands = {k: v for k, v in self.folders.items() if kind is None or v["kind"] == kind}
        hit = process.extractOne(key, list(cands), scorer=fuzz.token_sort_ratio, score_cutoff=FUZZY_MIN)
        return cands[hit[0]] if hit else None

    async def _tmdb(self, raw: str, kind: str, year: int | None) -> dict | None:
        if not (self.http and self.s.tmdb_token):
            return None
        url = "https://api.themoviedb.org/3/search/" + ("tv" if kind == "show" else "movie")
        params = {"query": raw, "language": "en-US"}
        if year:
            params["year" if kind == "movie" else "first_air_date_year"] = str(year)
        try:
            async with self.http.get(url, params=params, headers={"Authorization": f"Bearer {self.s.tmdb_token}"},
                                     timeout=aiohttp.ClientTimeout(total=10)) as r:
                res = (await r.json()).get("results", [])
        except Exception as e:  # noqa: BLE001
            log.info("tmdb lookup failed for %r: %s", raw, e)
            return None
        rk = title_key(raw)
        for x in res[:5]:
            name, orig = x.get("name") or x.get("title") or "", x.get("original_name") or x.get("original_title") or ""
            # Only accept when the post title really is this title, in either language.
            if max(fuzz.token_sort_ratio(rk, title_key(name)), fuzz.token_sort_ratio(rk, title_key(orig))) >= FUZZY_MIN:
                date = x.get("first_air_date") or x.get("release_date") or ""
                return {"name": name, "name_alt": orig if orig != name else None, "tmdb_id": x["id"],
                        "year": int(date[:4]) if date[:4].isdigit() else None,
                        "poster": f"https://image.tmdb.org/t/p/w342{x['poster_path']}" if x.get("poster_path") else None}
        return None

    async def resolve(self, p: Parsed) -> dict | None:
        """Returns the titles row (inserted/updated) or None when unmatched."""
        if not p.title:
            return None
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
