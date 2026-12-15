"""Builders for the pure-rule tests (no I/O). All data is invented."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from media_vote.link import link
from media_vote.model import ArrFile, Entity, JfItem, Request, User, UserData

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=400)
RECENT = NOW - timedelta(days=20)

ALICE = User("a" * 32, "alice", True)
BOB = User("b" * 32, "bob")
CAROL = User("c" * 32, "carol")
USERS = [ALICE, BOB, CAROL]
KNOWN = {u.id: u for u in USERS}


def iid(n: int) -> str:
    return f"{n:032x}"


def movie(arr_id: int = 1, added=OLD, path: str = "/lib/Movies/Film (2000)/film.mkv", tmdb: int = 100) -> Entity:
    folder = path.rsplit("/", 1)[0]
    return Entity(f"movie:radarr:{arr_id}", "movie", "radarr", arr_id, f"Film {arr_id}", 2000, tmdb, None, None,
                  folder, folder, [ArrFile(arr_id * 10, path, path, 1000, added)], 1000)


def series(arr_id: int = 2, seasons: dict[int, int] | None = None, added=OLD, tvdb: int = 200,
           folder: str = "/lib/Shows/Show") -> Entity:
    """seasons: Sonarr season number -> number of episode files."""
    seasons = {1: 2, 2: 2} if seasons is None else seasons
    files = []
    fid = arr_id * 100
    for s, n in sorted(seasons.items()):
        for e in range(n):
            fid += 1
            p = f"{folder}/S{s:02d}E{e + 1:02d}.mkv"
            files.append(ArrFile(fid, p, p, 1000, added, s))
    return Entity(f"series:sonarr:{arr_id}", "series", "sonarr", arr_id, f"Show {arr_id}", 2001, tvdb + 1, tvdb, None,
                  folder, folder, files, 1000 * len(files))


def movie_items(e: Entity, ids: list[str], libraries: list[str] | None = None) -> list[JfItem]:
    libs = libraries or ["Movies"] * len(ids)
    return [JfItem(i, "Movie", e.title, 2000, lib, [e.files[0].path]) for i, lib in zip(ids, libs, strict=True)]


def series_items(e: Entity, series_id: str, base: int, jf_season=lambda s: s) -> tuple[list[JfItem], dict[int, str]]:
    """Jellyfin items for a series entity; `jf_season` maps Sonarr season -> Jellyfin ParentIndexNumber
    (to model libraries that number seasons differently). Returns items and file id -> episode item."""
    items = [JfItem(series_id, "Series", e.title, 2001, "Shows", [])]
    seasons = {}
    by_file = {}
    for n, f in enumerate(e.files):
        js = jf_season(f.season)
        sid = seasons.setdefault(js, iid(base + 900 + js))
        ep = iid(base + n)
        items.append(JfItem(ep, "Episode", f"ep {n}", 2001, "Shows", [f.path], series_id=series_id, season_id=sid))
        by_file[f.id] = ep
    for js, sid in seasons.items():
        items.append(JfItem(sid, "Season", f"Season {js}", 2001, "Shows", [], series_id=series_id))
    return items, by_file


def req(rid: int, kind: str, user: str | None, ext: int | None, tmdb=None, tvdb=None, status=5, seasons=None,
        created=OLD, is4k=False) -> Request:
    return Request(rid, status, kind, is4k, created, user, {u.id: u.name for u in USERS}.get(user), rid + 1000,
                   tmdb, tvdb, 0, ext, created, list(seasons or []))


def played(at=RECENT, **kw) -> UserData:
    return UserData(played=True, play_count=1, last_played=at, **kw)


def linked(entities, items):
    return link(entities, items)
