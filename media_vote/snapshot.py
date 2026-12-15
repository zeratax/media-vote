"""Read everything the rules need from Jellyfin, Radarr, Sonarr, Seerr, qBittorrent and the disk.

Any source that fails raises: a run with missing data decides nothing (rule 5). The only writes
anywhere in here are none: every client used by `take()` may be read-only.
"""

from __future__ import annotations

import hmac
import os
import stat as stat_mod
import sys
import urllib.parse
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable

from .clients import Arr, Jellyfin, QBittorrent, Seerr
from .config import Config, under
from .http import DataError
from .link import Linkage, link, request_targets
from .rules import resolve_requester
from .model import (ArrFile, Entity, JfItem, Request, Stat, Torrent, TorrentFile, User, UserData, norm_id,
                    entity_key, parse_time)


@dataclass
class Sources:
    jellyfin: Jellyfin
    radarr: Arr
    sonarr: Arr
    seerr: Seerr
    qbit: QBittorrent

    def calls(self, since: float = 0.0) -> list[dict]:
        """Every call of every client since `since` (epoch seconds), in order."""
        out = []
        for c in (self.jellyfin, self.radarr, self.sonarr, self.seerr, self.qbit):
            out += [{"service": c.http.name, **x} for x in c.http.call_log() if x["at"] >= since]
        return sorted(out, key=lambda x: x["at"])


def build_sources(cfg: Config, write: bool, jellyfin_write: bool = False) -> Sources:
    """`write=False` gives Radarr/Sonarr/Seerr/qBittorrent clients that refuse anything but GET
    (dry run, candidates, plans). Jellyfin writes (collection, messages, device cleanup) never
    touch media and are allowed separately."""
    k = cfg.keys
    return Sources(
        jellyfin=Jellyfin(cfg.urls["jellyfin"], k.get("jellyfin"), allow_write=jellyfin_write),
        radarr=Arr("radarr", cfg.urls["radarr"], k.get("radarr"), allow_write=write),
        sonarr=Arr("sonarr", cfg.urls["sonarr"], k.get("sonarr"), allow_write=write),
        seerr=Seerr(cfg.urls["seerr"], k.get("seerr"), allow_write=write),
        qbit=QBittorrent(cfg.urls["qbittorrent"], cfg.qbit_user, cfg.qbit_password, allow_write=write),
    )


@dataclass
class Snapshot:
    now: datetime
    users: list[User] = field(default_factory=list)  # voting users (ignored users left out)
    known_users: dict[str, User] = field(default_factory=dict)  # every current Jellyfin user
    entities: dict[str, Entity] = field(default_factory=dict)
    items: dict[str, JfItem] = field(default_factory=dict)
    userdata: dict[tuple[str, str], UserData] = field(default_factory=dict)
    linkage: Linkage = field(default_factory=Linkage)
    requests: list[Request] = field(default_factory=list)
    requests_by_key: dict[str, list[Request]] = field(default_factory=lambda: defaultdict(list))
    unresolved_requests: list[Request] = field(default_factory=list)
    stats: dict[str, Stat] = field(default_factory=dict)
    torrents: list[Torrent] | None = None
    playing: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    proposable_libraries: set[str] = field(default_factory=set)  # Jellyfin movies/tvshows libraries
    root_folders: dict[str, list[str]] = field(default_factory=dict)  # service -> host paths
    recycle: dict[str, dict] = field(default_factory=dict)  # service -> {bin, days}
    torrent_roots: list[str] = field(default_factory=list)
    full: bool = True

    @property
    def users_by_id(self) -> dict[str, User]:
        return {u.id: u for u in self.users}

    def date_created(self) -> dict[str, datetime | None]:
        return {i: it.date_created for i, it in self.items.items()}


def is_privileged(policy: dict) -> bool:
    """Jellyfin admin or allowed to delete media: such a user's token must never sit in the web
    unit (it could delete from Jellyfin), so the web revokes it right after sign-in."""
    return bool(policy.get("IsAdministrator") or policy.get("EnableContentDeletion")
                or policy.get("EnableContentDeletionFromFolders"))


def stat_path(path: str | None) -> Stat | None:
    """lstat: the entry itself (a symlink is reported as the link, see stat_entry)."""
    if not path:
        return None
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return Stat(st.st_dev, st.st_ino, st.st_nlink, st.st_size)


