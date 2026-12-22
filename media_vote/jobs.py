"""The jobs: `candidates` (weekly), `daily`, `sync` (every few minutes), `nudge`, session pruning,
`backup-db` and `status`. They hold the API keys; the web unit never does."""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import urlparse

from . import badges, db, engine, rules, torrents
from .config import Config
from .http import DataError, HttpError
from .model import iso, norm_id
from .notify import Notifier
from .snapshot import Snapshot, Sources, is_privileged, take


def log(*a) -> None:
    print(*a, file=sys.stderr, flush=True)


def human_bytes(n: int | float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1000
    return f"{n:.1f} TB"


# ── cards: what the web shows, computed here ─────────────────────────────────────────────────


def make_card(cfg: Config, snap: Snapshot, key: str, agg, prots, verdict, tplan, claim_rows=None) -> dict:
    e = snap.entities[key]
    el = snap.linkage.by_entity[key]
    names = {u.id: u.name for u in snap.known_users.values()}
    votes = [{"user": names.get(u, u), "user_id": u, "vote": ua.vote}
             for u, ua in sorted(agg.users.items(), key=lambda kv: names.get(kv[0], kv[0])) if ua.vote]
    reqs = []
    prot_by_req = {p.request_ident: p for p in prots if p.request_ident is not None}
    for r in snap.requests_by_key.get(key, []):
        p = prot_by_req.get(r.ident)
        uid, who = rules.resolve_requester(r, snap.known_users)
        reqs.append({"id": r.id, "ident": r.ident, "user": r.requester_name, "user_id": uid, "requester": who,
                     "status": r.status, "created": iso(r.created_at), "protects": p is not None,
                     "ambiguous": r.ambiguous, "kind": p.kind if p else None, "seasons": p.seasons if p else []})
    # Open keep-claims, also those the rules consider fulfilled (watched or rated after the claim):
    # the owner sees who asked to keep it before approving.
    protecting = {p.claim_id for p in prots if p.kind == "claim"}
    claims = [{"user": c["user_name"], "user_id": c["user_id"], "since": c["created_at"],
               "protects": c["id"] in protecting,
               "released_by": None if c["id"] in protecting else ("rated" if c["rated_at"] else "watched or rated since")}
              for c in claim_rows.get(key, [])] if claim_rows else []
    poster = sorted(el.title_items)[0] if el.title_items else None
    return {
        "key": key, "kind": e.kind, "title": e.title, "year": e.year, "libraries": sorted(el.libraries),
        "poster": poster, "items": sorted(el.title_items), "folder": e.path, "files": len(e.files),
        "size": e.size_on_disk or sum(f.size for f in e.files),
        "freed_now": tplan.freed_now if tplan else None,
        "freed_eventually": tplan.freed_eventually if tplan else None,
        "unexplained": tplan.unexplained if tplan else [],
        "torrent_groups": [g.as_dict() for g in tplan.groups] if tplan else [],
        "newest": iso(verdict.newest) if verdict else None,
        "reasons": verdict.reasons if verdict else [], "blockers": verdict.blockers if verdict else [],
        "votes": votes, "likes": sum(1 for v in votes if v["vote"] == "like"),
        "dislikes": sum(1 for v in votes if v["vote"] == "dislike"),
        "last_play": {"user": names.get(agg.last_played_by, agg.last_played_by), "at": iso(agg.last_played)}
        if agg.last_played else None,
        "requests": reqs,
        "claims": claims,
        "protections": [p.as_dict() for p in prots],
        "fingerprint": rules.fingerprint(e, snap.stats, agg),
        "computed": iso(snap.now),
    }


def _db_context(con):
    answered_no, released = engine.answers_and_releases(con)
    claims = defaultdict(list)
    claim_rows = defaultdict(list)
    for r in con.execute("SELECT * FROM claims WHERE released_at IS NULL"):
        claims[r["key"]].append(engine.rules_claim(r))
        claim_rows[r["key"]].append(dict(r))
    return answered_no, released, claims, claim_rows


def _torrent_plan(cfg: Config, snap: Snapshot, src: Sources, key: str):
    if snap.torrents is None:
        return None
    e = snap.entities[key]
    files = [(f.path, snap.stats[f.path]) for f in e.files if f.path in snap.stats]
    hist = (src.radarr if e.service == "radarr" else src.sonarr).history_hashes(e.arr_id)
    return torrents.plan(files, snap.torrents, hist, cfg.min_seed_days, cfg.min_ratio)


def title_meta(snap: Snapshot, key: str) -> dict:
    e = snap.entities[key]
    el = snap.linkage.by_entity.get(key)
    return {"key": key, "kind": e.kind, "service": e.service, "arr_id": e.arr_id, "tmdb": e.tmdb, "tvdb": e.tvdb,
            "imdb": e.imdb, "title": e.title, "year": e.year,
            "library": ", ".join(sorted(el.libraries)) if el else None}


# ── weekly ───────────────────────────────────────────────────────────────────────────────────


def candidates(cfg: Config, con, src: Sources, notifier: Notifier, now: datetime, snap: Snapshot | None = None) -> dict:
    snap = snap or take(cfg, src, now)
    answered_no, released, claims, claim_rows = _db_context(con)
    evaluated = {}
    for key in sorted(snap.linkage.by_entity):
        e = snap.entities[key]
        el = snap.linkage.by_entity[key]
        agg = rules.aggregate(e, el, snap.users, snap.userdata, snap.date_created())
        prots = rules.protections(e, agg, snap.requests_by_key.get(key, []), claims.get(key, []),
                                  snap.known_users, answered_no, released)
        v = rules.candidate(e, agg, prots, snap.known_users, now, cfg.months)
        if v.qualifies and not (el.libraries & snap.proposable_libraries):
            # Linked (so its votes/plays count) but only shown in a library that is not a
            # movies/tvshows library: never proposed.
            v.qualifies = False
            v.blockers.append("not in a movies/tvshows library")
        evaluated[key] = (e, agg, prots, v)

    new, dropped, kept = [], [], []
    with db.tx(con):
        for key, (_e, agg, prots, v) in evaluated.items():
            row = db.title(con, key)
            st = row["state"] if row else None
            card = None
            if v.qualifies or st in db.ACTIVE or st == "candidate":
                tplan = _torrent_plan(cfg, snap, src, key) if v.qualifies or st in db.ACTIVE else None
                card = make_card(cfg, snap, key, agg, prots, v, tplan, claim_rows)
            if v.qualifies:
                if st in (None, "new", "withdrawn", "cancelled") or (
                        st == "snoozed" and db.from_ts(row["snooze_until"]) <= now):
                    db.upsert_title(con, title_meta(snap, key), card, now)
                    db.transition(con, key, "candidate", "candidates", ", ".join(v.reasons), now)
                    new.append(key)
                elif st == "candidate":
                    db.upsert_title(con, title_meta(snap, key), card, now)
                    kept.append(key)
                elif card is not None:
                    db.upsert_title(con, title_meta(snap, key), card, now)
            else:
                if st == "candidate":
                    db.upsert_title(con, title_meta(snap, key), card, now)
                    db.transition(con, key, "withdrawn", "candidates", "; ".join(v.blockers) or "no reason any more", now)
                    dropped.append(key)
                elif st == "snoozed" and db.from_ts(row["snooze_until"]) <= now:
                    db.transition(con, key, "withdrawn", "candidates", "snooze over; " + "; ".join(v.blockers), now)
                elif st in db.ACTIVE and card is not None:
                    db.upsert_title(con, title_meta(snap, key), card, now)
        # Candidates whose entity no longer resolves (gone from the arr, unlinked, ambiguous).
        for row in con.execute("SELECT key FROM titles WHERE state='candidate'").fetchall():
            if row["key"] not in evaluated:
                why = snap.linkage.ambiguous.get(row["key"]) or (
                    "no longer in Radarr/Sonarr" if row["key"] not in snap.entities else "no Jellyfin item linked any more")
                db.transition(con, row["key"], "withdrawn", "candidates", why, now)
                dropped.append(row["key"])
        write_web_snapshots(cfg, con, snap, evaluated)

    total = 0
    for key in new:
        card = json.loads(db.title(con, key)["card"] or "{}")
        total += card.get("freed_eventually") or 0
    summary = {"candidates": len(new) + len(kept), "new": len(new), "withdrawn": len(dropped),
               "new_freed_bytes": total}
    if new:
        notifier.send("media-vote", f"{len(new)} new candidates, {human_bytes(total)} -> {cfg.public_url.rstrip('/')}/review")
    return summary


def write_web_snapshots(cfg: Config, con, snap: Snapshot, evaluated: dict) -> None:
    names = {u.id: u.name for u in snap.known_users.values()}
    protected = []
    owner_released_by_played = 0
    admin_ids = {u.id for u in snap.known_users.values() if u.name in cfg.admin_users}
    for key, (e, agg, prots, _v) in evaluated.items():
        for p in prots:
            if p.kind in ("request", "request_ambiguous", "request_unresolved", "claim", "pending_request"):
                protected.append({"key": key, "title": e.title, "year": e.year, **p.as_dict()})
        for r in snap.requests_by_key.get(key, []):
            uid = rules.resolve_requester(r, snap.known_users)[0]
            if r.active and uid in admin_ids and agg.user(uid).played_title and not any(
                    p.request_ident == r.ident for p in prots):
                owner_released_by_played += 1
    unresolved = [{"id": r.id, "user": r.requester_name, "type": r.type, "tmdb": r.tmdb, "tvdb": r.tvdb,
                   "status": r.status, "created": iso(r.created_at)} for r in snap.unresolved_requests]
    db.put_snapshot(con, "protected", {"titles": protected, "unresolved": unresolved,
                                       "owner_released_by_played": owner_released_by_played})
    items = snap.items
    db.put_snapshot(con, "unmanaged", {
        "entities": [{"key": k, "title": snap.entities[k].title, "year": snap.entities[k].year,
                      "folder": snap.entities[k].path or snap.entities[k].raw_path}
                     for k in snap.linkage.unmanaged_entities if k in snap.entities],
        "items": [{"id": i, "name": items[i].name, "type": items[i].type, "library": items[i].library,
                   "path": (items[i].paths or [None])[0]} for i in snap.linkage.unmanaged_items if i in items],
        "ambiguous": [{"key": k, "title": snap.entities[k].title if k in snap.entities else k, "why": w}
                      for k, w in sorted(snap.linkage.ambiguous.items())],
    })
    if snap.full:
        write_user_state(cfg, con, snap, evaluated, names)


def write_user_state(cfg: Config, con, snap: Snapshot, evaluated: dict, names: dict) -> None:
    """Per user: the "still want it?" prompts that are due, and how many watched titles are unrated."""
    now = snap.now
    yes = defaultdict(lambda: None)
    for r in con.execute("SELECT req_ident, claim_id, user_id, MAX(at) AS at FROM answers WHERE answer='yes' "
                         "GROUP BY req_ident, claim_id, user_id"):
        yes[(r["req_ident"], r["claim_id"], r["user_id"])] = db.from_ts(r["at"])
    # "Later" on the site: not due until then (the web filters too, for the minutes until this runs).
    con.execute("DELETE FROM prompt_later WHERE until <= ?", (db.ts(now),))
    later = {(r["user_id"], r["ident"]) for r in con.execute("SELECT user_id, ident FROM prompt_later")}
    prompts = defaultdict(list)
    for key, (e, _agg, prots, _v) in evaluated.items():
        el = snap.linkage.by_entity[key]
        poster = sorted(el.title_items)[0] if el.title_items else None
        for p in prots:
            if p.kind == "request":
                r = next(x for x in snap.requests_by_key[key] if x.ident == p.request_ident)
                if (p.user_id, f"req:{r.ident}") in later:
                    continue
                if rules.prompt_due(r.created_at, r.media_added_at, yes[(r.ident, None, p.user_id)], now, cfg.months):
                    prompts[p.user_id].append({"request_id": r.id, "req_ident": r.ident, "key": key,
                                               "title": e.title, "year": e.year,
                                               "requested": iso(r.created_at), "seasons": p.seasons,
                                               "poster": poster, "kind": e.kind})
            elif p.kind == "claim":
                row = con.execute("SELECT created_at FROM claims WHERE id=?", (p.claim_id,)).fetchone()
                created = db.from_ts(row["created_at"]) if row else None
                if (p.user_id, f"claim:{p.claim_id}") in later:
                    continue
                if rules.prompt_due(created, None, yes[(None, p.claim_id, p.user_id)], now, cfg.months):
                    prompts[p.user_id].append({"claim_id": p.claim_id, "key": key, "title": e.title, "year": e.year,
                                               "requested": iso(created), "seasons": p.seasons, "poster": poster,
                                               "kind": e.kind})
    # Unrated: watched movies and series with at least one played episode, Likes not set.
    skips = defaultdict(set)
    for r in con.execute("SELECT user_id, item_id FROM skips"):
        skips[r["user_id"]].add(r["item_id"])
    played_series: dict[str, dict[str, str]] = defaultdict(dict)  # user -> series id -> last played
    for (uid, iid), ud in snap.userdata.items():
        it = snap.items.get(iid)
        if it and it.type == "Episode" and ud.played and it.series_id:
            last = iso(ud.last_played) or ""
            if last >= played_series[uid].get(it.series_id, ""):
                played_series[uid][it.series_id] = last
    con.execute("DELETE FROM user_state")
    for u in snap.users:
        unrated = 0
        watched_list = []
        for iid, it in snap.items.items():
            ud = snap.userdata.get((u.id, iid))
            if it.type == "Movie":
                watched = bool(ud and ud.played)
                last = iso(ud.last_played) if ud else None
            elif it.type == "Series":
                watched = iid in played_series[u.id]
                last = played_series[u.id].get(iid)
            else:
                continue
            if not watched:
                continue
            likes = ud.likes if ud else None
            if likes is None and iid not in skips[u.id]:
                unrated += 1
            if u.privileged:
                watched_list.append({"id": iid, "name": it.name, "year": it.year, "type": it.type,
                                     "last": last or "", "likes": likes})
        data = {"prompts": prompts.get(u.id, []), "unrated": unrated}
        if u.privileged:
            # The web keeps no Jellyfin token for this user, so it shows this list instead of
            # asking Jellyfin live (ratings made since are overlaid from the rating queue).
            watched_list.sort(key=lambda x: x["last"], reverse=True)
            data["watched"] = watched_list
        con.execute("INSERT INTO user_state(user_id, user_name, data, updated_at) VALUES (?,?,?,?)",
                    (u.id, u.name, json.dumps(data, default=str), db.ts(now)))


# ── daily ────────────────────────────────────────────────────────────────────────────────────


def daily(cfg: Config, con, src: Sources, notifier: Notifier, now: datetime) -> dict:
    summary: dict = {"cancelled": [], "held": [], "deleted": [], "dry_run": [], "waiting": [],
                     "needs_release": [], "aborted": []}
    # A title left in `deleting` means a run died mid-way: never continue blindly. It is held, and
    # only the owner's explicit "resume" on the review page lets a later run try again.
    interrupted = set()
    for row in con.execute("SELECT key, title FROM titles WHERE state='deleting'").fetchall():
        engine.hold(con, row["key"], "interrupted: an earlier run stopped while deleting it. Check the manifest "
                    "and the arr, then resume it on the review page", now, notifier, db.open_approval(con, row["key"]),
                    always=True, needs_release=True)
        interrupted.add(row["key"])
        summary["held"].append(row["key"])
    rows = con.execute("SELECT t.key, t.state, a.needs_release FROM titles t LEFT JOIN approvals a "
                       "ON a.key=t.key AND a.used_at IS NULL WHERE t.state IN ('approved','held')").fetchall()
    active = [r["key"] for r in rows if r["key"] not in interrupted]
    in_scope = {r["key"] for r in rows if r["key"] not in interrupted and not r["needs_release"]}
    queued = con.execute("SELECT COUNT(*) FROM torrent_queue WHERE done_at IS NULL").fetchone()[0]
    if active or queued:
        snap = take(cfg, src, now, keys=in_scope, torrents=True)
        for key in active:
            approval = db.open_approval(con, key)
            row = db.title(con, key)
            if approval is None:
                with db.tx(con):
                    db.transition(con, key, "cancelled", "daily", "no open approval (integrity)", now)
                summary["cancelled"].append(key)
                continue
            if row["state"] == "held" and approval["held_since"] and \
                    db.from_ts(approval["held_since"]) + timedelta(days=cfg.held_cancel_days) <= now:
                with db.tx(con):
                    db.cancel(con, key, "daily", f"held for {cfg.held_cancel_days} days", now)
                summary["cancelled"].append(key)
                continue
            if approval["needs_release"]:
                summary["needs_release"].append(key)
                continue
            if db.from_ts(approval["grace_end"]) <= now:
                out = engine.execute(cfg, con, snap, src, key, notifier, now,
                                     collection_remove=_collection_remover(cfg, con, src))
                summary[{"deleted": "deleted", "dry-run": "dry_run", "held": "held", "aborted": "aborted",
                         "cancelled": "cancelled"}.get(out, "held")].append(key)
                continue
            plan = engine.build_plan(cfg, snap, src, con, key, approval)
            store_plan(con, key, plan)
            if plan.cancels:
                with db.tx(con):
                    db.cancel(con, key, "daily", "; ".join(plan.cancels), now)
                summary["cancelled"].append(key)
            else:
                summary["waiting"].append(key)
        summary["torrents"] = engine.retry_torrents(cfg, con, snap, src, notifier, now)
    summary["sessions"] = prune_sessions(cfg, con, src, now)
    # Repairs drift (someone edited the collection or the CSS), and the date labels move on.
    summary["badges"] = publish(con, "badges", lambda: reconcile_badges(cfg, con, src, now, force=True))
    if cfg.publish_collection:
        summary["collection"] = publish(con, "collection", lambda: reconcile_collection(cfg, con, src))
    return summary


def store_plan(con, key: str, plan) -> None:
    with db.tx(con):
        con.execute("INSERT INTO plans(key, computed_at, plan) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE "
                    "SET computed_at=excluded.computed_at, plan=excluded.plan",
                    (key, db.ts(), json.dumps(plan.as_dict(), default=str)))


DEVICE_RE = re.compile(r"^media-vote-[0-9a-f]{24}$")


def prune_sessions(cfg: Config, con, src: Sources, now: datetime) -> int:
    """Expired sessions go; their Jellyfin devices (one per sign-in) are revoked with the admin key."""
    t = now.timestamp()
    idle = cfg.admin_idle_hours * 3600
    # A user who became privileged (admin, deletion rights) after signing in: their session holds
    # a token the web must not keep. End it and revoke the device.
    privileged_now = {norm_id(u.get("Id")) for u in src.jellyfin.users() if is_privileged(u.get("Policy") or {})}
    with db.tx(con):
        rows = con.execute("SELECT id_hash, device_id FROM sessions WHERE expires_at < ? OR (is_admin=1 AND last_seen < ?)",
                           (t, t - idle)).fetchall()
        rows += [r for r in con.execute("SELECT id_hash, device_id, user_id FROM sessions "
                                        "WHERE privileged=0 AND token_enc != ''").fetchall()
                 if r["user_id"] in privileged_now and r["id_hash"] not in {x["id_hash"] for x in rows}]
        for r in rows:
            con.execute("INSERT OR IGNORE INTO expired_devices(device_id, at) VALUES (?, ?)", (r["device_id"], t))
            con.execute("DELETE FROM sessions WHERE id_hash=?", (r["id_hash"],))
        con.execute("DELETE FROM pending_logins WHERE created_at < ?", (t - 900,))
        con.execute("DELETE FROM throttle WHERE at < ?", (t - 86400,))
    n = 0
    for r in con.execute("SELECT device_id FROM expired_devices").fetchall():
        if not DEVICE_RE.match(r["device_id"] or ""):
            # Only ever revoke devices this app created (the web writes this table).
            log(f"refusing to revoke device {r['device_id']!r}: not a media-vote device id")
            con.execute("DELETE FROM expired_devices WHERE device_id=?", (r["device_id"],))
            continue
        try:
            src.jellyfin.delete_device(r["device_id"])
        except Exception as exc:  # noqa: BLE001
            if "404" not in str(exc):
                log(f"device {r['device_id']}: {exc}")
                continue
        con.execute("DELETE FROM expired_devices WHERE device_id=?", (r["device_id"],))
        n += 1
    return n


# ── sync (every few minutes) ───────────────────────────────────────────────────────────────


def _collection_remover(cfg: Config, con, src: Sources):
    def remove(item_ids: list[str]) -> None:
        cid = _collection_id(cfg, con, src, create=False)
        if cid:
            src.jellyfin.remove_from_collection(cid, item_ids)
    return remove


def _collection_id(cfg: Config, con, src: Sources, create: bool) -> str | None:
    r = con.execute("SELECT v FROM meta WHERE k='collection_id'").fetchone()
    if r:
        return r["v"]
    for c in src.jellyfin.collections():
        if c.get("Name") == cfg.collection_name:
            con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('collection_id', ?)", (c["Id"],))
            return c["Id"]
    if not create:
        return None
    cid = src.jellyfin.create_collection(cfg.collection_name, [])
    con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('collection_id', ?)", (cid,))
    return cid


def _meta(con, k: str) -> str | None:
    r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else None


def _set_meta(con, k: str, v: str) -> None:
    con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (k, v))


