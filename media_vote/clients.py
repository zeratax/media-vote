"""Thin API clients: Jellyfin, Radarr/Sonarr (API v3), Seerr (Jellyseerr/Overseerr API v1) and
qBittorrent (WebAPI v2). Only the calls media-vote needs; every one goes through `http.Http`.

Facts the code relies on (checked against Jellyfin 12.0, Radarr 7.0, Sonarr 5.0 (API v3),
Seerr 3.5, qBittorrent 5.3):

- Jellyfin accepts its token only in `Authorization: MediaBrowser …, Token="…"`, answers with a
  UTF-8 BOM, and `Filters=Dislikes` / `Filters=IsFavoriteOrLikes` are broken: UserData is always
  read and filtered here. A user token gets 403 for another user's userId. A box set's children
  (`ParentId=<box set>`) are listed only with a userId.
- Radarr `DELETE /api/v3/movie/{id}?deleteFiles=&addImportExclusion=`; Sonarr
  `DELETE /api/v3/series/{id}?deleteFiles=&addImportListExclusion=`. Both move the whole folder
  into the recycle bin (if one is configured; else they delete for good), asynchronously, and
  silently keep the files when the folder is the parent of / equal to another entity's folder.
- Seerr `DELETE /api/v1/media/{id}` removes Seerr's media row (and with it its requests); it does
  not touch Radarr/Sonarr (that would be `DELETE /api/v1/media/{id}/file`, never used here).
- qBittorrent `POST /api/v2/torrents/delete` with `hashes=a|b` and `deleteFiles=true`.
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Any, Iterable

from . import __version__
from .http import DataError, Http, HttpError

HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")
ITEM_ID = re.compile(r"^[0-9a-f]{32}$")


def mb_header(token: str | None, device_id: str, device: str = "media-vote") -> str:
    def q(s: str) -> str:
        return s.replace('"', "").replace(",", " ")

    parts = [
        'Client="media-vote"',
        f'Device="{q(device)}"',
        f'DeviceId="{q(device_id)}"',
        f'Version="{__version__}"',
    ]
    if token:
        parts.append(f'Token="{q(token)}"')
    return "MediaBrowser " + ", ".join(parts)


# Every write media-vote ever sends to Jellyfin. Anything else (DELETE /Items, library or user
# changes, ...) is refused by the client before it is sent, whatever key it holds.
_ID = r"[0-9a-f]{32}"
JELLYFIN_WRITES = [(m, re.compile(p)) for m, p in [
    ("POST", r"/Users/AuthenticateByName"),
    ("POST", r"/QuickConnect/Initiate"),
    ("POST", r"/Users/AuthenticateWithQuickConnect"),
    ("POST", r"/Sessions/Logout"),
    ("POST", rf"/UserItems/{_ID}/Rating"),
    ("DELETE", rf"/UserItems/{_ID}/Rating"),
    ("POST", r"/Collections"),
    ("POST", rf"/Collections/{_ID}/Items"),
    ("DELETE", rf"/Collections/{_ID}/Items"),
    ("DELETE", r"/Devices"),
    ("POST", r"/Sessions/[0-9A-Za-z-]+/Message"),
    ("POST", r"/System/Configuration/branding"),
]]


def _paged_total(page: dict, what: str) -> int:
    total = page.get("TotalRecordCount") if isinstance(page, dict) else None
    if not isinstance(total, int):
        raise DataError(f"{what}: no TotalRecordCount in the response; refusing to guess")
    return total


class Jellyfin:
    PAGE = 2000

    def __init__(self, base: str, token: str | None = None, device_id: str = "media-vote-jobs",
                 allow_write: bool = False, timeout: float = 120.0):
        self.base = base
        self.token = token
        self.device_id = device_id
        headers = {"Authorization": mb_header(token, device_id)} if token or device_id else {}
        self.http = Http(base, headers=headers, allow_write=allow_write, timeout=timeout, name="jellyfin",
                         write_allow=JELLYFIN_WRITES)

    # ── reads ────────────────────────────────────────────────────────────────────────────────
    def users(self) -> list[dict]:
        return self.http.get_json("/Users")

    def me(self) -> dict:
        return self.http.get_json("/Users/Me")

    def media_folders(self) -> list[dict]:
        return self.http.get_json("/Library/MediaFolders").get("Items", [])

    # Without this, a library query returns a box set INSTEAD of the movies in it whenever the
    # library groups movies into collections (IncludeItemTypes=Movie notwithstanding).
    NO_COLLAPSE = {"CollapseBoxSetItems": "false"}

    def items(self, params: dict[str, Any]) -> list[dict]:
        """All pages of /Items for these params."""
        out: list[dict] = []
        start = 0
        while True:
            page = self.http.get_json("/Items", {**self.NO_COLLAPSE, **params, "StartIndex": start, "Limit": self.PAGE})
            total = _paged_total(page, "jellyfin /Items")
            got = page.get("Items")
            if not isinstance(got, list):
                raise DataError("jellyfin /Items: no Items list")
            out.extend(got)
            start += len(got)
            if start >= total:
                return out
            if not got:
                raise DataError(f"jellyfin /Items: {start} of {total} items, then an empty page; refusing to guess")

    def items_by_ids(self, ids: Iterable[str], params: dict[str, Any]) -> list[dict]:
        ids = list(ids)
        out: list[dict] = []
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            page = self.http.get_json("/Items", {**self.NO_COLLAPSE, **params, "Ids": ",".join(chunk)})
            if not isinstance(page, dict) or not isinstance(page.get("Items"), list):
                raise DataError("jellyfin /Items?Ids=: no Items list")
            out.extend(page["Items"])
        return out

    def user_data(self, item_id: str, user_id: str | None = None) -> dict:
        return self.http.get_json(f"/UserItems/{item_id}/UserData", {"userId": user_id})

    def sessions(self, active_within: int = 300) -> list[dict]:
        return self.http.get_json("/Sessions", {"activeWithinSeconds": active_within})

    def image(self, item_id: str, height: int = 300) -> tuple[bytes, str]:
        if not ITEM_ID.match(item_id):
            raise ValueError("bad item id")
        r = self.http.request("GET", f"/Items/{item_id}/Images/Primary",
                              params={"fillHeight": height, "quality": 85},
                              headers={"Accept": "image/*"})
        return r.body, r.headers.get("content-type", "image/jpeg")

    def collections(self) -> list[dict]:
        return self.items({"Recursive": "true", "IncludeItemTypes": "BoxSet", "Fields": "Path"})

    def collection_items(self, collection_id: str) -> list[dict]:
        """The box set's members, as a user who sees every library: 12.0 lists a box set's children
        only for a user (without userId: none), and a narrower user would miss members."""
        def policy(u: dict) -> dict:
            return u.get("Policy") or {}
        viewers = [u for u in self.users() if policy(u).get("EnableAllFolders") and not policy(u).get("IsDisabled")]
        if not viewers:
            raise DataError("jellyfin: no enabled user sees every library, so the collection can't be listed")
        viewer = max(viewers, key=lambda u: bool(policy(u).get("IsAdministrator")))
        return self.items({"ParentId": collection_id, "userId": viewer["Id"], "Fields": "Path"})

    # ── sign-in (no token yet) ──────────────────────────────────────────────────────────────
    def authenticate_by_name(self, username: str, password: str) -> dict:
        return self.http.request("POST", "/Users/AuthenticateByName",
                                 json_body={"Username": username, "Pw": password}).json()

    def qc_initiate(self) -> dict:
        return self.http.request("POST", "/QuickConnect/Initiate").json()

    def qc_state(self, secret: str) -> dict:
        return self.http.get_json("/QuickConnect/Connect", {"secret": secret})

    def qc_authenticate(self, secret: str) -> dict:
        return self.http.request("POST", "/Users/AuthenticateWithQuickConnect",
                                 json_body={"Secret": secret}).json()

    # ── writes with the token this client holds ─────────────────────────────────────────────
    def logout(self) -> None:
        self.http.request("POST", "/Sessions/Logout")

    def set_rating(self, item_id: str, likes: bool, user_id: str | None = None) -> dict:
        """With a user token: that user's rating. With the admin key: pass `user_id`."""
        if not ITEM_ID.match(item_id):
            raise ValueError("bad item id")
        return self.http.request("POST", f"/UserItems/{item_id}/Rating",
                                 params={"likes": "true" if likes else "false", "userId": user_id}).json()

    def clear_rating(self, item_id: str, user_id: str | None = None) -> None:
        if not ITEM_ID.match(item_id):
            raise ValueError("bad item id")
        self.http.request("DELETE", f"/UserItems/{item_id}/Rating", params={"userId": user_id})

    def send_message(self, session_id: str, header: str, text: str, timeout_ms: int = 15000) -> None:
        self.http.request("POST", f"/Sessions/{session_id}/Message",
                          json_body={"Header": header, "Text": text, "TimeoutMs": timeout_ms})

    def create_collection(self, name: str, ids: list[str]) -> str:
        r = self.http.request("POST", "/Collections",
                              params={"name": name, "ids": ",".join(ids) or None, "isLocked": "true"}).json()
        return r["Id"]

    def add_to_collection(self, collection_id: str, ids: list[str]) -> None:
        if ids:
            self.http.request("POST", f"/Collections/{collection_id}/Items", params={"ids": ",".join(ids)})

    def remove_from_collection(self, collection_id: str, ids: list[str]) -> None:
        if ids:
            self.http.request("DELETE", f"/Collections/{collection_id}/Items", params={"ids": ",".join(ids)})

    def delete_device(self, device_id: str) -> None:
        self.http.request("DELETE", "/Devices", params={"id": device_id})

    # Branding (LoginDisclaimer, CustomCss, SplashscreenEnabled): the whole object is read and
    # written back, as jellyfin-web's dashboard does; only the caller decides what changes.
    def branding(self) -> dict:
        b = self.http.get_json("/System/Configuration/branding")
        if not isinstance(b, dict):
            raise DataError("jellyfin branding: not an object")
        return b

    def set_branding(self, options: dict) -> None:
        self.http.request("POST", "/System/Configuration/branding", json_body=options)