def stat_entry(path: str | None) -> tuple[Stat | None, bool]:
    """(stat, is_symlink). For a symlink the stat is its TARGET's (None if dangling), so a
    cross-seed made of symlinks still groups with the data it points at."""
    if not path:
        return None, False
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None, False
    if stat_mod.S_ISLNK(st.st_mode):
        try:
            t = os.stat(path)
        except OSError:
            return None, True
        return Stat(t.st_dev, t.st_ino, t.st_nlink, t.st_size), True
    return Stat(st.st_dev, st.st_ino, st.st_nlink, st.st_size), False


def _jf_item(cfg: Config, d: dict, library: str | None) -> JfItem:
    raw = []
    for ms in d.get("MediaSources") or []:
        if ms.get("Path"):
            raw.append(ms["Path"])
    if not raw and d.get("Path"):
        raw.append(d["Path"])
    paths, unmapped = [], 0
    for p in raw:
        h = cfg.to_host("jellyfin", p)
        if h:
            paths.append(h)
        else:
            unmapped += 1
    return JfItem(
        id=d["Id"], type=d.get("Type", ""), name=d.get("Name") or "", year=d.get("ProductionYear"),
        library=library, paths=sorted(set(paths)), unmapped=unmapped,
        series_id=d.get("SeriesId"), season_id=d.get("SeasonId"),
        date_created=parse_time(d.get("DateCreated")),
    )


PROPOSABLE = ("movies", "tvshows")
# Libraries that only reference items of other libraries (no files of their own).
REFERENCE_ONLY = ("boxsets", "playlists")


def jellyfin_structure(cfg: Config, jf: Jellyfin) -> tuple[dict[str, JfItem], set[str]]:
    """Movie/Series/Season/Episode items of EVERY library (a vote, play or favorite in a mixed or
    home-video library protects too), and the names of the movies/tvshows libraries (only titles
    shown there are ever proposed). movies/tvshows libraries are read first, so an item keeps
    the library it lives in."""
    items: dict[str, JfItem] = {}
    proposable: set[str] = set()
    base = {"Recursive": "true", "EnableImageTypes": "None", "EnableUserData": "false"}
    libs = [lib for lib in jf.media_folders() if lib.get("CollectionType") not in REFERENCE_ONLY]
    libs.sort(key=lambda lib: 0 if lib.get("CollectionType") in PROPOSABLE else 1)
    for lib in libs:
        name, pid, ctype = lib.get("Name"), lib["Id"], lib.get("CollectionType")
        if ctype in PROPOSABLE:
            proposable.add(name)
        rows = []
        if ctype != "tvshows":
            rows += jf.items({**base, "ParentId": pid, "IncludeItemTypes": "Movie",
                              "Fields": "Path,MediaSources,DateCreated,ProviderIds"})
        if ctype != "movies":
            rows += jf.items({**base, "ParentId": pid, "IncludeItemTypes": "Series,Season",
                              "Fields": "Path,DateCreated,ProviderIds"})
            eps = jf.items({**base, "ParentId": pid, "IncludeItemTypes": "Episode",
                            "Fields": "Path,MediaSourceCount,DateCreated"})
            multi = [e["Id"] for e in eps if (e.get("MediaSourceCount") or 1) > 1]
            if multi:
                full = {e["Id"]: e for e in jf.items_by_ids(multi, {**base, "Fields": "Path,MediaSources,DateCreated"})}
                eps = [full.get(e["Id"], e) for e in eps]
            rows += eps
        for d in rows:
            if d["Id"] not in items:
                items[d["Id"]] = _jf_item(cfg, d, name)
    return items, proposable


def jellyfin_userdata(jf: Jellyfin, users: list[User], item_ids: Iterable[str] | None) -> dict[tuple[str, str], UserData]:
    out: dict[tuple[str, str], UserData] = {}
    params = {"EnableImageTypes": "None", "Fields": "", "EnableUserData": "true"}
    ids = None if item_ids is None else sorted(set(item_ids))
    for u in users:
        if ids is None:
            rows = jf.items({**params, "userId": u.id, "Recursive": "true",
                             "IncludeItemTypes": "Movie,Series,Season,Episode"})
        else:
            rows = jf.items_by_ids(ids, {**params, "userId": u.id})
        for d in rows:
            if d.get("UserData") is not None:
                out[(u.id, d["Id"])] = UserData.from_json(d["UserData"])
    return out