def collection_wanted(con) -> list[str]:
    want = set()
    for r in con.execute("SELECT card FROM titles WHERE state IN ('approved','deleting','held')"):
        want |= set(json.loads(r["card"] or "{}").get("items", []))
    return sorted(want)


def publish(con, name: str, fn) -> dict:
    """Run one of the Jellyfin publishers (collection, badges): they only show what the engine
    decided, so an error in one is logged (once per distinct message) and reported in the
    summary instead of failing the job and starving the other one, or the nudge after them.
    The next sync tries again."""
    try:
        out = fn()
    except (HttpError, DataError) as exc:
        if _meta(con, f"{name}_failed") != str(exc):
            log(f"{name}: {exc}; trying again at the next sync")
            _set_meta(con, f"{name}_failed", str(exc))
        if name == "collection" and isinstance(exc, HttpError) and exc.status == 404:
            con.execute("DELETE FROM meta WHERE k='collection_id'")  # deleted in Jellyfin: find or create it anew
        return {"error": str(exc)}
    con.execute("DELETE FROM meta WHERE k=?", (f"{name}_failed",))
    return out


def reconcile_collection(cfg: Config, con, src: Sources) -> dict:
    if not cfg.publish_collection:
        return {"skipped": "publishCollection is off"}
    want = set(collection_wanted(con))
    cid = _collection_id(cfg, con, src, create=bool(want))
    if not cid:
        _set_meta(con, "collection_published", json.dumps([]))
        return {"members": 0}
    have = {i["Id"] for i in src.jellyfin.collection_items(cid)}
    add, remove = sorted(want - have), sorted(have - want)
    src.jellyfin.add_to_collection(cid, add)
    src.jellyfin.remove_from_collection(cid, remove)
    _set_meta(con, "collection_published", json.dumps(sorted(want)))
    return {"added": len(add), "removed": len(remove)}


