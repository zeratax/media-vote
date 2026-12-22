"""The rules, pure (no I/O, no clock: `now` is always passed in). Every hard rule lives here and is
pinned by tests/test_rules.py.

Hard rules (README "Safety rules"):
  1. Only titles the owner approved one at a time are ever deleted (db.py / engine.py).
  2. Requester rule: an approved/completed Seerr request protects its title until the requester
     watched it (movie: Played; series: every requested Sonarr season fully played, per file),
     rated it, or answered "no, it can go". An unknown requester protects until an admin
     releases that request.
  3. Any like or favorite by anyone (series: on the series, a season or an episode), any keep
     claim, or a new request protects.
  4. Dry run (http.py's read-only clients + engine.py).
  5. Fresh re-check before deleting; any doubt holds (engine.py).
  6. Never delete from disk directly (engine.py only calls the APIs).
"""

from __future__ import annotations

import calendar
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .link import EntityLink
from .model import Claim, Entity, Request, Stat, User, UserData, iso, norm_id


def months_before(now: datetime, months: int) -> datetime:
    """The same wall-clock moment `months` calendar months earlier (day clamped to the month)."""
    y, m = now.year, now.month - months
    while m <= 0:
        m += 12
        y -= 1
    d = min(now.day, calendar.monthrange(y, m)[1])
    return now.replace(year=y, month=m, day=d)


def months_after(t: datetime, months: int) -> datetime:
    y, m = t.year, t.month + months
    while m > 12:
        m -= 12
        y += 1
    d = min(t.day, calendar.monthrange(y, m)[1])
    return t.replace(year=y, month=m, day=d)


# ── aggregation over every Jellyfin item linked to an entity ─────────────────────────────────


@dataclass
class UserAgg:
    liked: bool = False
    favorite: bool = False
    disliked: bool = False
    rated: bool = False  # Likes set (either way) on the title item (Movie / Series)
    played_files: set[int] = field(default_factory=set)  # arr file ids (per file path)
    played_title: bool = False  # movie: Played; series: at least one episode played
    # When each arr file / the movie was last played by this user (None: played, date unknown).
    played_files_at: dict[int, datetime | None] = field(default_factory=dict)
    played_title_at: datetime | None = None
    title_likes: dict[str, bool | None] = field(default_factory=dict)  # Likes per title item
    last_played: datetime | None = None
    marks: list[tuple] = field(default_factory=list)  # (item, plays, last played, position)

    @property
    def vote(self) -> str | None:
        if self.liked or self.favorite:
            return "like"
        if self.disliked:
            return "dislike"
        return None


@dataclass
class Agg:
    users: dict[str, UserAgg] = field(default_factory=dict)
    last_played: datetime | None = None
    last_played_by: str | None = None
    newest_date_created: datetime | None = None

    def user(self, uid: str) -> UserAgg:
        return self.users.get(uid) or UserAgg()


def aggregate(
    entity: Entity,
    el: EntityLink,
    users: list[User],
    userdata: dict[tuple[str, str], UserData],
    date_created: dict[str, datetime | None] | None = None,
) -> Agg:
    """Votes, favorites and plays of every user over every item linked to the entity (duplicates
    across libraries, alternate versions). Series: a like/favorite on the series, any season or
    any episode counts; a dislike only on the series item."""
    agg = Agg()
    if date_created:
        dates = [date_created.get(i) for i in el.all_items if date_created.get(i)]
        agg.newest_date_created = max(dates) if dates else None
    for u in users:
        ua = UserAgg()
        for item in sorted(el.all_items):
            ud = userdata.get((u.id, item))
            if ud is None:
                continue
            if ud.likes is True:
                ua.liked = True
            if ud.favorite:
                ua.favorite = True
            title_item = item in el.title_items
            if title_item:
                ua.title_likes[item] = ud.likes
            if title_item and ud.likes is not None:
                ua.rated = True
            if title_item and ud.likes is False:
                ua.disliked = True
            if item in el.items and ud.played:
                for fid in el.item_files.get(item, set()):
                    ua.played_files.add(fid)
                    ua.played_files_at[fid] = _later(ua.played_files_at.get(fid), ud.last_played)
                ua.played_title_at = _later(ua.played_title_at, ud.last_played)
                ua.played_title = True
            if ud.last_played and (ua.last_played is None or ud.last_played > ua.last_played):
                ua.last_played = ud.last_played
            if ud.play_count or ud.last_played or ud.position or ud.played:
                ua.marks.append((item, ud.play_count, iso(ud.last_played), ud.position, ud.played))
        if entity.kind == "series" and not el.series_items:
            # No series item to vote on: a dislike can only come from the title item, so none.
            ua.disliked = False
        agg.users[u.id] = ua
        if ua.last_played and (agg.last_played is None or ua.last_played > agg.last_played):
            agg.last_played, agg.last_played_by = ua.last_played, u.id
    return agg


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


