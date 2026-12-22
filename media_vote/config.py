"""Configuration: a JSON file (MEDIA_VOTE_CONFIG, written by the NixOS module) plus secrets from
the environment. The web unit gets MEDIA_VOTE_SECRET only; the jobs get the API keys only."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

SERVICES = ("jellyfin", "radarr", "sonarr", "seerr", "qbittorrent")


@dataclass
class Config:
    state_dir: Path = Path("/var/lib/media-vote")
    public_url: str = "https://localhost"
    listen: str = "127.0.0.1"
    port: int = 8240
    dry_run: bool = True
    publish_collection: bool = False
    collection_name: str = "Leaving soon"
    # Labels on the posters of Leaving-soon titles in jellyfin-web (badges.py); placeholders
    # {date} (badge_date_format) and {site}.
    publish_badges: bool = False
    badge_label: str = "Leaving {date}"
    badge_label_undated: str = "Leaving soon"
    badge_detail: str = "Leaving on {date}. Play it or mark it as a favourite to keep it, or vote on {site}."
    badge_detail_undated: str = "Leaving soon. Play it or mark it as a favourite to keep it, or vote on {site}."
    badge_date_format: str = "%b %d"
    months: int = 6
    grace_days: int = 14
    held_cancel_days: int = 14
    min_seed_days: float = 14
    min_ratio: float = 1.0
    queue_alert_days: int = 30
    import_exclusion: bool = True
    admin_users: list[str] = field(default_factory=list)
    ignored_users: list[str] = field(default_factory=list)
    nudge_enable: bool = False
    nudge_text: str = (
        "{pending} title(s) on {site} are waiting for your vote. Thanks for helping keep the server tidy!"
    )
    nudge_min_unrated: int = 5
    nudge_hours: tuple[int, int] = (8, 23)
    urls: dict[str, str] = field(
        default_factory=lambda: {
            "jellyfin": "http://127.0.0.1:8096",
            "radarr": "http://127.0.0.1:7878",
            "sonarr": "http://127.0.0.1:8989",
            "seerr": "http://127.0.0.1:5055",
            "qbittorrent": "http://127.0.0.1:8080",
        }
    )
    # Service path prefix -> host path prefix. `default` applies to every service without its own.
    path_maps: dict[str, dict[str, str]] = field(default_factory=lambda: {"default": {}})
    library_root: str = "/"
    # Relative to library_root: never touched, never counted as library (torrent client, usenet,
    # recycle bin). The arr recycle bins and qBittorrent's save paths are added at runtime.
    forbidden_subdirs: list[str] = field(default_factory=lambda: [".recycle", "torrents", "usenet"])
    seerr_radarr_service_id: int = 0
    seerr_sonarr_service_id: int = 0
    notify_outbox: bool = False
    session_days: int = 30
    admin_idle_hours: int = 24
    video_extensions: list[str] = field(
        default_factory=lambda: [
            ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".mpg", ".mpeg",
            ".webm", ".flv", ".iso", ".vob", ".divx", ".ogm", ".rmvb",
        ]
    )
    secret: str | None = None
    keys: dict[str, str | None] = field(default_factory=dict)
    qbit_user: str | None = None
    qbit_password: str | None = None

    # State layout (the NixOS module creates the directories):
    #   <state>/db/       shared by web and jobs (group-writable, sticky): the SQLite files only
    #   <state>/jobs/     jobs only: manifest, lock, outbox staging
    #   <state>/backup/   jobs only
    #   <state>/outbox/, <state>/outbox-failed/  jobs + the notify unit
    @property
    def db_path(self) -> Path:
        return self.state_dir / "db" / "media-vote.db"

    @property
    def jobs_dir(self) -> Path:
        return self.state_dir / "jobs"

    @property
    def outbox(self) -> Path:
        return self.state_dir / "outbox"

    @property
    def manifest_path(self) -> Path:
        return self.jobs_dir / "manifest.jsonl"

    @property
    def lock_path(self) -> Path:
        return self.jobs_dir / "lock"

    def path_map(self, service: str) -> dict[str, str]:
        return self.path_maps.get(service) or self.path_maps.get("default") or {}

    def to_host(self, service: str, path: str | None) -> str | None:
        return map_path(self.path_map(service), path)

    def to_service(self, service: str, host_path: str) -> str | None:
        inverse = {v: k for k, v in self.path_map(service).items()}
        return map_path(inverse, host_path)

    def forbidden_roots(self) -> list[str]:
        root = PurePosixPath(self.library_root)
        return [str(root / d) for d in self.forbidden_subdirs]


def normalize(path: str) -> str:
    """Absolute POSIX path without trailing slash, `.` or duplicate slashes (Sonarr reports
    series paths with a trailing slash). `..` is kept, and refused later by `under()`."""
    p = str(PurePosixPath(path))
    return p


def map_path(mapping: dict[str, str], path: str | None) -> str | None:
    """Longest-prefix mapping on whole path components. An empty mapping is the identity. A path
    that no prefix covers is returned unchanged only for the identity map, else None (unknown)."""
    if path is None or not path.startswith("/"):
        return None
    p = normalize(path)
    if not mapping:
        return p
    norm = {normalize(k): normalize(v) for k, v in mapping.items()}
    best = None
    for s in norm:
        if p == s or s == "/" or p.startswith(s + "/"):
            if best is None or len(s) > len(best):
                best = s
    if best is None:
        return None
    dst = norm[best]
    rest = p[len(best):].lstrip("/") if best != "/" else p.lstrip("/")
    return normalize(dst + "/" + rest) if rest else dst


def under(path: str, root: str) -> bool:
    """True iff `path` is `root` or below it, compared by components; `..` anywhere is refused."""
    if ".." in PurePosixPath(path).parts:
        return False
    p, r = normalize(path), normalize(root)
    return p == r or p.startswith(r.rstrip("/") + "/")


def load(path: str | os.PathLike | None = None, env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    path = path or env.get("MEDIA_VOTE_CONFIG")
    data: dict[str, Any] = {}
    if path:
        data = json.loads(Path(path).read_text())
    cfg = Config()
    for k, v in data.items():
        if k == "state_dir":
            cfg.state_dir = Path(v)
        elif k == "urls":
            cfg.urls = {**cfg.urls, **{s: u for s, u in v.items() if u}}
        elif k == "path_maps":
            cfg.path_maps = {s: dict(m) for s, m in v.items() if m is not None}
        elif k == "nudge_hours":
            cfg.nudge_hours = (int(v[0]), int(v[1]))
        elif hasattr(cfg, k) and k not in ("secret", "keys"):
            setattr(cfg, k, v)
        else:
            raise ValueError(f"unknown config key {k!r}")
    if "MEDIA_VOTE_STATE_DIR" in env:
        cfg.state_dir = Path(env["MEDIA_VOTE_STATE_DIR"])
    cfg.secret = env.get("MEDIA_VOTE_SECRET") or None
    cfg.keys = {s: env.get(f"MEDIA_VOTE_{s.upper()}_KEY") or None for s in SERVICES}
    cfg.qbit_user = env.get("MEDIA_VOTE_QBITTORRENT_USER") or None
    cfg.qbit_password = env.get("MEDIA_VOTE_QBITTORRENT_PASSWORD") or None
    if not cfg.library_root.startswith("/"):
        raise ValueError("library_root must be absolute")
    return cfg