def leaving_titles(con, now: datetime) -> list[badges.Leaving]:
    """What the badges show: each title in Leaving soon with its items and the (local) day its
    grace period ends; no day once that has passed (a held deletion)."""
    today = now.astimezone().date()
    out = []
    for r in con.execute("SELECT t.card, a.grace_end FROM titles t LEFT JOIN approvals a ON a.key=t.key "
                         "AND a.used_at IS NULL WHERE t.state IN ('approved','deleting','held') ORDER BY t.key"):
        end = db.from_ts(r["grace_end"])
        day = end.astimezone().date() if end else None
        out.append(badges.Leaving(tuple(json.loads(r["card"] or "{}").get("items", [])),
                                  day if day and day >= today else None))
    return out


def badge_block(cfg: Config, con, now: datetime) -> str:
    if not cfg.publish_badges:
        return ""
    texts = badges.Texts(cfg.badge_label, cfg.badge_label_undated, cfg.badge_detail, cfg.badge_detail_undated,
                         cfg.badge_date_format)
    return badges.build_block(leaving_titles(con, now), texts, urlparse(cfg.public_url).hostname or cfg.public_url)


def reconcile_badges(cfg: Config, con, src: Sources, now: datetime, force: bool = False) -> dict:
    """Keep media-vote's block in Jellyfin's custom CSS equal to what badge_block() wants. Without
    `force` (sync), Jellyfin is only asked when the wanted block differs from the one written last;
    `force` (daily) reads it anyway, which repairs a block someone edited or removed. With badges
    off, Jellyfin is asked only until the block media-vote wrote is gone."""
    block = badge_block(cfg, con, now)
    last = _meta(con, "badges_block")
    if not cfg.publish_badges and not last:
        return {"skipped": "badges are off"}
    if not force and block == last:
        return {"unchanged": True}
    options = src.jellyfin.branding()
    try:
        css = badges.splice(options.get("CustomCss"), block)
    except badges.BlockError as exc:
        if _meta(con, "badges_error") != str(exc):  # once, not every sync run
            log(f"badges: {exc}; leaving the custom CSS alone (fix or remove the block by hand)")
            _set_meta(con, "badges_error", str(exc))
        return {"error": str(exc)}
    con.execute("DELETE FROM meta WHERE k='badges_error'")
    written = css != (options.get("CustomCss") or "")
    if written:
        src.jellyfin.set_branding({**options, "CustomCss": css})
    _set_meta(con, "badges_block", block)
    return {"written": written, "titles": len(leaving_titles(con, now)) if block else 0}