# ── protections ───────────────────────────────────────────────────────────────────────────


@dataclass
class Protection:
    kind: str  # request | request_ambiguous | claim | like | favorite | pending_request
    user_id: str | None = None
    user_name: str | None = None
    request_id: int | None = None
    request_ident: str | None = None
    claim_id: int | None = None
    seasons: list[int] = field(default_factory=list)  # unwatched requested seasons
    detail: str = ""

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in (None, [], "")}


def watched(entity: Entity, ua: UserAgg, seasons: list[int] | None,
            after: datetime | None = None) -> tuple[bool, list[int]]:
    """Has the user watched the title (with `after`: watched it after that moment)?

    Movie: Played on any linked item. Series: every requested season (Sonarr numbering) fully
    played, file by file. `seasons` empty/None means every season >= 1 that has files; season 0
    (specials) only counts when it is asked for explicitly. Seasons without files are ignored;
    if no wanted season has files, it is NOT watched (the request keeps protecting).
    Returns (watched, unwatched seasons)."""
    if entity.kind == "movie":
        if not ua.played_title:
            return False, []
        if after is not None:
            return ua.played_title_at is not None and ua.played_title_at > after, []
        return True, []
    by_season: dict[int, set[int]] = {}
    for f in entity.files:
        if f.season is not None:
            by_season.setdefault(f.season, set()).add(f.id)
    wanted = sorted(set(seasons)) if seasons else sorted(s for s in by_season if s >= 1)
    present = [s for s in wanted if by_season.get(s)]
    if not present:
        return False, wanted

    def file_done(fid: int) -> bool:
        if fid not in ua.played_files:
            return False
        if after is None:
            return True
        at = ua.played_files_at.get(fid)
        return at is not None and at > after

    unwatched = [s for s in present if not all(file_done(f) for f in by_season[s])]
    return not unwatched, unwatched


def resolve_requester(req: Request, users: dict[str, User]) -> tuple[str | None, str]:
    """Who made the request, as (Jellyfin user id, state); state is "user", "gone" or "unresolved".

    By Seerr's jellyfinUserId first (normalised), else by its jellyfinUsername. Owner's rule A:
    gone = Seerr names a user id that matches no current Jellyfin user and its user name matches
    none either, or the matched user is disabled (enabling the user again brings the protection
    back). No user id and no name match = unresolved: protects until the owner releases it."""
    rid = norm_id(req.requester_id)
    u = users.get(rid) if rid else None
    if u is None and req.requester_jf_name:
        name = req.requester_jf_name.strip().casefold()
        by_name = [x for x in users.values() if x.name.casefold() == name]
        u = by_name[0] if len(by_name) == 1 else None
    if u is not None:
        return u.id, ("gone" if u.disabled else "user")
    return None, ("gone" if rid else "unresolved")


