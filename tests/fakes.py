"""Fake HTTP services for the tests: one tiny threaded server per service, with routes, a request
log, and a fake world (Jellyfin + Radarr + Sonarr + Seerr + qBittorrent + a library on disk with
hardlinked torrent files). All names and ids are invented."""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

BOM = b"\xef\xbb\xbf"


@dataclass
class Req:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes

    def q(self, k: str, default: str | None = None) -> str | None:
        v = self.query.get(k)
        return v[0] if v else default

    def json(self) -> Any:
        return json.loads(self.body or b"null")

    def form(self) -> dict[str, str]:
        return {k: v[0] for k, v in urllib.parse.parse_qs(self.body.decode()).items()}


class FakeServer:
    def __init__(self, name: str, bom: bool = False):
        self.name = name
        self.bom = bom
        self.routes: list[tuple[str, re.Pattern, Callable]] = []
        self.log: list[Req] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def handle_any(self):
                u = urllib.parse.urlsplit(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                req = Req(self.command, u.path, urllib.parse.parse_qs(u.query), dict(self.headers), self.rfile.read(n) if n else b"")
                outer.log.append(req)
                for m, rx, fn in outer.routes:
                    mt = rx.fullmatch(u.path)
                    if m == self.command and mt:
                        res = fn(req, *mt.groups())
                        break
                else:
                    res = (404, {"error": "no route"})
                status, body = res[0], res[1]
                headers = res[2] if len(res) > 2 else {}
                if isinstance(body, (dict, list)) or body is None:
                    data = json.dumps(body).encode() if body is not None else b""
                    if outer.bom and data:
                        data = BOM + data
                    headers.setdefault("Content-Type", "application/json")
                elif isinstance(body, str):
                    data = body.encode()
                else:
                    data = body
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = do_PUT = handle_any

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def route(self, method: str, pattern: str, fn: Callable) -> None:
        self.routes.insert(0, (method, re.compile(pattern), fn))

    def writes(self) -> list[Req]:
        return [r for r in self.log if r.method not in ("GET", "HEAD")]

    def close(self) -> None:
        self.httpd.shutdown()


# ── the fake world ───────────────────────────────────────────────────────────────────────────

ALICE = "a" * 32  # an admin
BOB = "b" * 32
CAROL = "c" * 32
ROBOT = "d" * 32  # an ignored service account


def jid(n: int) -> str:
    return f"{n:032x}"


@dataclass
class World:
    root: Path
    jf: FakeServer
    radarr: FakeServer
    sonarr: FakeServer
    seerr: FakeServer
    qbit: FakeServer
    users: list[dict] = field(default_factory=list)
    items: list[dict] = field(default_factory=list)
    userdata: dict[tuple[str, str], dict] = field(default_factory=dict)
    movies: list[dict] = field(default_factory=list)
    series: list[dict] = field(default_factory=list)
    episode_files: dict[int, list[dict]] = field(default_factory=dict)
    history: dict[tuple[str, int], list[dict]] = field(default_factory=dict)
    requests: list[dict] = field(default_factory=list)
    torrents: list[dict] = field(default_factory=list)
    torrent_files: dict[str, list[dict]] = field(default_factory=dict)
    sessions: list[dict] = field(default_factory=list)
    recycle: dict[str, Any] = field(default_factory=lambda: {"recycleBin": "/data/.recycle/", "recycleBinCleanupDays": 7})
    deleted: list[tuple[str, int]] = field(default_factory=list)
    collections: dict[str, list[str]] = field(default_factory=dict)
    branding: dict[str, Any] = field(default_factory=lambda: {
        "LoginDisclaimer": "Hello", "CustomCss": ".backdrop.with-video { display: none; }", "SplashscreenEnabled": False})
    rating_log: list[tuple] = field(default_factory=list)
    # Seerr's Radarr/Sonarr servers: id 0 is the configured one (same API key).
    seerr_servers: dict[str, list[dict]] = field(default_factory=lambda: {
        "radarr": [{"id": 0, "name": "radarr", "hostname": "radarr", "port": 7878, "is4k": False,
                    "apiKey": "radarr-key"}],
        "sonarr": [{"id": 0, "name": "sonarr", "hostname": "sonarr", "port": 8989, "is4k": False,
                    "apiKey": "sonarr-key"}]})

    @property
    def lib(self) -> Path:
        return self.root / "lib"

    def host(self, data_path: str) -> Path:
        assert data_path.startswith("/data/")
        return self.lib / data_path[len("/data/"):]

    def config(self, **over) -> dict:
        cfg = {
            "state_dir": str(self.root / "state"),
            "public_url": "https://vote.example",
            "dry_run": True,
            "urls": {"jellyfin": self.jf.url, "radarr": self.radarr.url, "sonarr": self.sonarr.url,
                     "seerr": self.seerr.url, "qbittorrent": self.qbit.url},
            "path_maps": {"default": {"/data": str(self.lib)}},
            "library_root": str(self.lib),
            "admin_users": ["alice"],
            "ignored_users": ["robot"],
        }
        cfg.update(over)
        return cfg

    # ── builders ───────────────────────────────────────────────────────────────────────────
    def file(self, data_path: str, size: int = 1000, link_to: str | None = None) -> Path:
        p = self.host(data_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        if link_to:
            os.link(self.host(link_to), p)
        else:
            p.write_bytes(b"x" * size)
        return p

    def add_movie(self, arr_id: int, title: str, year: int, folder: str, filename: str, added: str,
                  tmdb: int, item_ids: list[str], library: str = "Movies", torrent: str | None = None,
                  size: int = 1000, history: list[str] | None = None) -> None:
        path = f"{folder}/{filename}"
        if torrent:
            self.file(f"/data/torrents/{torrent}/{filename}", size)
            self.file(path, link_to=f"/data/torrents/{torrent}/{filename}")
        else:
            self.file(path, size)
        self.movies.append({"id": arr_id, "title": title, "year": year, "path": folder, "tmdbId": tmdb,
                            "imdbId": f"tt{arr_id:07d}", "hasFile": True, "sizeOnDisk": size,
                            "movieFile": {"id": arr_id * 10, "path": path, "size": size, "dateAdded": added}})
        for iid in item_ids:
            self.items.append({"Id": iid, "Type": "Movie", "Name": title, "ProductionYear": year,
                               "Path": path, "MediaSources": [{"Path": path}], "_lib": library,
                               "DateCreated": added})
        self.history[("radarr", arr_id)] = [{"downloadId": h} for h in (history or [])]

    def add_series(self, arr_id: int, title: str, folder: str, tvdb: int, series_item: str,
                   episodes: list[tuple[int, int, str, str, int | None]], added: str, library: str = "Shows") -> None:
        """episodes: (sonarr season, file id, file name, item id, jellyfin ParentIndexNumber)."""
        files = []
        season_items = {}
        for season, fid, fname, iid, jf_season in episodes:
            path = f"{folder}/Season {season}/{fname}"
            self.file(path)
            files.append({"id": fid, "seriesId": arr_id, "seasonNumber": season, "path": path, "size": 1000,
                          "dateAdded": added})
            sid = season_items.setdefault(jf_season, jid(arr_id * 1000 + (jf_season or 0) + 500))
            self.items.append({"Id": iid, "Type": "Episode", "Name": fname, "Path": path, "SeriesId": series_item,
                               "SeasonId": sid, "ParentIndexNumber": jf_season, "_lib": library, "DateCreated": added})
        for jf_season, sid in season_items.items():
            self.items.append({"Id": sid, "Type": "Season", "Name": f"Season {jf_season}", "SeriesId": series_item,
                               "_lib": library})
        self.items.append({"Id": series_item, "Type": "Series", "Name": title, "Path": folder, "_lib": library,
                           "DateCreated": added})
        self.series.append({"id": arr_id, "title": title, "year": 2001, "path": folder + "/", "tvdbId": tvdb,
                            "tmdbId": tvdb + 1, "statistics": {"episodeFileCount": len(files), "sizeOnDisk": 1000 * len(files)}})
        self.episode_files[arr_id] = files
        self.history[("sonarr", arr_id)] = []

    def add_request(self, rid: int, kind: str, user: str | None, ext_id: int | None, tmdb: int | None = None,
                    tvdb: int | None = None, status: int = 5, seasons: list[int] | None = None,
                    created: str = "2025-01-01T00:00:00.000Z", media_id: int | None = None) -> None:
        names = {u["Id"]: u["Name"] for u in self.users}
        self.requests.append({
            "id": rid, "status": status, "type": kind, "is4k": False, "createdAt": created,
            "requestedBy": {"jellyfinUserId": user, "jellyfinUsername": names.get(user, "gone")},
            "media": {"id": media_id or rid + 100, "tmdbId": tmdb, "tvdbId": tvdb, "serviceId": 0,
                      "externalServiceId": ext_id, "mediaAddedAt": created},
            "seasons": [{"seasonNumber": s} for s in (seasons or [])]})

    def add_torrent(self, h: str, name: str, files: list[str], seeding_days: float = 30, ratio: float = 2.0,
                    progress: float = 1.0, state: str = "stoppedUP", v1: str | None = None) -> None:
        self.torrents.append({"hash": h, "infohash_v1": v1 or h, "infohash_v2": "", "name": name,
                              "save_path": "/data/torrents", "category": "x", "state": state, "progress": progress,
                              "ratio": ratio, "seeding_time": int(seeding_days * 86400)})
        self.torrent_files[h] = [{"name": f, "size": 1000} for f in files]

    def ud(self, user: str, item: str, **kw) -> None:
        d = {"Played": False, "PlayCount": 0, "IsFavorite": False, "PlaybackPositionTicks": 0}
        d.update(kw)
        self.userdata[(user, item)] = d


def make_world(root: Path) -> World:
    w = World(root, FakeServer("jellyfin", bom=True), FakeServer("radarr"), FakeServer("sonarr"),
              FakeServer("seerr"), FakeServer("qbit"))
    w.users = [
        {"Id": ALICE, "Name": "alice", "Policy": {"IsAdministrator": True, "EnableAllFolders": True}},
        {"Id": BOB, "Name": "bob", "Policy": {"IsAdministrator": False}},
        {"Id": CAROL, "Name": "carol", "Policy": {"IsAdministrator": False}},
        {"Id": ROBOT, "Name": "robot", "Policy": {"IsAdministrator": False}},
    ]
    libs = {"Movies": ("movies", jid(900001)), "Films": ("movies", jid(900002)), "Shows": ("tvshows", jid(900003)),
            "Home": ("homevideos", jid(900004)), "Mixed": (None, jid(900005)), "Boxes": ("boxsets", jid(900006))}
    _wire_jellyfin(w, libs)
    _wire_arr(w, w.radarr, "radarr")
    _wire_arr(w, w.sonarr, "sonarr")
    _wire_seerr(w)
    _wire_qbit(w)
    return w


def _page(req: Req, rows: list) -> dict:
    start = int(req.q("StartIndex", "0"))
    limit = int(req.q("Limit", "100000"))
    return {"Items": rows[start:start + limit], "TotalRecordCount": len(rows)}


def _public(item: dict) -> dict:
    return {k: v for k, v in item.items() if not k.startswith("_")}


def _wire_jellyfin(w: World, libs: dict) -> None:
    jf = w.jf

    def auth_ok(req: Req) -> bool:
        return 'Token="' in req.headers.get("Authorization", "")

    def users(req):
        return (200, w.users) if auth_ok(req) else (401, None)

    def folders(req):
        return 200, {"Items": [{"Name": n, "Id": i, "CollectionType": c} for n, (c, i) in libs.items()]}

    def items(req):
        if not auth_ok(req):
            return 401, None
        rows = list(w.items)
        if req.q("ParentId"):
            lib = next((n for n, (_, i) in libs.items() if i == req.q("ParentId")), None)
            if lib is None:
                # Jellyfin 12.0 lists a box set's children only for a user: without userId, none.
                members = set(w.collections.get(req.q("ParentId"), [])) if req.q("userId") else set()
                rows = [r for r in rows if r["Id"] in members]
            else:
                rows = [r for r in rows if r.get("_lib") == lib]
        if req.q("IncludeItemTypes"):
            types = set(req.q("IncludeItemTypes").split(","))
            if "BoxSet" in types:
                return 200, _page(req, [{"Id": cid, "Name": "Leaving soon", "Type": "BoxSet"} for cid in w.collections])
            rows = [r for r in rows if r["Type"] in types]
        if req.q("Ids"):
            ids = set(req.q("Ids").split(","))
            rows = [r for r in rows if r["Id"] in ids]
        uid = req.q("userId")
        out = []
        for r in rows:
            d = _public(r)
            if uid:
                d["UserData"] = w.userdata.get((uid, r["Id"]), {"Played": False, "PlayCount": 0, "IsFavorite": False})
            if req.q("Filters") == "IsPlayed" and not d.get("UserData", {}).get("Played"):
                continue
            out.append(d)
        return 200, _page(req, out)

    def sessions(req):
        return 200, w.sessions

    def delete_device(req):
        return 204, None

    def coll_create(req):
        cid = jid(990000 + len(w.collections))
        w.collections[cid] = [i for i in (req.q("ids") or "").split(",") if i]
        return 200, {"Id": cid}

    def coll_add(req, cid):
        w.collections.setdefault(cid, []).extend(i for i in req.q("ids").split(",") if i)
        return 204, None

    def coll_del(req, cid):
        drop = set(req.q("ids").split(","))
        w.collections[cid] = [i for i in w.collections.get(cid, []) if i not in drop]
        return 204, None

    def caller(req):
        """The user a request acts for: a user token "tok-<id>" acts for that user only; the admin
        key may name any user with ?userId= (as Jellyfin does)."""
        tok = re.search(r'Token="([^"]+)"', req.headers.get("Authorization", ""))
        if not tok:
            return None
        if tok.group(1) == "jf-admin":
            return req.q("userId")
        user = tok.group(1).removeprefix("tok-")
        if req.q("userId") and req.q("userId") != user:
            return None
        return user

    def user_data(req, iid):
        user = caller(req)
        if not user:
            return 401, None
        return 200, w.userdata.get((user, iid), {"Played": False, "PlayCount": 0, "IsFavorite": False})

    def rating(req, iid):
        user = caller(req)
        if not user:
            return 401, None
        w.rating_log.append((req.method, user, iid, req.q("likes")))
        d = w.userdata.setdefault((user, iid), {"Played": False})
        if req.method == "DELETE":
            d.pop("Likes", None)
            return 204, None
        d["Likes"] = req.q("likes") == "true"
        return 200, d

    def image(req, iid):
        return 200, b"\x89PNG fake", {"Content-Type": "image/png"}

    def branding_get(req):
        return 200, w.branding

    def branding_set(req):
        w.branding = req.json()
        return 204, None

    jf.route("GET", r"/System/Configuration/branding", branding_get)
    jf.route("POST", r"/System/Configuration/branding", branding_set)
    jf.route("GET", r"/Users", users)
    jf.route("GET", r"/Library/MediaFolders", folders)
    jf.route("GET", r"/Items", items)
    jf.route("GET", r"/Sessions", sessions)
    jf.route("DELETE", r"/Devices", delete_device)
    jf.route("POST", r"/Collections", coll_create)
    jf.route("POST", r"/Collections/(\w+)/Items", coll_add)
    jf.route("DELETE", r"/Collections/(\w+)/Items", coll_del)
    jf.route("POST", r"/UserItems/(\w+)/Rating", rating)
    jf.route("DELETE", r"/UserItems/(\w+)/Rating", rating)
    jf.route("GET", r"/Items/(\w+)/Images/Primary", image)
    jf.route("GET", r"/UserItems/(\w+)/UserData", user_data)


def _wire_arr(w: World, s: FakeServer, kind: str) -> None:
    def key_ok(req):
        return req.headers.get("X-Api-Key") == f"{kind}-key"

    def guard(fn):
        def inner(req, *a):
            return fn(req, *a) if key_ok(req) else (401, None)
        return inner

    ents = (lambda: w.movies) if kind == "radarr" else (lambda: w.series)
    ent_path = "movie" if kind == "radarr" else "series"
    s.route("GET", r"/api/v3/system/status", guard(lambda r: (200, {"version": "test"})))
    s.route("GET", r"/api/v3/config/mediamanagement", guard(lambda r: (200, dict(w.recycle))))
    s.route("GET", r"/api/v3/rootfolder", guard(lambda r: (200, [{"path": "/data/Movies"}, {"path": "/data/Films"}]
                                                            if kind == "radarr" else [{"path": "/data/Shows"}])))
    s.route("GET", rf"/api/v3/{ent_path}", guard(lambda r: (200, ents())))

    def one(req, i):
        e = next((e for e in ents() if e["id"] == int(i)), None)
        return (200, e) if e else (404, {"message": "NotFound"})

    def delete(req, i):
        e = next((e for e in ents() if e["id"] == int(i)), None)
        if e is None:
            return 404, None
        ents().remove(e)
        w.deleted.append((kind, int(i)))
        folder = w.host(e["path"].rstrip("/"))
        dest = w.lib / ".recycle" / folder.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(folder, dest)
        return 200, None

    s.route("GET", rf"/api/v3/{ent_path}/(\d+)", guard(one))
    s.route("DELETE", rf"/api/v3/{ent_path}/(\d+)", guard(delete))
    if kind == "radarr":
        s.route("GET", r"/api/v3/history/movie", guard(lambda r: (200, w.history.get(("radarr", int(r.q("movieId"))), []))))
    else:
        s.route("GET", r"/api/v3/history/series", guard(lambda r: (200, w.history.get(("sonarr", int(r.q("seriesId"))), []))))
        s.route("GET", r"/api/v3/episodefile", guard(lambda r: (200, w.episode_files.get(int(r.q("seriesId")), []))))


def _wire_seerr(w: World) -> None:
    def reqs(req):
        if req.headers.get("X-Api-Key") != "seerr-key":
            return 401, None
        take, skip = int(req.q("take")), int(req.q("skip"))
        return 200, {"pageInfo": {"results": len(w.requests)}, "results": w.requests[skip:skip + take]}

    w.seerr.route("GET", r"/api/v1/request", reqs)

    def servers(req, svc):
        if req.headers.get("X-Api-Key") != "seerr-key":
            return 401, None
        return 200, w.seerr_servers[svc]

    w.seerr.route("GET", r"/api/v1/settings/(radarr|sonarr)", servers)
    w.seerr.route("DELETE", r"/api/v1/media/(\d+)", lambda r, i: (204, None))


def _wire_qbit(w: World) -> None:
    w.qbit.route("GET", r"/api/v2/torrents/info", lambda r: (200, w.torrents))
    w.qbit.route("GET", r"/api/v2/torrents/files", lambda r: (200, w.torrent_files.get(r.q("hash"), [])))

    def delete(req):
        f = req.form()
        for h in f["hashes"].split("|"):
            t = next(t for t in w.torrents if t["hash"] == h)
            w.torrents.remove(t)
            if f.get("deleteFiles") == "true":
                for tf in w.torrent_files.pop(h):
                    p = w.host(t["save_path"] + "/" + tf["name"])
                    if p.exists():
                        p.unlink()
        return 200, ""

    w.qbit.route("POST", r"/api/v2/torrents/delete", delete)


def env_for(w: World) -> dict[str, str]:
    return {"MEDIA_VOTE_JELLYFIN_KEY": "jf-admin", "MEDIA_VOTE_RADARR_KEY": "radarr-key",
            "MEDIA_VOTE_SONARR_KEY": "sonarr-key", "MEDIA_VOTE_SEERR_KEY": "seerr-key"}