def announce_approvals(con, notifier: Notifier) -> int:
    """Every approval is pushed to the owner once, by the jobs (not by the web that wrote it):
    "X approved by Y, deleted on D (dry-run|LIVE)"."""
    n = 0
    for a in con.execute("SELECT a.*, t.title, t.year FROM approvals a JOIN titles t ON t.key=a.key "
                         "WHERE a.announced=0").fetchall():
        label = a["title"] + (f" ({a['year']})" if a["year"] else "")
        notifier.send("Approved for deletion", f"{label} approved by {a['approved_by']}, deleted on "
                      f"{a['grace_end'][:10]} ({'dry-run' if a['dry_run'] else 'LIVE'})")
        con.execute("UPDATE approvals SET announced=1 WHERE id=?", (a["id"],))
        n += 1
    return n


RATEABLE = ("Movie", "Series", "Season", "Episode")


def apply_ratings(con, src: Sources) -> int:
    """Votes of users whose token the web may not keep (admins, deletion rights), applied with the
    admin key for exactly that user. The queue is written by the web, so each row is checked
    first: a fresh /Users read must show the user as privileged (and enabled), the user must have
    signed in with a privileged session (recorded at sign-in), and the item must exist in
    Jellyfin as a movie/series/season/episode. Anything else is refused: logged, never sent."""
    rows = con.execute("SELECT * FROM rating_queue WHERE done_at IS NULL ORDER BY id").fetchall()
    if not rows:
        return 0
    users = {norm_id(u.get("Id")): u for u in src.jellyfin.users()}
    signed_in = {r["user_id"] for r in con.execute("SELECT user_id FROM privileged_signins")}
    ids = sorted({r["item_id"] for r in rows})
    known = {i["Id"] for i in src.jellyfin.items_by_ids(ids, {"Fields": "", "EnableImageTypes": "None"})
             if i.get("Type") in RATEABLE}
    n = 0
    for r in rows:
        u = users.get(norm_id(r["user_id"]))
        pol = (u or {}).get("Policy") or {}
        why = None
        if u is None or not is_privileged(pol) or pol.get("IsDisabled"):
            why = "the user is not a privileged, enabled Jellyfin user now"
        elif r["user_id"] not in signed_in:
            why = "no privileged sign-in recorded for this user"
        elif r["item_id"] not in known:
            why = "not a known movie/series/season/episode"
        if why:
            result = f"refused: {why}"
            log(f"rating queue #{r['id']} ({r['user_id']}, {r['item_id']}, {r['value']}) {result}")
        else:
            try:
                if r["value"] == "clear":
                    src.jellyfin.clear_rating(r["item_id"], user_id=r["user_id"])
                else:
                    src.jellyfin.set_rating(r["item_id"], r["value"] == "like", user_id=r["user_id"])
                result = "ok"
                n += 1
            except Exception as exc:  # noqa: BLE001 - recorded, the user sees it as not applied
                result = f"error: {exc}"[:300]
        con.execute("UPDATE rating_queue SET done_at=?, result=? WHERE id=?", (db.ts(), result, r["id"]))
    return n


