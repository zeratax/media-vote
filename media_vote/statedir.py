"""Create the state directory layout (run as root by the NixOS module's media-vote-setup unit).

    <state>                0750 user:group        the web may enter, not write
    <state>/db             3770 user:group        SQLite + -wal/-shm; sticky: neither user can
                                                  replace the other's files
    <state>/jobs           0700 user:group        manifest, job lock, outbox staging
    <state>/backup         0700 user:group        database backups
    <state>/outbox         2770 user:notify_group queued notifications (jobs + the notify unit)
    <state>/outbox-failed  2770 user:notify_group

Only directories, never a file inside them. Everything below <state> belongs to the jobs user, so
each directory is created and opened relative to the parent's fd with O_NOFOLLOW and changed
through its own fd (fchown/fchmod): a symlink or anything that is not a directory is refused, and
no path is resolved twice. <state> itself and its parents are the administrator's.

stdlib only, no app imports: root runs as little code as possible.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

# (name, mode, which group: "group" or "notify")
LAYOUT = [
    ("db", 0o3770, "group"),
    ("jobs", 0o700, "group"),
    ("backup", 0o700, "group"),
    ("outbox", 0o2770, "notify"),
    ("outbox-failed", 0o2770, "notify"),
]
TOP_MODE = 0o750
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class UnsafeStateDir(Exception):
    pass


def _fix(fd: int, what: str, uid: int, gid: int, mode: int) -> None:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        raise UnsafeStateDir(f"{what}: not a directory")
    if (st.st_uid, st.st_gid) != (uid, gid):
        os.fchown(fd, uid, gid)
    if stat.S_IMODE(os.fstat(fd).st_mode) != mode:
        os.fchmod(fd, mode)


def _open_dir(name: str | Path, what: str, dir_fd: int | None = None) -> int:
    try:
        return os.open(name, _DIR, dir_fd=dir_fd)
    except OSError as exc:
        raise UnsafeStateDir(f"{what}: {exc.strerror} (a symlink or not a directory is refused)") from exc


def ensure(state_dir: Path, uid: int, gid: int, notify_gid: int) -> list[str]:
    """Create/fix the layout. Returns what was changed (for the journal)."""
    state_dir = Path(state_dir)
    if not state_dir.is_absolute():
        raise UnsafeStateDir(f"{state_dir}: not an absolute path")
    changed: list[str] = []
    state_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(state_dir, 0o700)
        changed.append(str(state_dir))
    except FileExistsError:
        pass
    top = _open_dir(state_dir, str(state_dir))
    try:
        _fix(top, str(state_dir), uid, gid, TOP_MODE)
        for name, mode, which in LAYOUT:
            what = f"{state_dir}/{name}"
            try:
                os.mkdir(name, 0o700, dir_fd=top)
                changed.append(what)
            except FileExistsError:
                pass
            fd = _open_dir(name, what, dir_fd=top)
            try:
                _fix(fd, what, uid, notify_gid if which == "notify" else gid, mode)
            finally:
                os.close(fd)
    finally:
        os.close(top)
    return changed
