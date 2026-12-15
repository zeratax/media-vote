"""The deletion engine: what would happen to one approved title (`build_plan`, also shown on the
review page), and doing it (`execute`, only from the daily job, only past the grace period).

Order, and why:
 1. fresh snapshot; re-check rules 2+3 and R6 (fingerprint, plays since approval, age) -> cancel
 2. resolve the arr entity, its files, folder, recycle bin, torrents; any doubt -> hold
 3. state `deleting` is recorded BEFORE the final re-read of Jellyfin user data and the DB's
    claims (likes go straight to Jellyfin, so the web cannot block them); protected -> cancel
 4. torrent accounting is done before the arr delete (afterwards the files sit in the recycle bin)
 5. Radarr/Sonarr DELETE (deleteFiles, import exclusion as configured): the only call that removes
    library files, and they go to the arr recycle bin, never deleted from disk by this program
 6. qBittorrent delete for groups that are safe right now, queue the others
 7. Seerr media cleanup, only after the arr delete succeeded
 8. manifest line (append-only, fsync) + DB row + push to the owner
Each step is written to the deletions row before the next one starts. In dry-run mode the
destructive clients are read-only (http.WriteBlocked) and the engine only records what it would
call.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any

from . import db, rules, torrents
from .config import Config, under
from .http import HttpError, WriteBlocked
from .link import link_request, request_targets
from .model import Request, Stat, iso, norm_id
from .notify import Notifier
from .snapshot import (Snapshot, Sources, check_requesters, forbidden_roots, jellyfin_userdata, library_roots,
                       stat_path)


@dataclass
class Plan:
    key: str
    title: str = ""
    year: int | None = None
    kind: str = ""
    library: list[str] = field(default_factory=list)
    ids: dict[str, Any] = field(default_factory=dict)
    folder: str | None = None
    service_folder: str | None = None
    files: list[dict] = field(default_factory=list)
    torrents: dict = field(default_factory=dict)
    seerr_media: list[int] = field(default_factory=list)
    bytes_total: int = 0
    freed_now: int = 0
    freed_eventually: int = 0
    holds: list[str] = field(default_factory=list)
    cancels: list[str] = field(default_factory=list)
    actions: list[dict] = field(default_factory=list)
    restore: str = ""
    fingerprint: dict = field(default_factory=dict)
    votes: dict = field(default_factory=dict)
    requests: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _video(cfg: Config, name: str) -> bool:
    return PurePosixPath(name).suffix.lower() in {e.lower() for e in cfg.video_extensions}


def folder_check(cfg: Config, snap: Snapshot, key: str) -> list[str]:
    """R5: the folder must be a real subfolder of a library root, outside the forbidden dirs,
    unique among arr entities (not equal to, above or below another one), and hold no video file
    the entity does not know."""
    e = snap.entities[key]
    out = []
    if not e.path:
        return [f"folder {e.raw_path!r} is outside the path map"]
    roots = library_roots(cfg, snap)
    if not any(under(e.path, r) and e.path.rstrip("/") != r.rstrip("/") for r in roots):
        out.append(f"folder {e.path} is not inside a library root ({', '.join(roots) or 'none'})")
    for fr in forbidden_roots(cfg, snap):
        if under(e.path, fr) or under(fr, e.path):
            out.append(f"folder {e.path} overlaps the forbidden {fr}")
    for other in snap.entities.values():
        if other.key == key or not other.path:
            continue
        if under(other.path, e.path) or under(e.path, other.path):
            out.append(f"folder {e.path} overlaps {other.key} ({other.path})")
    if not os.path.isdir(e.path) or os.path.islink(e.path):
        out.append(f"folder {e.path} is missing or a symlink")
        return out
    known = {f.path for f in e.files}
    unknown = []

    def walk_error(err: OSError) -> None:
        raise err

    try:
        for dirpath, _dirs, filenames in os.walk(e.path, followlinks=False, onerror=walk_error):
            for n in filenames:
                p = os.path.join(dirpath, n)
                if _video(cfg, n) and p not in known:
                    unknown.append(p)
    except OSError as err:
        # A directory that cannot be read might hide anything: hold.
        out.append(f"cannot read all of {e.path}: {err}")
    if unknown:
        out.append("video files the arr does not know: " + "; ".join(sorted(unknown)[:20]))
    return out


def file_checks(cfg: Config, snap: Snapshot, key: str) -> tuple[list[dict], list[str]]:
    e = snap.entities[key]
    roots = library_roots(cfg, snap)
    forb = forbidden_roots(cfg, snap)
    files, problems = [], []
    if not e.files:
        problems.append("the arr entity has no files")
    for f in e.files:
        if not f.path:
            problems.append(f"{f.raw_path}: outside the path map")
            continue
        st = snap.stats.get(f.path) or stat_path(f.path)
        if os.path.islink(f.path):
            problems.append(f"{f.path}: is a symlink")
        if not any(under(f.path, r) for r in roots):
            problems.append(f"{f.path}: not under a library root")
        if any(under(f.path, x) for x in forb):
            problems.append(f"{f.path}: inside a forbidden directory")
        if e.path and not under(f.path, e.path):
            problems.append(f"{f.path}: outside the title's folder {e.path}")
        if st is None:
            problems.append(f"{f.path}: missing on disk")
            continue
        files.append({"path": f.path, "arr_file_id": f.id, "size": st.size, "dev": st.dev, "ino": st.ino,
                      "nlink": st.nlink, "season": f.season, "date_added": iso(f.date_added)})
    return files, problems


def approver_problems(cfg: Config, snap: Snapshot, approval) -> list[str]:
    """Rule 1, checked again at execution: the approval carries the Jellyfin user id of someone
    who is, right now, a Jellyfin administrator (not disabled) listed in adminUsers by that name."""
    admins = {a.lower() for a in cfg.admin_users}
    u = snap.known_users.get(norm_id(approval["approved_by_id"]) or "")
    if u is None:
        return [f"approved by {approval['approved_by']}, who is no longer a Jellyfin user"]
    if u.name.lower() != (approval["approved_by"] or "").lower() or u.name.lower() not in admins:
        return [f"approved by {approval['approved_by']}, who is not in adminUsers"]
    if not u.is_admin or u.disabled:
        return [f"approved by {u.name}, who is no longer a Jellyfin administrator"]
    return []


def recycle_check(snap: Snapshot) -> list[str]:
    """R9: no recycle bin (or no cleanup days) in Radarr or Sonarr = hold every deletion: their
    delete would then be permanent."""
    out = []
    for svc in ("radarr", "sonarr"):
        rb = snap.recycle.get(svc) or {}
        if not rb.get("bin"):
            out.append(f"{svc} has no recycle bin configured: its delete would be permanent")
        elif rb.get("days", 0) <= 0:
            out.append(f"{svc}'s recycle bin is never emptied (cleanup days 0): nothing would be freed")
    return out


def evaluate_title(cfg: Config, snap: Snapshot, con, key: str):
    """Aggregate + protections for one entity from the snapshot and the DB."""
    e = snap.entities[key]
    el = snap.linkage.by_entity[key]
    agg = rules.aggregate(e, el, snap.users, snap.userdata, snap.date_created())
    answered_no, released = answers_and_releases(con)
    claims = [
        rules_claim(r) for r in con.execute("SELECT * FROM claims WHERE key=? AND released_at IS NULL", (key,))
    ]
    prots = rules.protections(e, agg, snap.requests_by_key.get(key, []), claims, snap.known_users, answered_no, released)
    return e, el, agg, prots


def answers_and_releases(con) -> tuple[set[tuple[str, str]], set[str]]:
    """("no" answers as (request ident, user id), owner releases as request idents)."""
    answered_no = {(r["req_ident"], r["user_id"]) for r in con.execute(
        "SELECT req_ident, user_id FROM answers WHERE answer='no' AND req_ident IS NOT NULL")}
    released = {r["req_ident"] for r in con.execute("SELECT req_ident FROM releases")}
    return answered_no, released


def rules_claim(r) -> Any:
    from .model import Claim

    return Claim(r["id"], r["key"], r["user_id"], r["user_name"], db.from_ts(r["created_at"]),
                 likes_before=json.loads(r["likes_before"]) if r["likes_before"] else None,
                 rated_at=db.from_ts(r["rated_at"]))


def build_plan(cfg: Config, snap: Snapshot, src: Sources, con, key: str, approval=None, dry_run: bool = True) -> Plan:
    p = Plan(key=key)
    e = snap.entities.get(key)
    if e is None:
        p.holds.append("not found in Radarr/Sonarr (deleted or re-added under another id)")
        return p
    p.title, p.year, p.kind = e.title, e.year, e.kind
    p.ids = {"arr": e.arr_id, "service": e.service, "tmdb": e.tmdb, "tvdb": e.tvdb, "imdb": e.imdb}
    p.folder, p.service_folder = e.path, e.raw_path
    if key in snap.linkage.ambiguous:
        p.holds.append("ambiguous link: " + snap.linkage.ambiguous[key])
        return p
    el = snap.linkage.by_entity.get(key)
    if el is None:
        p.holds.append("no Jellyfin item is linked to it any more (unmanaged)")
        return p
    p.library = sorted(el.libraries)
    p.ids["jellyfin"] = sorted(el.title_items)
    e, el, agg, prots = evaluate_title(cfg, snap, con, key)
    p.votes = {snap.known_users[u].name if u in snap.known_users else u: ua.vote for u, ua in agg.users.items() if ua.vote}
    p.requests = [{"id": r.id, "status": r.status, "by": r.requester_name, "created": iso(r.created_at)}
                  for r in snap.requests_by_key.get(key, [])]
    p.fingerprint = rules.fingerprint(e, snap.stats, agg)
    if approval is not None:
        p.cancels += approver_problems(cfg, snap, approval)
        playing = []
        for item in el.all_items:
            playing += snap.playing.get(item, [])
        rc = rules.recheck(e, agg, prots, snap.requests_by_key.get(key, []), db.from_ts(approval["approved_at"]),
                           json.loads(approval["fingerprint"]), p.fingerprint, playing, snap.now, cfg.months)
        p.cancels += rc.cancel
        p.holds += rc.hold
    else:
        p.cancels += [f"protected: {x.kind} {x.user_name or ''}".strip() for x in prots]

    p.files, problems = file_checks(cfg, snap, key)
    p.holds += problems
    p.holds += folder_check(cfg, snap, key)
    p.holds += recycle_check(snap)
    p.bytes_total = sum(f["size"] for f in p.files)

    if snap.torrents is None:
        p.holds.append("no torrent data in this run")
    else:
        hist = (src.radarr if e.service == "radarr" else src.sonarr).history_hashes(e.arr_id)
        title_files = [(f["path"], Stat(f["dev"], f["ino"], f["nlink"], f["size"])) for f in p.files]
        tp = torrents.plan(title_files, snap.torrents, hist, cfg.min_seed_days, cfg.min_ratio)
        p.torrents = tp.as_dict()
        p.freed_now, p.freed_eventually = tp.freed_now, tp.freed_eventually

    media = set()
    for r in snap.requests:
        # Only media whose requests resolve to exactly this title (an ambiguous one protected it).
        if r.media_id is not None and link_request(r, snap.entities, cfg.seerr_radarr_service_id,
                                                    cfg.seerr_sonarr_service_id) == key:
            media.add(int(r.media_id))
    p.seerr_media = sorted(media)

    arr = src.radarr if e.service == "radarr" else src.sonarr
    path, params = arr.delete_url(e.arr_id, cfg.import_exclusion)
    if cfg.publish_collection:
        p.actions.append({"method": "DELETE", "url": "jellyfin /Collections/<Leaving soon>/Items", "ids": p.ids["jellyfin"]})
    p.actions.append({"method": "DELETE", "url": arr.http.url(path, params)})
    for g in p.torrents.get("groups", []):
        if g["action"] == "remove":
            p.actions.append({"method": "POST", "url": src.qbit.http.url("/api/v2/torrents/delete"),
                              "form": src.qbit.delete_form(g["hashes"])})
    for m in p.seerr_media:
        p.actions.append({"method": "DELETE", "url": src.seerr.http.url(f"/api/v1/media/{m}")})
    rb = snap.recycle.get(e.service) or {}
    dest = (rb.get("host_bin") or "<recycle bin>").rstrip("/") + "/" + PurePosixPath(e.path or e.raw_path).name
    p.restore = (
        f"{e.service.capitalize()} moves the folder to {dest} (kept {rb.get('days', '?')} days, then purged). "
        f"To restore: move it back to {e.path}, then add the title again in {e.service.capitalize()} "
        f"(Add New, same root folder: it picks up the existing files) or use Manual Import. "
        f"The import-list exclusion does not block a manual or Seerr add. Torrents removed from the "
        f"client are gone; the copy in the recycle bin is the only one."
    )
    return p


class Execution:
    """One run of the engine for one title, recording every step in the deletions row."""

    def __init__(self, con, key: str, approval_id: int | None, dry_run: bool, now: datetime):
        self.con, self.key, self.dry_run, self.now = con, key, dry_run, now
        self.steps: list[dict] = []
        with db.tx(con):
            self.id = int(con.execute(
                "INSERT INTO deletions(key, approval_id, started_at, dry_run) VALUES (?,?,?,?)",
                (key, approval_id, db.ts(now), 1 if dry_run else 0)).lastrowid)

    def step(self, name: str, **data: Any) -> None:
        self.steps.append({"step": name, "at": db.ts(), **data})
        self.con.execute("UPDATE deletions SET steps=? WHERE id=?", (json.dumps(self.steps, default=str), self.id))

    def finish(self, outcome: str, manifest: dict | None) -> None:
        self.con.execute("UPDATE deletions SET finished_at=?, outcome=?, manifest=? WHERE id=?",
                         (db.ts(), outcome, json.dumps(manifest, default=str) if manifest else None, self.id))


def write_manifest(cfg: Config, entry: dict) -> None:
    cfg.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(cfg.manifest_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(entry, default=str, sort_keys=True) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def hold(con, key: str, reason: str, now: datetime, notifier: Notifier, approval, always: bool = False,
         needs_release: bool = False) -> None:
    """Hold: push the owner (once, or `always`), retry daily, cancel after heldCancelDays. With
    `needs_release` the daily run does not retry until the owner releases it on the review page."""
    with db.tx(con):
        db.transition(con, key, "held", "engine", reason, now)
        if approval is not None and not approval["held_since"]:
            con.execute("UPDATE approvals SET held_since=? WHERE id=?", (db.ts(now), approval["id"]))
        if approval is not None and needs_release:
            con.execute("UPDATE approvals SET needs_release=1 WHERE id=?", (approval["id"],))
        first = always or approval is None or not approval["held_notified"]
        if approval is not None:
            con.execute("UPDATE approvals SET held_notified=1 WHERE id=?", (approval["id"],))
    if first:
        t = db.title(con, key)
        then = "Waits for your resume on the review page" if needs_release else "Retried daily"
        notifier.send("Deletion held", f"{t['title']}: {reason}. {then}; cancelled if still held after a while.")


def execute(cfg: Config, con, snap: Snapshot, src: Sources, key: str, notifier: Notifier, now: datetime,
            collection_remove=None) -> str:
    """Run the deletion of one approved title past its grace period. Returns the outcome:
    deleted | dry-run | held | cancelled."""
    approval = db.open_approval(con, key)
    if approval is None:
        return "no approval"
    # Live only if dry run is off now AND was off when the owner approved this title.
    dry = cfg.dry_run or bool(approval["dry_run"])
    mark = time.time()
    ex = Execution(con, key, approval["id"], dry, now)
    plan = build_plan(cfg, snap, src, con, key, approval, dry_run=True)
    ex.step("plan", plan=plan.as_dict())
    if plan.cancels:
        reason = "; ".join(plan.cancels)
        with db.tx(con):
            db.cancel(con, key, "engine", reason, now)
        ex.finish("cancelled", None)
        return "cancelled"
    if plan.holds:
        reason = "; ".join(plan.holds)
        hold(con, key, reason, now, notifier, approval)
        ex.finish("held", None)
        return "held"

    with db.tx(con):
        db.transition(con, key, "deleting", "engine", "grace period over", now)
    ex.step("deleting")
    # Final re-read AFTER `deleting` is recorded: likes/favorites/plays in Jellyfin, requests in
    # Seerr, claims in the DB.
    el = snap.linkage.by_entity[key]
    try:
        fresh = jellyfin_userdata(src.jellyfin, snap.users, el.all_items)
        fresh_requests = [Request.from_json(r) for r in src.seerr.requests()]
        check_requesters(fresh_requests, snap.known_users)
    except Exception as exc:  # noqa: BLE001 - any doubt holds
        hold(con, key, f"final re-read failed: {exc}", now, notifier, approval)
        ex.finish("held", None)
        return "held"
    snap.userdata.update(fresh)
    mine = []
    for r in fresh_requests:
        if r.status in (1, 2, 5):
            keys, r.ambiguous = request_targets(r, snap.entities, cfg.seerr_radarr_service_id,
                                                cfg.seerr_sonarr_service_id)
            if key in keys:
                mine.append(r)
    snap.requests_by_key[key] = mine
    _, _, agg, prots = evaluate_title(cfg, snap, con, key)
    approved_at = db.from_ts(approval["approved_at"])
    late = [r for r in snap.requests_by_key[key] if r.created_at and r.created_at > approved_at]
    played = rules.fingerprint_changes(json.loads(approval["fingerprint"]),
                                       rules.fingerprint(snap.entities[key], snap.stats, agg))
    if prots or late or played:
        reason = "; ".join([f"{p.kind} {p.user_name or ''}".strip() for p in prots]
                           + [f"new request #{r.id}" for r in late] + played)
        with db.tx(con):
            db.cancel(con, key, "engine", "protected at the last moment: " + reason, now, allow_deleting=True)
        ex.finish("cancelled", None)
        return "cancelled"
    ex.step("final-check", ok=True)

    warnings: list[str] = []
    e = snap.entities[key]
    arr = src.radarr if e.service == "radarr" else src.sonarr
    arr_status = None
    if cfg.publish_collection and collection_remove is not None:
        try:
            collection_remove(plan.ids.get("jellyfin", []))
            ex.step("collection-remove", ok=True)
        except Exception as exc:  # noqa: BLE001 - cosmetic, never blocks
            ex.step("collection-remove", ok=False, error=str(exc))
    if dry:
        ex.step("arr-delete", dry_run=True, would=plan.actions)
    else:
        if not still_deleting(con, key, approval, ex, "arr-delete"):
            return "aborted"
        ex.step("arr-delete:sending", url=arr.http.url(*arr.delete_url(e.arr_id, cfg.import_exclusion)))
        try:
            arr_status = arr.delete(e.arr_id, cfg.import_exclusion)
        except (HttpError, WriteBlocked) as exc:
            ex.step("arr-delete", ok=False, error=str(exc))
            hold(con, key, f"{e.service} delete failed: {exc}. Check {e.service} before anything else.", now,
                 notifier, approval, always=True)
            ex.finish("held", None)
            return "held"
        ex.step("arr-delete", ok=True, status=arr_status)
        gone = _wait_gone(arr, e.arr_id, e.path)
        ex.step("arr-verify", **gone)
        if not gone["entity_gone"]:
            # The arr said yes but still has the title: touch nothing else, let the owner look.
            hold(con, key, f"{e.service} accepted the delete but still lists the title; check it by hand",
                 now, notifier, approval, always=True)
            ex.finish("held", None)
            return "held"
        if not gone["folder_gone"]:
            warnings.append(f"the folder {e.path} still exists {WAIT_SECONDS} s after the delete "
                            f"({e.service} keeps files when a folder overlaps another title's)")

    if not dry and not still_deleting(con, key, approval, ex, "torrents"):
        return "aborted"
    torrent_results = []
    for g in plan.torrents.get("groups", []):
        res = {"hashes": g["hashes"], "names": g["names"], "planned": g["action"], "why": g["why"]}
        if g["action"] == "remove":
            if dry:
                res["action"] = "would remove"
            else:
                try:
                    res["status"] = src.qbit.delete(g["hashes"])
                    res["action"] = "removed"
                except (HttpError, WriteBlocked) as exc:
                    res["action"], res["error"] = "queued", str(exc)
                    _queue_torrents(con, key, ex.id, g, plan, f"delete failed: {exc}", now)
        elif g["action"] == "queue":
            res["action"] = "queued"
            if not dry:
                _queue_torrents(con, key, ex.id, g, plan, "; ".join(g["why"]), now)
        else:
            res["action"] = "kept"
        torrent_results.append(res)
    ex.step("torrents", results=torrent_results)

    if not dry and plan.seerr_media and not still_deleting(con, key, approval, ex, "seerr"):
        return "aborted"
    seerr_results = []
    for m in plan.seerr_media:
        if dry:
            seerr_results.append({"media": m, "action": "would delete"})
            continue
        try:
            seerr_results.append({"media": m, "status": src.seerr.delete_media(m)})
        except (HttpError, WriteBlocked) as exc:
            seerr_results.append({"media": m, "error": str(exc)})
    ex.step("seerr", results=seerr_results)

    calls = src.calls(since=mark)
    gets: dict[str, int] = {}
    for c in calls:
        if c["method"] == "GET":
            base = c["url"].split("?")[0]
            gets[base] = gets.get(base, 0) + 1
    manifest = {
        "time": db.ts(now), "dry_run": dry, "key": key, "title": plan.title, "year": plan.year,
        "type": plan.kind, "library": plan.library, "ids": plan.ids, "folder": plan.folder,
        "files": plan.files, "torrents": torrent_results, "seerr": seerr_results, "bytes": plan.bytes_total,
        "freed_now": plan.freed_now, "freed_after_queue": plan.freed_eventually,
        "freed_note": "freed after the arr recycle bin purge", "votes": plan.votes, "requests": plan.requests,
        "approved_by": approval["approved_by"], "approved_at": approval["approved_at"],
        "grace_end": approval["grace_end"], "restore": plan.restore,
        "would_call": plan.actions if dry else None,
        # Every non-GET call verbatim (method, URL without keys, status); GETs counted per URL.
        "calls": [c for c in calls if c["method"] != "GET"],
        "get_calls": gets,
        "arr_status": arr_status,
        "warnings": warnings,
    }
    write_manifest(cfg, manifest)
    with db.tx(con):
        db.transition(con, key, "deleted", "engine", "dry run: nothing deleted" if dry else "deleted", now,
                      dry_run=1 if dry else 0)
        db.use_approval(con, approval["id"], "dry-run" if dry else "deleted", now)
    ex.finish("dry-run" if dry else "deleted", manifest)
    gb = plan.freed_eventually / 1e9
    notifier.send(
        "Deleted (dry run)" if dry else "Deleted",
        f"{plan.title} ({plan.year}): {plan.bytes_total / 1e9:.1f} GB, ~{gb:.1f} GB freed after the recycle purge. "
        + " ".join(warnings) + " " + plan.restore,
    )
    return "dry-run" if dry else "deleted"


def still_deleting(con, key: str, approval, ex: "Execution", step: str) -> bool:
    """Immediately before a destructive step: the title must still be `deleting` and its approval
    open (db.assert_deleting, inside BEGIN IMMEDIATE). Otherwise abort this title cleanly."""
    try:
        db.assert_deleting(con, key, approval["id"])
    except db.StateError as exc:
        ex.step(f"{step}:aborted", reason=str(exc))
        ex.finish("aborted", None)
        return False
    return True


WAIT_SECONDS = 120


def _wait_gone(arr, arr_id: int, folder: str | None) -> dict:
    """Radarr/Sonarr delete asynchronously: wait for the entity to 404 and the folder to move."""
    deadline = time.monotonic() + WAIT_SECONDS
    entity_gone = folder_gone = False
    while time.monotonic() < deadline:
        try:
            entity_gone = arr.entity(arr_id) is None
        except HttpError:
            entity_gone = False
        folder_gone = not folder or not os.path.exists(folder)
        if entity_gone and folder_gone:
            break
        time.sleep(min(3, WAIT_SECONDS))
    return {"entity_gone": entity_gone, "folder_gone": folder_gone}


def _queue_torrents(con, key: str, deletion_id: int, g: dict, plan: Plan, reason: str, now: datetime) -> None:
    own = plan.torrents.get("own_links", [])
    with db.tx(con):
        con.execute(
            "INSERT INTO torrent_queue(key, deletion_id, hashes, names, own_links, reason, queued_at) VALUES (?,?,?,?,?,?,?)",
            (key, deletion_id, json.dumps(g["hashes"]), json.dumps(g["names"]), json.dumps(own), reason, db.ts(now)))


def retry_torrents(cfg: Config, con, snap: Snapshot, src: Sources, notifier: Notifier, now: datetime) -> list[dict]:
    """Daily: queued groups are removed once the whole group passes the guard and the accounting
    (with the title's own link counts as they were before the arr delete). Groups that stay
    queued past `queue_alert_days`, or are incomplete/errored, are pushed to the owner once."""
    out = []
    if snap.torrents is None:
        return out
    by_hash = {t.hash: t for t in snap.torrents}
    for row in con.execute("SELECT * FROM torrent_queue WHERE done_at IS NULL").fetchall():
        hashes = json.loads(row["hashes"])
        present = [h for h in hashes if h in by_hash]
        if not present:
            with db.tx(con):
                con.execute("UPDATE torrent_queue SET done_at=?, outcome=? WHERE id=?",
                            (db.ts(now), "gone (removed elsewhere)", row["id"]))
            out.append({"id": row["id"], "outcome": "gone"})
            continue
        own = {(d, i): n for d, i, n in json.loads(row["own_links"])}
        members = [by_hash[h] for h in present]
        # The group is recomputed from the FULL current torrent list and must still be exactly
        # the stored group: a member gone elsewhere or a new cross-seed means a person decides.
        now_group = torrents.closure(snap.torrents, set(present))
        verdicts = []
        if now_group != set(hashes):
            action = None
            changed = f"group changed: stored {len(hashes)} torrent(s), now {len(now_group)} connected"
        else:
            tp = torrents.plan([], snap.torrents, set(hashes), cfg.min_seed_days, cfg.min_ratio, own_links=own)
            verdicts = list(tp.groups)
            ok = len(verdicts) == 1 and verdicts[0].action == "remove" and set(verdicts[0].hashes) == set(hashes)
            action = "remove" if ok else None
            changed = ""
        if action == "remove" and not cfg.dry_run:
            try:
                status = src.qbit.delete(present)
                with db.tx(con):
                    con.execute("UPDATE torrent_queue SET done_at=?, outcome=?, last_try=? WHERE id=?",
                                (db.ts(now), f"removed ({status})", db.ts(now), row["id"]))
                out.append({"id": row["id"], "outcome": "removed"})
                continue
            except (HttpError, WriteBlocked) as exc:
                reason = f"delete failed: {exc}"
        else:
            reason = changed or "; ".join(w for g in verdicts for w in g.why) or (
                "dry run" if cfg.dry_run else "not removable")
        queued_since = db.from_ts(row["queued_at"])
        stale = (now - queued_since).days >= cfg.queue_alert_days
        broken = bool(changed) or any(t.progress < 1 or t.state in torrents.BAD_STATES for t in members)
        with db.tx(con):
            con.execute("UPDATE torrent_queue SET last_try=?, reason=? WHERE id=?", (db.ts(now), reason, row["id"]))
            notify = (stale or broken) and not row["notified"]
            if notify:
                con.execute("UPDATE torrent_queue SET notified=1 WHERE id=?", (row["id"],))
        if notify:
            notifier.send("Torrent removal waiting", f"{', '.join(json.loads(row['names']))}: {reason}")
        out.append({"id": row["id"], "outcome": "queued", "reason": reason})
    return out