def record_claim_likes(con, src: Sources) -> int:
    """For each new claim, the claimant's Likes on the title item(s) at claim time: only a rating
    that differs from this releases the claim."""
    n = 0
    for c in con.execute("SELECT c.id, c.user_id, t.card FROM claims c JOIN titles t ON t.key=c.key "
                         "WHERE c.released_at IS NULL AND c.likes_before IS NULL").fetchall():
        before = {}
        try:
            for item in json.loads(c["card"] or "{}").get("items", []):
                ud = src.jellyfin.user_data(item, user_id=c["user_id"])
                before[item] = ud.get("Likes") if isinstance(ud.get("Likes"), bool) else None
        except Exception as exc:  # noqa: BLE001 - not recorded yet: no Jellyfin rating releases the claim
            log(f"claim {c['id']}: cannot read the claimant's likes yet: {exc}")
            continue
        con.execute("UPDATE claims SET likes_before=? WHERE id=?", (json.dumps(before), c["id"]))
        n += 1
    return n


def sync(cfg: Config, con, src: Sources, notifier: Notifier, now: datetime) -> dict:
    rows = con.execute("SELECT * FROM queue WHERE done_at IS NULL ORDER BY id").fetchall()
    out = {"notified": 0, "plans": 0, "collection": None,
           "approvals_announced": announce_approvals(con, notifier),
           "ratings_applied": apply_ratings(con, src), "claims_recorded": record_claim_likes(con, src),
           "sessions": prune_sessions(cfg, con, src, now)}
    plan_keys = set()
    collection = False
    for r in rows:
        if r["kind"] == "notify":
            p = json.loads(r["payload"] or "{}")
            notifier.send(p.get("title", "media-vote"), p.get("message", ""))
            out["notified"] += 1
        elif r["kind"] == "approved":
            plan_keys.add(r["key"])
            collection = True
        elif r["kind"] == "collection":
            collection = True
        con.execute("UPDATE queue SET done_at=? WHERE id=?", (db.ts(), r["id"]))
    plan_keys = {k for k in plan_keys if db.state(con, k) in db.ACTIVE}
    if plan_keys:
        snap = take(cfg, src, now, keys=plan_keys, torrents=True)
        for key in sorted(plan_keys):
            plan = engine.build_plan(cfg, snap, src, con, key, db.open_approval(con, key))
            store_plan(con, key, plan)
            out["plans"] += 1
    out["badges"] = publish(con, "badges", lambda: reconcile_badges(cfg, con, src, now))
    if collection or (cfg.publish_collection and _meta(con, "collection_published") != json.dumps(collection_wanted(con))):
        out["collection"] = publish(con, "collection", lambda: reconcile_collection(cfg, con, src))
    out["nudged"] = nudge(cfg, con, src, now)
    return out


