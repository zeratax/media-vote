"""SQLite state (WAL, foreign keys). Shared by the web unit and the jobs, which run as two users in
one group: the database is group read/write (0660), nothing else can read it.

Per-title state machine (R7), keyed by the arr entity (`movie:radarr:<id>` / `series:sonarr:<id>`):

    candidate -> approved -> deleting -> deleted | held | cancelled
    candidate -> withdrawn (stopped qualifying; may come back) | snoozed (until a date) | exempt
    held -> deleting | cancelled          cancelled / withdrawn / snoozed -> candidate (qualifies again)

`transition()` is the only writer of `titles.state` and refuses any other move. Approvals are
single-use rows (a partial unique index allows one open approval per title); deleting consumes it.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 1

ALLOWED = {
    "candidate": {None, "withdrawn", "snoozed", "cancelled"},
    "withdrawn": {"candidate", "snoozed", "exempt", "deleted", "cancelled"},
    "approved": {"candidate"},
    "snoozed": {"candidate"},
    "exempt": {"candidate", "withdrawn", "snoozed", "cancelled"},
    "deleting": {"approved", "held"},
    "deleted": {"deleting"},
    "held": {"approved", "deleting", "held"},
    "cancelled": {"approved", "deleting", "held"},
}
ACTIVE = ("approved", "deleting", "held")  # "Leaving soon"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS titles(
  key TEXT PRIMARY KEY, kind TEXT NOT NULL, service TEXT NOT NULL, arr_id INTEGER NOT NULL,
  tmdb INTEGER, tvdb INTEGER, imdb TEXT, title TEXT NOT NULL, year INTEGER, library TEXT,
  state TEXT NOT NULL, state_at TEXT NOT NULL, reason TEXT, snooze_until TEXT,
  dry_run INTEGER NOT NULL DEFAULT 0, card TEXT, first_seen TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS titles_state ON titles(state);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, key TEXT, at TEXT NOT NULL, actor TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS events_key ON events(key);
CREATE TABLE IF NOT EXISTS approvals(
  id INTEGER PRIMARY KEY, key TEXT NOT NULL REFERENCES titles(key),
  approved_by_id TEXT NOT NULL, approved_by TEXT NOT NULL, approved_at TEXT NOT NULL,
  grace_end TEXT NOT NULL, fingerprint TEXT NOT NULL, dry_run INTEGER NOT NULL DEFAULT 1,
  used_at TEXT, outcome TEXT, held_since TEXT, held_notified INTEGER NOT NULL DEFAULT 0,
  needs_release INTEGER NOT NULL DEFAULT 0, announced INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS approvals_one_open ON approvals(key) WHERE used_at IS NULL;
CREATE TABLE IF NOT EXISTS deletions(
  id INTEGER PRIMARY KEY, key TEXT NOT NULL REFERENCES titles(key), approval_id INTEGER REFERENCES approvals(id),
  started_at TEXT NOT NULL, finished_at TEXT, dry_run INTEGER NOT NULL, steps TEXT NOT NULL DEFAULT '[]',
  manifest TEXT, outcome TEXT);
CREATE TABLE IF NOT EXISTS plans(key TEXT PRIMARY KEY, computed_at TEXT NOT NULL, plan TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS claims(
  id INTEGER PRIMARY KEY, key TEXT NOT NULL, user_id TEXT NOT NULL, user_name TEXT NOT NULL,
  created_at TEXT NOT NULL, likes_before TEXT, rated_at TEXT, released_at TEXT, release_reason TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS claims_one_open ON claims(key, user_id) WHERE released_at IS NULL;
CREATE TABLE IF NOT EXISTS answers(
  id INTEGER PRIMARY KEY, req_ident TEXT, request_id INTEGER, claim_id INTEGER, key TEXT, user_id TEXT NOT NULL,
  answer TEXT NOT NULL CHECK(answer IN ('yes','no')), at TEXT NOT NULL,
  CHECK((req_ident IS NULL) != (claim_id IS NULL)));
-- "Later" on a "still want it?" prompt: hidden for this user until `until`. ident is "req:<req_ident>"
-- or "claim:<id>". Not an answer: it releases nothing and protects nothing.
CREATE TABLE IF NOT EXISTS prompt_later(
  user_id TEXT NOT NULL, ident TEXT NOT NULL, until TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY(user_id, ident));
CREATE TABLE IF NOT EXISTS releases(
  req_ident TEXT PRIMARY KEY, request_id INTEGER, by_id TEXT NOT NULL, by_name TEXT NOT NULL, at TEXT NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS skips(user_id TEXT NOT NULL, item_id TEXT NOT NULL, at TEXT NOT NULL,
  PRIMARY KEY(user_id, item_id));
CREATE TABLE IF NOT EXISTS sessions(
  id_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, user_name TEXT NOT NULL, is_admin INTEGER NOT NULL,
  token_enc TEXT NOT NULL, device_id TEXT NOT NULL, csrf TEXT NOT NULL, created_at REAL NOT NULL,
  last_seen REAL NOT NULL, expires_at REAL NOT NULL, privileged INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS rating_queue(
  id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, item_id TEXT NOT NULL,
  value TEXT NOT NULL CHECK(value IN ('like','dislike','clear')), created_at TEXT NOT NULL,
  done_at TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS privileged_signins(user_id TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS expired_devices(device_id TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pending_logins(
  id_hash TEXT PRIMARY KEY, secret_enc TEXT NOT NULL, code TEXT NOT NULL, device_id TEXT NOT NULL,
  created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS throttle(bucket TEXT NOT NULL, k TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS throttle_k ON throttle(bucket, k, at);
CREATE TABLE IF NOT EXISTS queue(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, key TEXT, payload TEXT, created_at TEXT NOT NULL,
  done_at TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS torrent_queue(
  id INTEGER PRIMARY KEY, key TEXT NOT NULL, deletion_id INTEGER, hashes TEXT NOT NULL, names TEXT NOT NULL,
  own_links TEXT NOT NULL, reason TEXT, queued_at TEXT NOT NULL, last_try TEXT, notified INTEGER NOT NULL DEFAULT 0,
  done_at TEXT, outcome TEXT);
CREATE TABLE IF NOT EXISTS nudges(id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT, at TEXT NOT NULL, text TEXT);
CREATE TABLE IF NOT EXISTS job_runs(
  id INTEGER PRIMARY KEY, job TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, ok INTEGER,
  summary TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS user_state(user_id TEXT PRIMARY KEY, user_name TEXT, data TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS snapshot(name TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at TEXT NOT NULL);
"""