def request_protection(
    req: Request,
    entity: Entity,
    agg: Agg,
    users: dict[str, User],
    answered_no: set[tuple[str, str]],
    admin_released: set[str],
) -> Protection | None:
    """Rules 2 and 3 for one request (pending, approved or completed). None = it does not protect.

    - requester gone (resolve_requester): does not protect (owner decision A);
    - requester unresolved, or the request could mean more than one title (`ambiguous`):
      protects every title it could mean until the owner releases exactly this request;
      nothing else lifts it;
    - pending: protects;
    - approved/completed: until the requester answered "no", rated the title, or watched it."""
    if req.status not in (1, 2, 5):
        return None
    uid, who = resolve_requester(req, users)
    if who == "gone":
        return None
    if who == "unresolved" or req.ambiguous:
        if req.ident in admin_released:
            return None
        if who == "unresolved":
            return Protection("request_unresolved", None, req.requester_name, request_id=req.id,
                              request_ident=req.ident, detail="Seerr names no Jellyfin user for this request")
        return Protection("request_ambiguous", uid, users[uid].name, request_id=req.id, request_ident=req.ident,
                          detail="the request matches more than one title, or its link is in doubt")
    name = users[uid].name
    if req.status == 1:
        return Protection("pending_request", uid, name, request_id=req.id, request_ident=req.ident)
    if (req.ident, uid) in answered_no:
        return None
    ua = agg.user(uid)
    if ua.rated:
        return None
    done, unwatched = watched(entity, ua, req.seasons if entity.kind == "series" else None)
    if done:
        return None
    return Protection("request", uid, name, request_id=req.id, request_ident=req.ident, seasons=unwatched)


def claim_protection(claim: Claim, entity: Entity, agg: Agg) -> Protection | None:
    """A keep-claim ("I still want to watch it") protects until its user watched the title AFTER
    making the claim (series: every file of the series, specials included, played after it), rated it after
    the claim (on the site, or a Likes value in Jellyfin that differs from the one recorded when
    the claim was made), or answered "no" (which deletes the claim row)."""
    ua = agg.user(claim.user_id)
    if claim.rated_at is not None:
        return None
    if claim.likes_before is not None:
        # As sets of values over all linked title items, never per item id: a duplicate item or
        # one Jellyfin re-created under a new id is not a new rating.
        before = {v for v in claim.likes_before.values() if v is not None}
        if {v for v in ua.title_likes.values() if v is not None} - before:
            return None
    every = sorted({f.season for f in entity.files if f.season is not None}) if entity.kind == "series" else None
    done, unwatched = watched(entity, ua, every, after=claim.created_at)
    if done:
        return None
    return Protection("claim", claim.user_id, claim.user_name, claim_id=claim.id, seasons=unwatched)


def protections(
    entity: Entity,
    agg: Agg,
    requests: list[Request],
    claims: list[Claim],
    users: dict[str, User],
    answered_no: set[tuple[str, str]],
    admin_released: set[str],
) -> list[Protection]:
    """Everything that protects the entity right now (rules 2 and 3). `answered_no` holds
    (request ident, user id) pairs, `admin_released` request idents (see Request.ident)."""
    out: list[Protection] = []
    for uid, ua in sorted(agg.users.items()):
        name = users[uid].name if uid in users else uid
        if ua.liked:
            out.append(Protection("like", uid, name))
        if ua.favorite:
            out.append(Protection("favorite", uid, name))
    for r in requests:
        p = request_protection(r, entity, agg, users, answered_no, admin_released)
        if p:
            out.append(p)
    for c in claims:
        p = claim_protection(c, entity, agg)
        if p:
            out.append(p)
    return out


# ── the candidate rule ───────────────────────────────────────────────────────────────────


@dataclass
class Verdict:
    qualifies: bool
    reasons: list[str] = field(default_factory=list)  # why it is a candidate
    blockers: list[str] = field(default_factory=list)  # why it is not
    newest: datetime | None = None


def candidate(
    entity: Entity,
    agg: Agg,
    prots: list[Protection],
    users: dict[str, User],
    now: datetime,
    months: int,
) -> Verdict:
    """A managed, linked entity is a candidate iff its newest file is older than `months`, nothing
    protects it, and someone disliked it or nobody played it within `months`. (Snoozed, exempt
    and already-approved titles are filtered by the caller, from the state.)"""
    cutoff = months_before(now, months)
    newest = entity.newest_file() or agg.newest_date_created
    v = Verdict(False, newest=newest)
    if newest is None:
        v.blockers.append("age unknown")
    elif newest > cutoff:
        v.blockers.append(f"newest file added {iso(newest)[:10]}")
    for p in prots:
        v.blockers.append(f"{p.kind}:{p.user_name or p.user_id or ''}".rstrip(":"))
    dislikers = sorted(users[u].name if u in users else u for u, ua in agg.users.items() if ua.disliked)
    if dislikers:
        v.reasons.append("disliked:" + ",".join(dislikers))
    if agg.last_played is None:
        v.reasons.append("never_played")
    elif agg.last_played < cutoff:
        v.reasons.append("not_played_since:" + iso(agg.last_played)[:10])
    v.qualifies = not v.blockers and bool(v.reasons)
    return v