# ── nudge ──────────────────────────────────────────────────────────────────────────────────


def nudge(cfg: Config, con, src: Sources, now: datetime, local_hour: int | None = None) -> int:
    if not cfg.nudge_enable:
        return 0
    hour = local_hour if local_hour is not None else datetime.now().hour
    start, end = cfg.nudge_hours
    if not start <= hour < end:
        return 0
    leaving = con.execute("SELECT COUNT(*) FROM titles WHERE state IN ('approved','held')").fetchone()[0]
    states = {r["user_id"]: json.loads(r["data"]) for r in con.execute("SELECT user_id, data FROM user_state")}
    site = urlparse(cfg.public_url).hostname or cfg.public_url
    sent = 0
    for s in src.jellyfin.sessions(active_within=120):
        uid, sid = s.get("UserId"), s.get("Id")
        if not uid or not sid or not s.get("NowPlayingItem"):
            continue
        st = states.get(uid, {})
        prompts = len(st.get("prompts", []))
        unrated = int(st.get("unrated", 0))
        if not (prompts or leaving or unrated >= cfg.nudge_min_unrated):
            continue
        last = con.execute("SELECT MAX(at) FROM nudges WHERE user_id=?", (uid,)).fetchone()[0]
        if last and db.from_ts(last) > now - timedelta(days=7):
            continue
        text = cfg.nudge_text.format(pending=prompts + leaving + unrated, prompts=prompts, leaving=leaving,
                                     unrated=unrated, site=site)
        src.jellyfin.send_message(sid, "media-vote", text)
        con.execute("INSERT INTO nudges(user_id, session_id, at, text) VALUES (?,?,?,?)", (uid, sid, db.ts(now), text))
        sent += 1
    return sent