def arr_entities(cfg: Config, radarr: Arr, sonarr: Arr, series_ids: set[int] | None) -> dict[str, Entity]:
    out: dict[str, Entity] = {}
    for m in radarr.entities():
        files = []
        mf = m.get("movieFile")
        if m.get("hasFile") and mf:
            files.append(ArrFile(int(mf["id"]), mf.get("path") or "", cfg.to_host("radarr", mf.get("path")),
                                 int(mf.get("size") or 0), parse_time(mf.get("dateAdded"))))
        e = Entity(entity_key("radarr", m["id"]), "movie", "radarr", int(m["id"]), m.get("title") or "",
                   m.get("year") or None, m.get("tmdbId") or None, None, m.get("imdbId") or None,
                   m.get("path") or "", cfg.to_host("radarr", m.get("path")), files, int(m.get("sizeOnDisk") or 0))
        out[e.key] = e
    for s in sonarr.entities():
        sid = int(s["id"])
        e = Entity(entity_key("sonarr", sid), "series", "sonarr", sid, s.get("title") or "", s.get("year") or None,
                   s.get("tmdbId") or None, s.get("tvdbId") or None, s.get("imdbId") or None,
                   s.get("path") or "", cfg.to_host("sonarr", s.get("path")), [],
                   int((s.get("statistics") or {}).get("sizeOnDisk") or 0))
        if series_ids is None or sid in series_ids:
            if int((s.get("statistics") or {}).get("episodeFileCount") or 0) > 0:
                for f in sonarr.episode_files(sid):
                    e.files.append(ArrFile(int(f["id"]), f.get("path") or "", cfg.to_host("sonarr", f.get("path")),
                                           int(f.get("size") or 0), parse_time(f.get("dateAdded")),
                                           int(f["seasonNumber"]) if f.get("seasonNumber") is not None else None))
        out[e.key] = e
    return out


def torrent_index(cfg: Config, qbit: QBittorrent) -> list[Torrent]:
    out = []
    for t in qbit.torrents():
        files = []
        save = t.get("save_path") or ""
        for f in qbit.files(t["hash"]):
            raw = save.rstrip("/") + "/" + f["name"] if f.get("name") else None
            host = cfg.to_host("qbittorrent", raw) if raw else None
            st, link = stat_entry(host)
            files.append(TorrentFile(host, int(f.get("size") or 0), st, symlink=link))
        out.append(Torrent.from_json(t, files))
    return out


def take(
    cfg: Config,
    src: Sources,
    now: datetime,
    keys: set[str] | None = None,
    torrents: bool = True,
    log=None,
) -> Snapshot:
    """A full snapshot (`keys=None`, the weekly run) or one scoped to some entities (the daily run:
    user data only for their items, episode files only for their series)."""
    log = log or (lambda *a: print(*a, file=sys.stderr, flush=True))
    snap = Snapshot(now=now, full=keys is None)
    ignored = {n.lower() for n in cfg.ignored_users}
    for u in src.jellyfin.users():
        pol = u.get("Policy") or {}
        uid = norm_id(u["Id"])
        user = User(uid, u.get("Name") or uid, bool(pol.get("IsAdministrator")), bool(pol.get("IsDisabled")),
                    privileged=is_privileged(pol))
        snap.known_users[user.id] = user
        if user.name.lower() not in ignored:
            snap.users.append(user)
    log(f"jellyfin: {len(snap.known_users)} users ({len(snap.users)} voting)")
    snap.items, snap.proposable_libraries = jellyfin_structure(cfg, src.jellyfin)
    log(f"jellyfin: {len(snap.items)} items")

    series_ids = None
    if keys is not None:
        series_ids = {int(k.split(":")[2]) for k in keys if k.startswith("series:sonarr:")}
    snap.entities = arr_entities(cfg, src.radarr, src.sonarr, series_ids)
    log(f"arr: {len(snap.entities)} entities")
    for svc, client in (("radarr", src.radarr), ("sonarr", src.sonarr)):
        snap.root_folders[svc] = [h for h in (cfg.to_host(svc, r.get("path")) for r in client.root_folders()) if h]
        mm = client.media_management()
        snap.recycle[svc] = {"bin": mm.get("recycleBin") or "", "days": int(mm.get("recycleBinCleanupDays") or 0),
                             "host_bin": cfg.to_host(svc, mm.get("recycleBin")) if mm.get("recycleBin") else None}

    if keys is not None:
        # Daily: link only the entities in scope (their files are the only ones loaded).
        scoped = {k: e for k, e in snap.entities.items() if k in keys}
        snap.linkage = link(list(scoped.values()), list(snap.items.values()))
    else:
        snap.linkage = link(list(snap.entities.values()), list(snap.items.values()))
    item_ids = None
    if keys is not None:
        item_ids = set()
        for k in keys:
            el = snap.linkage.by_entity.get(k)
            if el:
                item_ids |= el.all_items
    snap.userdata = jellyfin_userdata(src.jellyfin, snap.users, item_ids)
    log(f"jellyfin: {len(snap.userdata)} user-data rows")

    check_seerr_servers(cfg, src.seerr)
    snap.requests = [Request.from_json(r) for r in src.seerr.requests()]
    check_requesters(snap.requests, snap.known_users)
    assign_requests(cfg, snap)
    log(f"seerr: {len(snap.requests)} requests ({len(snap.unresolved_requests)} unresolved)")

    for k, e in snap.entities.items():
        if keys is not None and k not in keys:
            continue
        for f in e.files:
            st = stat_path(f.path)
            if st:
                snap.stats[f.path] = st

    for s in src.jellyfin.sessions(active_within=300):
        np = s.get("NowPlayingItem") or {}
        if np.get("Id"):
            snap.playing[np["Id"]].append(s.get("UserName") or s.get("UserId") or "?")

    if torrents:
        snap.torrents = torrent_index(cfg, src.qbit)
        log(f"qbittorrent: {len(snap.torrents)} torrents")
    return snap