class StateError(Exception):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ts(d: datetime | None = None) -> str:
    return (d or utcnow()).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def from_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def connect(path: Path | str) -> sqlite3.Connection:
    """Open (or create) the database, 0660 so both users of the shared, sticky `db/` directory
    can use it. Symlinks are refused for the database and its -wal/-shm files (checked here, and
    SQLite opens them with O_NOFOLLOW): neither user may redirect the other's writes."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for f in _db_files(path):
        if f.is_symlink():
            raise StateError(f"{f} is a symlink: refusing to open the database")
    # Never open(2) a database file here, not even to chmod it: closing any descriptor of a file
    # drops every POSIX lock this process holds on it, SQLite's included (another connection in
    # this process, e.g. a web thread). Another process can then take the -shm for unused and
    # reinitialise it under the first: SIGBUS in walFindFrame, or a corrupt WAL. SQLite creates
    # the file; _group_rw works by path.
    uri = "file:" + urllib.parse.quote(str(path)) + "?nofollow=1"
    con = sqlite3.connect(uri, timeout=30, isolation_level=None, uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=30000")
    con.executescript(SCHEMA)
    con.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('schema', ?)", (str(SCHEMA_VERSION),))
    # SQLite gives -wal/-shm the main file's mode; this fixes what was created before that was 0660.
    for f in _db_files(path):
        _group_rw(f)
    return con


def _db_files(path: Path) -> list[Path]:
    return [path, Path(f"{path}-wal"), Path(f"{path}-shm")]


def _group_rw(path: Path) -> None:
    """chmod 0660 a database file this process's user owns (never one of the other user's, never
    through a symlink). By path, never through a descriptor (see connect). lstat proves the file
    is ours and regular; in the sticky `db/` directory only its owner (or root) can replace it
    before the chmod, so the chmod reaches the same file."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) != 0o660:
        os.chmod(path, 0o660)


