"""Plain data: what the snapshot reads from the services, in the shape the pure rules work on.
No I/O in here."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


def parse_time(s: str | None) -> datetime | None:
    """ISO 8601 from any of the services (Jellyfin has 7 fractional digits, arr a bare Z)."""
    if not s or not isinstance(s, str):
        return None
    t = s.strip().replace("Z", "+00:00")
    if "." in t:
        head, _, rest = t.partition(".")
        frac = ""
        i = 0
        while i < len(rest) and rest[i].isdigit():
            frac += rest[i]
            i += 1
        t = head + "." + (frac[:6] or "0") + rest[i:]
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    if d.year < 1971:  # Jellyfin's 0001-01-01 "never"
        return None
    return d.astimezone(timezone.utc)


def iso(d: datetime | None) -> str | None:
    return d.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if d else None


@dataclass
class ArrFile:
    id: int
    raw_path: str
    path: str | None  # host path (None: the path map does not cover it)
    size: int
    date_added: datetime | None
    season: int | None = None  # Sonarr's season number (never Jellyfin's ParentIndexNumber)


@dataclass
class Entity:
    """One Radarr movie or Sonarr series: the unit of decision and deletion."""

    key: str  # movie:radarr:<id> | series:sonarr:<id>
    kind: str  # movie | series
    service: str  # radarr | sonarr
    arr_id: int
    title: str
    year: int | None
    tmdb: int | None
    tvdb: int | None
    imdb: str | None
    raw_path: str
    path: str | None
    files: list[ArrFile] = field(default_factory=list)
    size_on_disk: int = 0

    @property
    def seasons_with_files(self) -> set[int]:
        return {f.season for f in self.files if f.season is not None}

    def newest_file(self) -> datetime | None:
        dates = [f.date_added for f in self.files if f.date_added]
        return max(dates) if dates else None


def entity_key(service: str, arr_id: int) -> str:
    return f"{'movie' if service == 'radarr' else 'series'}:{service}:{int(arr_id)}"


@dataclass
class JfItem:
    id: str
    type: str  # Movie | Series | Season | Episode
    name: str
    year: int | None = None
    library: str | None = None
    paths: list[str] = field(default_factory=list)  # host paths of all media sources
    unmapped: int = 0  # media source paths the path map does not cover
    series_id: str | None = None
    season_id: str | None = None
    date_created: datetime | None = None


@dataclass
class UserData:
    played: bool = False
    play_count: int = 0
    favorite: bool = False
    likes: bool | None = None
    last_played: datetime | None = None
    position: int = 0

    @classmethod
    def from_json(cls, d: dict | None) -> "UserData":
        d = d or {}
        likes = d.get("Likes")
        return cls(
            played=bool(d.get("Played")),
            play_count=int(d.get("PlayCount") or 0),
            favorite=bool(d.get("IsFavorite")),
            likes=likes if isinstance(likes, bool) else None,
            last_played=parse_time(d.get("LastPlayedDate")),
            position=int(d.get("PlaybackPositionTicks") or 0),
        )


def norm_id(s: str | None) -> str | None:
    """Jellyfin user ids are GUIDs; Jellyfin itself prints them as 32 lowercase hex digits, others
    (Seerr, older clients) may use dashes or capitals. Every comparison uses this form."""
    if not s:
        return None
    return str(s).replace("-", "").strip().lower() or None


@dataclass
class User:
    id: str
    name: str
    is_admin: bool = False
    disabled: bool = False
    # Jellyfin admin, or allowed to delete content: the web keeps no token for such a user.
    privileged: bool = False


@dataclass
class Request:
    id: int
    status: int  # 1 pending, 2 approved, 3 declined, 4 failed, 5 completed
    type: str  # movie | tv
    is4k: bool
    created_at: datetime | None
    requester_id: str | None  # Jellyfin user id
    requester_name: str | None
    media_id: int | None
    tmdb: int | None
    tvdb: int | None
    service_id: int | None
    external_id: int | None
    media_added_at: datetime | None
    seasons: list[int] = field(default_factory=list)
    requester_jf_name: str | None = None  # Seerr's jellyfinUsername (the only name used to match)

    @classmethod
    def from_json(cls, r: dict) -> "Request":
        media = r.get("media") or {}
        by = r.get("requestedBy") or {}
        is4k = bool(r.get("is4k"))
        return cls(
            id=int(r["id"]),
            status=int(r.get("status") or 0),
            type=str(r.get("type") or media.get("mediaType") or ""),
            is4k=is4k,
            created_at=parse_time(r.get("createdAt")),
            requester_id=norm_id(by.get("jellyfinUserId")),
            requester_name=by.get("jellyfinUsername") or by.get("displayName") or by.get("username"),
            requester_jf_name=by.get("jellyfinUsername") or None,
            media_id=media.get("id"),
            tmdb=media.get("tmdbId"),
            tvdb=media.get("tvdbId"),
            service_id=media.get("serviceId4k" if is4k else "serviceId"),
            external_id=media.get("externalServiceId4k" if is4k else "externalServiceId"),
            media_added_at=parse_time(media.get("mediaAddedAt")),
            seasons=sorted({int(s["seasonNumber"]) for s in (r.get("seasons") or []) if s.get("seasonNumber") is not None}),
        )

    # Set by the snapshot: the request could mean more than one title (or its link is in doubt),
    # so it protects every title it could mean until the owner releases it.
    ambiguous: bool = False

    @property
    def active(self) -> bool:
        """Approved or completed: the requester rule applies."""
        return self.status in (2, 5)

    @property
    def ident(self) -> str:
        """Seerr reuses ids after a database reset: answers and releases are keyed by id, creation
        time and media ids together, so a new request never inherits an old answer."""
        return f"{self.id}|{iso(self.created_at)}|{self.type}:{self.tmdb}:{self.tvdb}"


@dataclass
class Claim:
    id: int
    key: str
    user_id: str
    user_name: str
    created_at: datetime
    # Likes per title item when the claim was made (filled by the jobs; None = not known yet, so
    # no rating can release the claim), and when the claimant rated the title on the site.
    likes_before: dict[str, bool | None] | None = None
    rated_at: datetime | None = None


@dataclass
class Stat:
    dev: int
    ino: int
    nlink: int
    size: int

    @property
    def inode(self) -> tuple[int, int]:
        return (self.dev, self.ino)


@dataclass
class TorrentFile:
    path: str | None  # host path
    size: int
    stat: Stat | None  # of the file, or of the symlink's target
    symlink: bool = False


@dataclass
class Torrent:
    hash: str  # qBittorrent's id (for hybrid torrents the truncated v2 hash)
    ids: set[str]  # every 40-hex id it can be known by (hash, infohash_v1, infohash_v2[:40])
    name: str
    category: str
    state: str
    progress: float
    ratio: float
    seeding_time: int  # seconds
    files: list[TorrentFile] = field(default_factory=list)

    @classmethod
    def from_json(cls, t: dict, files: list[TorrentFile]) -> "Torrent":
        ids = set()
        for k in ("hash", "infohash_v1"):
            v = t.get(k)
            if isinstance(v, str) and len(v) == 40:
                ids.add(v.lower())
        v2 = t.get("infohash_v2")
        if isinstance(v2, str) and len(v2) == 64:
            ids.add(v2[:40].lower())
        return cls(
            hash=str(t["hash"]).lower(),
            ids=ids,
            name=str(t.get("name") or ""),
            category=str(t.get("category") or ""),
            state=str(t.get("state") or ""),
            progress=float(t.get("progress") or 0),
            ratio=float(t.get("ratio") or 0),
            seeding_time=int(t.get("seeding_time") or 0),
            files=files,
        )