# ── status / backup ─────────────────────────────────────────────────────────────────────────


def status(cfg: Config, con) -> dict:
    states = {r["state"]: r["n"] for r in con.execute("SELECT state, COUNT(*) AS n FROM titles GROUP BY state")}
    runs = [dict(r) for r in con.execute("SELECT job, started_at, finished_at, ok, error FROM job_runs ORDER BY id DESC LIMIT 10")]
    queued = con.execute("SELECT COUNT(*) FROM torrent_queue WHERE done_at IS NULL").fetchone()[0]
    return {"dry_run": cfg.dry_run, "publish_collection": cfg.publish_collection,
            "publish_badges": cfg.publish_badges, "states": states,
            "torrents_queued": queued, "runs": runs}


def candidate_report(con, top: int = 15) -> dict:
    rows = [dict(r) for r in con.execute("SELECT key, title, year, library, card FROM titles WHERE state='candidate'")]
    cards = []
    for r in rows:
        c = json.loads(r["card"] or "{}")
        cards.append({"key": r["key"], "title": r["title"], "year": r["year"], "library": r["library"],
                      "size": c.get("size") or 0, "freed": c.get("freed_eventually") or 0,
                      "freed_now": c.get("freed_now") or 0, "reasons": c.get("reasons"),
                      "unexplained": len(c.get("unexplained") or [])})
    cards.sort(key=lambda c: (-c["freed"], -c["size"]))
    return {"count": len(cards), "size": sum(c["size"] for c in cards), "freed": sum(c["freed"] for c in cards),
            "freed_now": sum(c["freed_now"] for c in cards), "top": cards[:top]}