GONE_MAX, GONE_SHARE = 10, 0.10


def check_requesters(requests: list[Request], users: dict[str, User]) -> None:
    """Safety valve for owner decision A: if many requesters look gone at once (more than 10, or
    more than 10 % of the active requests), something is off (an empty or wrong user list, a
    changed id format): fail the run instead of releasing all those requests."""
    active = [r for r in requests if r.status in (1, 2, 5)]
    gone = [r for r in active if resolve_requester(r, users)[1] == "gone"]
    if len(gone) > GONE_MAX or len(gone) > GONE_SHARE * len(active):
        raise DataError(f"{len(gone)} of {len(active)} active requests have no (enabled) Jellyfin user; "
                        f"refusing to release them all at once (check the Jellyfin user list and Seerr's users)")


def check_seerr_servers(cfg: Config, seerr: Seerr) -> None:
    """The configured Seerr service ids must be Seerr's non-4K Radarr/Sonarr servers that are the
    configured Radarr/Sonarr (same API key; without a key in the answer, the same port): requests
    are linked through `externalServiceId`, which only means something for that server."""
    for svc, want in (("radarr", cfg.seerr_radarr_service_id), ("sonarr", cfg.seerr_sonarr_service_id)):
        servers = seerr.servers(svc)
        match = [x for x in servers if isinstance(x, dict) and x.get("id") == want and not x.get("is4k")]
        if not match:
            have = sorted((x.get("id"), bool(x.get("is4k"))) for x in servers if isinstance(x, dict))
            raise DataError(f"seerr has no non-4K {svc} server with id {want} (servers: id, 4K = {have}); "
                            f"set seerrServiceIds.{svc}")
        x = match[0]
        ours = cfg.keys.get(svc)
        if x.get("apiKey"):
            if not ours or not hmac.compare_digest(str(x["apiKey"]), ours):
                raise DataError(f"seerr's {svc} server {want} ({x.get('hostname')}:{x.get('port')}) uses another "
                                f"API key than the configured {svc}: not the same {svc}")
        else:
            port = urllib.parse.urlsplit(cfg.urls[svc]).port
            if port is None or str(x.get("port")) != str(port):
                raise DataError(f"seerr's {svc} server {want} ({x.get('hostname')}:{x.get('port')}) cannot be "
                                f"matched to {cfg.urls[svc]}")


def assign_requests(cfg: Config, snap: Snapshot) -> None:
    """requests_by_key from snap.requests. A request that could mean several titles is marked
    ambiguous and filed under every one of them (fail closed)."""
    snap.requests_by_key = defaultdict(list)
    snap.unresolved_requests = []
    for r in snap.requests:
        if r.status not in (1, 2, 5):
            continue
        keys, ambiguous = request_targets(r, snap.entities, cfg.seerr_radarr_service_id, cfg.seerr_sonarr_service_id)
        r.ambiguous = ambiguous
        if not keys:
            snap.unresolved_requests.append(r)
        for k in sorted(keys):
            snap.requests_by_key[k].append(r)


def library_roots(cfg: Config, snap: Snapshot) -> list[str]:
    """Where deletions may happen: the arr root folders (mapped), each under library_root."""
    roots = []
    for svc in ("radarr", "sonarr"):
        for r in snap.root_folders.get(svc, []):
            if under(r, cfg.library_root):
                roots.append(r)
    return roots


def forbidden_roots(cfg: Config, snap: Snapshot) -> list[str]:
    out = list(cfg.forbidden_roots())
    for rb in snap.recycle.values():
        if rb.get("host_bin"):
            out.append(rb["host_bin"])
    return out
