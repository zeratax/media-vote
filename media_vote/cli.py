"""`media-vote <command>`: candidates | daily | sync | nudge | plan <key> | status | serve |
backup-db | notify-drain | setup-state | report."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import shlex
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from . import config as config_mod
from . import db


def _notifier(cfg):
    from .notify import LogNotifier, OutboxNotifier

    return OutboxNotifier(cfg.state_dir) if cfg.notify_outbox else LogNotifier()


class Busy(Exception):
    pass


@contextlib.contextmanager
def job_lock(cfg, wait: bool, timeout: float = 4 * 3600):
    """One media-vote job at a time (candidates, daily, sync, nudge, plan): an exclusive flock on
    <state>/jobs/lock, a directory only the jobs user can write. `wait` blocks (up to `timeout`),
    otherwise Busy is raised at once."""
    cfg.jobs_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(cfg.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not wait or time.monotonic() > deadline:
                    raise Busy("another media-vote job is running") from None
                time.sleep(2)
        yield
    finally:
        os.close(fd)


def _run(cfg, job: str, fn) -> int:
    con = db.connect(cfg.db_path)
    run = db.job_start(con, job)
    try:
        summary = fn(con)
    except Exception as exc:
        db.job_end(con, run, False, error=f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
        return 1
    db.job_end(con, run, True, summary)
    print(json.dumps(summary, indent=1, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="media-vote")
    ap.add_argument("--config", help="JSON config (default: $MEDIA_VOTE_CONFIG)")
    ap.add_argument("--state-dir", help="override the state directory")
    ap.add_argument("--dry-run", action="store_true", help="force dry run (never sends a destructive call)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("candidates", help="weekly: snapshot, candidates, push the owner")
    sub.add_parser("daily", help="re-check Leaving soon, delete past grace, retry torrents, prune sessions")
    sub.add_parser("sync", help="apply queued actions: plans, collection, notifications, nudges")
    sub.add_parser("nudge", help="send due Jellyfin pop-ups (needs nudge enabled)")
    p = sub.add_parser("plan", help="what the engine would do for one title now (dry run)")
    p.add_argument("key")
    sub.add_parser("status")
    sub.add_parser("serve", help="the web app")
    sub.add_parser("backup-db", help="consistent copy of the database to <state>/backup/")
    r = sub.add_parser("report", help="candidate summary from the database")
    r.add_argument("--top", type=int, default=15)
    d = sub.add_parser("notify-drain", help="(notify unit) send the outbox through a command")
    d.add_argument("--command", required=True, help="shell-quoted command; title and message are appended")
    d.add_argument("--owner", required=True, help="the jobs user: must own the outbox directories and files")
    st = sub.add_parser("setup-state", help="(setup unit, root) create the state directory layout")
    st.add_argument("--user", required=True)
    st.add_argument("--group", required=True)
    st.add_argument("--notify-group", required=True)
    args = ap.parse_args(argv)

    if args.cmd == "setup-state":
        import grp
        import pwd

        from .statedir import ensure

        if not args.state_dir:
            ap.error("setup-state needs --state-dir")
        changed = ensure(Path(args.state_dir), pwd.getpwnam(args.user).pw_uid, grp.getgrnam(args.group).gr_gid,
                         grp.getgrnam(args.notify_group).gr_gid)
        print("created: " + (", ".join(changed) or "nothing"))
        return 0

    cfg = config_mod.load(args.config)
    if args.state_dir:
        cfg.state_dir = Path(args.state_dir)
    if args.dry_run:
        cfg.dry_run = True
    now = datetime.now(timezone.utc)

    if args.cmd == "notify-drain":
        from .notify import drain

        import pwd

        owner = pwd.getpwnam(args.owner).pw_uid
        n = drain(cfg.outbox, shlex.split(args.command), cfg.state_dir / "outbox-failed", owner)
        print(f"sent {n}")
        return 0
    if args.cmd == "serve":
        from .web import serve

        serve(cfg)
        return 0
    if args.cmd == "status":
        from .jobs import status

        print(json.dumps(status(cfg, db.connect(cfg.db_path)), indent=1, default=str))
        return 0
    if args.cmd == "report":
        from .jobs import candidate_report

        print(json.dumps(candidate_report(db.connect(cfg.db_path), args.top), indent=1, default=str))
        return 0
    if args.cmd == "backup-db":
        con = db.connect(cfg.db_path)
        dest = cfg.state_dir / "backup" / "media-vote.db"
        db.backup(con, dest)
        print(f"backup written: {dest}")
        return 0

    from . import jobs
    from .snapshot import build_sources

    notifier = _notifier(cfg)
    # Radarr/Sonarr/Seerr/qBittorrent may only write in `daily` with dry run off. Everything else
    # gets read-only clients, so not even a bug can delete from a plan or a candidates run.
    write = args.cmd == "daily" and not cfg.dry_run
    jf_write = args.cmd in ("daily", "sync", "nudge")
    src = build_sources(cfg, write=write, jellyfin_write=jf_write)
    # The weekly and daily runs wait for each other; sync (every few minutes), nudge and plan
    # give way at once, with exit code 0 for sync/nudge (the next timer run catches up) and 75
    # (EX_TEMPFAIL) for an interactive plan.
    wait = args.cmd in ("candidates", "daily")
    try:
        with job_lock(cfg, wait):
            if args.cmd == "candidates":
                return _run(cfg, "candidates", lambda con: jobs.candidates(cfg, con, src, notifier, now))
            if args.cmd == "daily":
                return _run(cfg, "daily", lambda con: jobs.daily(cfg, con, src, notifier, now))
            if args.cmd == "sync":
                return _run(cfg, "sync", lambda con: jobs.sync(cfg, con, src, notifier, now))
            if args.cmd == "nudge":
                return _run(cfg, "nudge", lambda con: {"nudged": jobs.nudge(cfg, con, src, now)})
            if args.cmd == "plan":
                from . import engine
                from .snapshot import take

                con = db.connect(cfg.db_path)
                snap = take(cfg, src, now, keys={args.key}, torrents=True)
                plan = engine.build_plan(cfg, snap, src, con, args.key, db.open_approval(con, args.key))
                print(json.dumps(plan.as_dict(), indent=1, default=str))
                return 0
    except Busy as exc:
        print(f"media-vote {args.cmd}: {exc}; not running now", file=sys.stderr)
        return 0 if args.cmd in ("sync", "nudge") else 75
    return 2


if __name__ == "__main__":
    sys.exit(main())