# ── fingerprint (R6) ─────────────────────────────────────────────────────────────────────


def fingerprint(entity: Entity, stats: dict[str, Stat], agg: Agg) -> dict:
    """What the owner approved: the arr files (id, device, inode, size, date added), and every
    play mark (per user and item: play count, last played, position, played)."""
    files = []
    for f in sorted(entity.files, key=lambda f: f.id):
        st = stats.get(f.path or "")
        files.append([f.id, st.dev if st else None, st.ino if st else None, f.size, iso(f.date_added)])
    marks = sorted((uid, *m) for uid, ua in agg.users.items() for m in ua.marks)
    return {
        "files": files,
        "max_last_played": iso(agg.last_played),
        "plays": hashlib.sha256(json.dumps(marks, default=str).encode()).hexdigest(),
    }


def fingerprint_changes(old: dict, new: dict) -> list[str]:
    out = []
    if old.get("files") != new.get("files"):
        out.append("files changed (upgrade, new or removed episodes)")
    if old.get("max_last_played") != new.get("max_last_played"):
        out.append(f"played after approval (last play {new.get('max_last_played')})")
    elif old.get("plays") != new.get("plays"):
        out.append("playback state changed after approval")
    return out


@dataclass
class Recheck:
    cancel: list[str] = field(default_factory=list)
    hold: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.cancel and not self.hold


def recheck(
    entity: Entity,
    agg: Agg,
    prots: list[Protection],
    requests: list[Request],
    approved_at: datetime,
    approved_fp: dict,
    current_fp: dict,
    playing_now: list[str],
    now: datetime,
    months: int,
) -> Recheck:
    """R6: the daily check and the check right before deletion. Cancel on any protection, any new
    request since approval, any playback since approval, a changed fingerprint, or a title that
    no longer passes the age rule. Hold (try again tomorrow) while someone is playing it."""
    r = Recheck()
    for p in prots:
        r.cancel.append(f"protected: {p.kind} {p.user_name or p.user_id or ''}".strip())
    for q in requests:
        if q.status in (1, 2, 5) and q.created_at and q.created_at > approved_at:
            r.cancel.append(f"new request #{q.id} by {q.requester_name or q.requester_id}")
    r.cancel += fingerprint_changes(approved_fp, current_fp)
    newest = entity.newest_file() or agg.newest_date_created
    if newest is None or newest > months_before(now, months):
        r.cancel.append("no longer passes the age rule")
    if playing_now:
        r.hold.append("playing right now: " + ", ".join(playing_now))
    return r


# ── requester prompts ───────────────────────────────────────────────────────────────────


def prompt_due(requested_at: datetime | None, available_at: datetime | None, last_yes: datetime | None,
               now: datetime, months: int) -> bool:
    """The "still want it?" prompt: `months` after the request was made and the media became
    available, whichever is later, and again `months` after each "yes". (Seerr's mediaAddedAt is
    when the media first appeared, which for a title requested again later can be years before
    the request: a request from last week is never asked about.)"""
    dates = [d for d in (requested_at, available_at) if d is not None]
    base = last_yes or (max(dates) if dates else None)
    if base is None:
        return False
    return months_after(base, months) <= now


def seed_guard(seeding_time: int, ratio: float, min_seed_days: float, min_ratio: float) -> bool:
    return seeding_time >= min_seed_days * 86400 or ratio >= min_ratio


def days_left(approved_at: datetime, grace_days: int, now: datetime) -> int:
    left = approved_at + timedelta(days=grace_days) - now
    return max(0, -(-int(left.total_seconds()) // 86400))