class Arr:
    """Radarr (kind='radarr') or Sonarr (kind='sonarr'), API v3."""

    def __init__(self, kind: str, base: str, key: str | None, allow_write: bool = False):
        assert kind in ("radarr", "sonarr")
        self.kind = kind
        self.http = Http(base, headers={"X-Api-Key": key or ""}, allow_write=allow_write,
                         timeout=120, name=kind)

    def system_status(self) -> dict:
        return self.http.get_json("/api/v3/system/status")

    def media_management(self) -> dict:
        return self.http.get_json("/api/v3/config/mediamanagement")

    def root_folders(self) -> list[dict]:
        return self.http.get_json("/api/v3/rootfolder")

    def entities(self) -> list[dict]:
        return self.http.get_json("/api/v3/movie" if self.kind == "radarr" else "/api/v3/series")

    def entity(self, arr_id: int) -> dict | None:
        path = f"/api/v3/movie/{int(arr_id)}" if self.kind == "radarr" else f"/api/v3/series/{int(arr_id)}"
        try:
            return self.http.get_json(path)
        except HttpError as e:
            if e.status == 404:
                return None
            raise

    def episode_files(self, series_id: int) -> list[dict]:
        assert self.kind == "sonarr"
        return self.http.get_json("/api/v3/episodefile", {"seriesId": int(series_id)})

    def history_hashes(self, arr_id: int) -> set[str]:
        """Torrent infohashes this entity was downloaded/imported from (downloadId values that are
        40 hex digits; usenet ids and others are ignored), lower-cased."""
        if self.kind == "radarr":
            rows = self.http.get_json("/api/v3/history/movie", {"movieId": int(arr_id)})
        else:
            rows = self.http.get_json("/api/v3/history/series", {"seriesId": int(arr_id)})
        out = set()
        for r in rows or []:
            for v in (r.get("downloadId"), (r.get("data") or {}).get("torrentInfoHash")):
                if isinstance(v, str) and HEX40.match(v):
                    out.add(v.lower())
        return out

    def delete_url(self, arr_id: int, import_exclusion: bool) -> tuple[str, dict[str, str]]:
        if self.kind == "radarr":
            return f"/api/v3/movie/{int(arr_id)}", {
                "deleteFiles": "true", "addImportExclusion": "true" if import_exclusion else "false"}
        return f"/api/v3/series/{int(arr_id)}", {
            "deleteFiles": "true", "addImportListExclusion": "true" if import_exclusion else "false"}

    def delete(self, arr_id: int, import_exclusion: bool) -> int:
        path, params = self.delete_url(arr_id, import_exclusion)
        return self.http.request("DELETE", path, params=params).status


