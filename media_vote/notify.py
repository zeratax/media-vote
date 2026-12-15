"""Owner notifications.

`Notifier` is the interface (a Matrix or e-mail notifier is one more class). The jobs never run
the notification command themselves: they drop a small JSON file into `<state>/outbox/`, and a
separate unit (the NixOS module's `media-vote-notify`, triggered by a path unit) hands each file
to the configured command as `<command> <title> <message>`. So the app's own units need no
privileges for whatever the command does, and a broken command cannot block a deletion run.
Files are staged in the jobs-only `<state>/jobs/outbox-tmp/` and renamed into the outbox, so the
outbox only ever holds complete files; the web cannot write to either directory.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

MAX_FILE = 16 * 1024


class Notifier:
    def send(self, title: str, message: str) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class LogNotifier(Notifier):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, title: str, message: str) -> None:
        self.sent.append((title, message))
        print(f"notify: {title}: {message}", file=sys.stderr, flush=True)


class OutboxNotifier(Notifier):
    def __init__(self, state_dir: Path):
        self.outbox = state_dir / "outbox"
        self.tmp = state_dir / "jobs" / "outbox-tmp"  # jobs-only staging, same filesystem

    def send(self, title: str, message: str) -> None:
        print(f"notify: {title}: {message}", file=sys.stderr, flush=True)
        self.outbox.mkdir(exist_ok=True)
        self.tmp.mkdir(parents=True, exist_ok=True)
        name = f"{time.time_ns()}-{uuid.uuid4().hex[:8]}.json"
        body = json.dumps({"title": title[:MAX_TITLE], "message": message[:MAX_MESSAGE]}).encode()
        fd = os.open(self.tmp / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
        try:
            os.write(fd, body)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(self.tmp / name, self.outbox / name)


MAX_TITLE = 200
MAX_MESSAGE = 3000
NAME_OK = re.compile(r"^[0-9]+-[0-9a-f]{8}\.json$")


class UnsafeDir(Exception):
    pass


def _open_dir(path: Path, owner: int) -> int:
    """Open a directory without following a symlink at its last component, and check it is a
    real directory owned by `owner` (the jobs user)."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != owner:
        os.close(fd)
        raise UnsafeDir(f"{path}: not a directory owned by uid {owner}")
    return fd


def drain(outbox: Path, command: list[str], failed: Path, owner: int) -> int:
    """Send every file in the outbox through `command`, oldest first. Run by the notify unit (as
    root): both directories are opened with O_NOFOLLOW and must be real directories owned by the
    jobs user; every file is opened relative to the directory fd with O_NOFOLLOW, must be a
    regular file owned by the jobs user with a plain name, at most 16 KiB, and its title and
    message are cut to size. The command gets them as two argv entries (no shell). A file that
    fails any check, or whose send fails, is moved to `failed`."""
    sent = 0
    dfd = _open_dir(outbox, owner)
    try:
        ffd = _open_dir(failed, owner)
    except BaseException:
        os.close(dfd)
        raise
    try:
        for name in sorted(os.listdir(dfd)):
            if not NAME_OK.match(name):
                _discard(dfd, ffd, name)
                continue
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
            except OSError:
                _discard(dfd, ffd, name)
                continue
            try:
                st = os.fstat(fd)
                ok = stat.S_ISREG(st.st_mode) and st.st_size <= MAX_FILE and st.st_uid == owner
                data = os.read(fd, MAX_FILE + 1) if ok else b""
            finally:
                os.close(fd)
            try:
                msg = json.loads(data) if ok else None
                title, message = str(msg["title"])[:MAX_TITLE], str(msg["message"])[:MAX_MESSAGE]
            except (ValueError, KeyError, TypeError):
                _discard(dfd, ffd, name)
                continue
            try:
                r = subprocess.run([*command, title, message], timeout=60, check=False, stdin=subprocess.DEVNULL)
                good = r.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                good = False
            if good:
                os.unlink(name, dir_fd=dfd)
                sent += 1
            else:
                _discard(dfd, ffd, name)
    finally:
        os.close(dfd)
        os.close(ffd)
    return sent


def _discard(dfd: int, ffd: int, name: str) -> None:
    try:
        os.rename(name, name, src_dir_fd=dfd, dst_dir_fd=ffd)
    except OSError:
        try:
            os.unlink(name, dir_fd=dfd)
        except OSError:
            pass