@contextmanager
def tx(con: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT: one writer at a time, all or nothing."""
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def event(con: sqlite3.Connection, key: str | None, actor: str, kind: str, detail: Any = None, at: datetime | None = None) -> None:
    con.execute("INSERT INTO events(key, at, actor, kind, detail) VALUES (?,?,?,?,?)",
                (key, ts(at), actor, kind, json.dumps(detail, default=str) if detail is not None else None))


def title(con: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM titles WHERE key=?", (key,)).fetchone()


def state(con: sqlite3.Connection, key: str) -> str | None:
    r = title(con, key)
    return r["state"] if r else None


def upsert_title(con: sqlite3.Connection, meta: dict, card: dict | None, now: datetime) -> None:
    """Insert or refresh a title's descriptive fields (never its state)."""
    con.execute(
        """INSERT INTO titles(key, kind, service, arr_id, tmdb, tvdb, imdb, title, year, library, state, state_at,
                              card, first_seen, updated_at)
           VALUES (:key,:kind,:service,:arr_id,:tmdb,:tvdb,:imdb,:title,:year,:library,'new',:now,:card,:now,:now)
           ON CONFLICT(key) DO UPDATE SET tmdb=excluded.tmdb, tvdb=excluded.tvdb, imdb=excluded.imdb,
             title=excluded.title, year=excluded.year, library=excluded.library,
             card=COALESCE(excluded.card, titles.card), updated_at=excluded.updated_at""",
        {**meta, "card": json.dumps(card, default=str) if card is not None else None, "now": ts(now)},
    )


def transition(
    con: sqlite3.Connection,
    key: str,
    new: str,
    actor: str,
    reason: str | None = None,
    now: datetime | None = None,
    expect: set[str | None] | None = None,
    **extra: Any,
) -> str | None:
    """Move a title to `new` if the move is allowed (and, with `expect`, only from those states).
    Returns the previous state. Must be called inside a transaction."""
    row = title(con, key)
    if row is None:
        raise StateError(f"{key}: unknown title")
    cur = None if row["state"] == "new" else row["state"]
    allowed = ALLOWED[new] if expect is None else ALLOWED[new] & expect
    if cur not in allowed:
        raise StateError(f"{key}: {cur} -> {new} not allowed")
    sets = {"state": new, "state_at": ts(now), "reason": reason, **extra}
    if new != "snoozed":
        sets.setdefault("snooze_until", None)
    if new != "deleted":
        sets.setdefault("dry_run", 0)
    con.execute(f"UPDATE titles SET {', '.join(f'{k}=?' for k in sets)} WHERE key=?", (*sets.values(), key))
    event(con, key, actor, f"state:{new}", {"from": cur, "reason": reason, **extra}, at=now)
    return cur


def open_approval(con: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM approvals WHERE key=? AND used_at IS NULL", (key,)).fetchone()


def approve(con: sqlite3.Connection, key: str, by_id: str, by_name: str, grace_days: int, now: datetime,
            dry_run: bool = True) -> int:
    """Rule 1: one title, one admin, one click. The fingerprint is the one on the candidate card
    the admin looked at (the jobs computed it). An approval made in dry-run mode stays a dry run
    forever, even if dry run is switched off later."""
    from datetime import timedelta

    with tx(con):
        row = title(con, key)
        if row is None or row["state"] != "candidate":
            raise StateError(f"{key}: not a candidate")
        card = json.loads(row["card"] or "{}")
        fp = card.get("fingerprint")
        if not fp:
            raise StateError(f"{key}: candidate has no fingerprint")
        transition(con, key, "approved", by_name, "approved", now, expect={"candidate"})
        end = now + timedelta(days=grace_days)
        cur = con.execute(
            "INSERT INTO approvals(key, approved_by_id, approved_by, approved_at, grace_end, fingerprint, dry_run)"
            " VALUES (?,?,?,?,?,?,?)",
            (key, by_id, by_name, ts(now), ts(end), json.dumps(fp), 1 if dry_run else 0),
        )
        # The sync job plans it and pushes "approved by ..." (jobs.announce_approvals).
        con.execute("INSERT INTO queue(kind, key, created_at) VALUES ('approved', ?, ?)", (key, ts(now)))
        return int(cur.lastrowid)


def use_approval(con: sqlite3.Connection, approval_id: int, outcome: str, now: datetime) -> None:
    n = con.execute("UPDATE approvals SET used_at=?, outcome=? WHERE id=? AND used_at IS NULL",
                    (ts(now), outcome, approval_id)).rowcount
    if n != 1:
        raise StateError(f"approval {approval_id} already used")


class TooLate(StateError):
    """The engine is deleting the title right now; only the engine itself may still cancel."""


def cancel(con: sqlite3.Connection, key: str, actor: str, reason: str, now: datetime,
           allow_deleting: bool = False) -> bool:
    """Cancel a pending deletion (inside a transaction). False if nothing was pending. A title in
    `deleting` can only be cancelled by the engine (allow_deleting); anyone else gets TooLate."""
    row = title(con, key)
    if row is None or row["state"] not in ACTIVE:
        return False
    if row["state"] == "deleting" and not allow_deleting:
        raise TooLate(f"{key}: being deleted right now")
    transition(con, key, "cancelled", actor, reason, now)
    ap = open_approval(con, key)
    if ap is not None:
        use_approval(con, ap["id"], "cancelled: " + reason, now)
    con.execute("INSERT INTO queue(kind, key, created_at) VALUES ('collection', ?, ?)", (key, ts(now)))
    con.execute("INSERT INTO queue(kind, key, payload, created_at) VALUES ('notify', ?, ?, ?)",
                (key, json.dumps({"title": "Deletion cancelled", "message": f"{row['title']}: {reason} ({actor})"}), ts(now)))
    return True


def resume(con: sqlite3.Connection, key: str, actor: str, now: datetime) -> None:
    """The owner's explicit release of an interrupted deletion (inside a transaction): the next
    daily run may try again, from the start, with every check."""
    n = con.execute("UPDATE approvals SET needs_release=0 WHERE key=? AND used_at IS NULL AND needs_release=1",
                    (key,)).rowcount
    if n != 1:
        raise StateError(f"{key}: nothing to resume")
    event(con, key, actor, "resume", None, now)


def assert_deleting(con: sqlite3.Connection, key: str, approval_id: int) -> None:
    """Right before every destructive step: the title is still `deleting` and its approval is
    still open, checked inside BEGIN IMMEDIATE (no writer can be half-way through a change)."""
    with tx(con):
        st = state(con, key)
        ap = con.execute("SELECT used_at FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if st != "deleting" or ap is None or ap["used_at"] is not None:
            raise StateError(f"{key}: state {st}, approval {'used' if ap and ap['used_at'] else 'gone'}: aborting")


def job_start(con: sqlite3.Connection, job: str) -> int:
    return int(con.execute("INSERT INTO job_runs(job, started_at) VALUES (?, ?)", (job, ts())).lastrowid)


def job_end(con: sqlite3.Connection, run_id: int, ok: bool, summary: Any = None, error: str | None = None) -> None:
    con.execute("UPDATE job_runs SET finished_at=?, ok=?, summary=?, error=? WHERE id=?",
                (ts(), 1 if ok else 0, json.dumps(summary, default=str) if summary is not None else None, error, run_id))


def put_snapshot(con: sqlite3.Connection, name: str, data: Any) -> None:
    con.execute("INSERT INTO snapshot(name, data, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                (name, json.dumps(data, default=str), ts()))


def get_snapshot(con: sqlite3.Connection, name: str, default: Any = None) -> Any:
    r = con.execute("SELECT data FROM snapshot WHERE name=?", (name,)).fetchone()
    return json.loads(r["data"]) if r else default


def backup(con: sqlite3.Connection, dest: Path) -> None:
    """A consistent copy (SQLite's online backup API), 0600, renamed into place."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    if tmp.exists():
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    out = sqlite3.connect(str(tmp))
    try:
        con.backup(out)
    finally:
        out.close()
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