class Seerr:
    def __init__(self, base: str, key: str | None, allow_write: bool = False):
        self.http = Http(base, headers={"X-Api-Key": key or ""}, allow_write=allow_write,
                         timeout=60, name="seerr")

    def requests(self) -> list[dict]:
        out: list[dict] = []
        skip = 0
        while True:
            page = self.http.get_json("/api/v1/request", {"take": 100, "skip": skip, "filter": "all"})
            info = page.get("pageInfo") if isinstance(page, dict) else None
            got = page.get("results") if isinstance(page, dict) else None
            if not isinstance(info, dict) or not isinstance(info.get("results"), int) or not isinstance(got, list):
                raise DataError("seerr /api/v1/request: no pageInfo/results; refusing to guess")
            total = info["results"]
            out.extend(got)
            skip += len(got)
            if skip >= total:
                return out
            if not got:
                raise DataError(f"seerr /api/v1/request: {skip} of {total} requests, then an empty page")

    def servers(self, service: str) -> list[dict]:
        """Seerr's Radarr or Sonarr servers (GET /api/v1/settings/radarr|sonarr, admin key)."""
        if service not in ("radarr", "sonarr"):
            raise ValueError(service)
        out = self.http.get_json(f"/api/v1/settings/{service}")
        if not isinstance(out, list):
            raise DataError(f"seerr /api/v1/settings/{service}: not a list")
        return out

    def delete_media(self, media_id: int) -> int:
        return self.http.request("DELETE", f"/api/v1/media/{int(media_id)}").status


class QBittorrent:
    def __init__(self, base: str, user: str | None = None, password: str | None = None,
                 allow_write: bool = False):
        self.http = Http(base, allow_write=allow_write, timeout=60, name="qbittorrent")
        self.user = user
        self.password = password
        self._logged_in = False

    def _login(self) -> None:
        if self._logged_in or not self.user:
            return
        # Login is a POST but not a write; it goes around the read-only guard on purpose.
        h = Http(self.http.base, allow_write=True, timeout=30, name="qbittorrent-login")
        r = h.request("POST", "/api/v2/auth/login", form={"username": self.user, "password": self.password or ""})
        cookie = r.headers.get("set-cookie", "")
        m = re.search(r"(SID|QBT_SID_\d+)=([^;]+)", cookie)
        # qBittorrent 5 answers a good login with 204 and no body, 4.x with 200 "Ok."; a refused
        # one is 200 "Fails." (4.x) or 401 (5, raised by Http). Either way it needs the cookie.
        ok = r.status == 204 or (r.status == 200 and r.body.strip() == b"Ok.")
        if not m or not ok:
            raise HttpError("POST", h.url("/api/v2/auth/login"), r.status, "login refused")
        self.http.headers["Cookie"] = f"{m.group(1)}={m.group(2)}"
        self._logged_in = True

    def version(self) -> str:
        self._login()
        return self.http.request("GET", "/api/v2/app/version").body.decode().strip()

    def torrents(self) -> list[dict]:
        self._login()
        return self.http.get_json("/api/v2/torrents/info")

    def files(self, torrent_hash: str) -> list[dict]:
        self._login()
        return self.http.get_json("/api/v2/torrents/files", {"hash": torrent_hash})

    def delete_form(self, hashes: list[str]) -> dict[str, str]:
        return {"hashes": "|".join(hashes), "deleteFiles": "true"}

    def delete(self, hashes: list[str]) -> int:
        self._login()
        return self.http.request("POST", "/api/v2/torrents/delete", form=self.delete_form(hashes)).status


def quote_path(p: str) -> str:
    return urllib.parse.quote(p)
