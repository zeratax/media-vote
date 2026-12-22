"""Local safety pieces: the root notify drain (finding 9), the job lock (finding 20), the state
layout and the database modes (finding 3)."""

import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from media_vote import cli, db, statedir
from media_vote import config as config_mod
from media_vote.notify import MAX_FILE, MAX_MESSAGE, MAX_TITLE, OutboxNotifier, UnsafeDir, drain
from media_vote.statedir import UnsafeStateDir, ensure

ME = os.getuid()


@pytest.fixture
def boxes(tmp_path):
    out, failed = tmp_path / "outbox", tmp_path / "outbox-failed"
    out.mkdir()
    failed.mkdir()
    log = tmp_path / "sent.jsonl"
    # The "command": appends its argv (title, message) to a file.
    script = tmp_path / "cmd.py"
    script.write_text("import json, sys\nopen(sys.argv[1], 'a').write(json.dumps(sys.argv[2:]) + '\\n')\n")
    return out, failed, [sys.executable, str(script), str(log)], log


def sent(log: Path) -> list:
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def test_outbox_roundtrip_through_jobs_only_staging(tmp_path, boxes):
    out, failed, cmd, log = boxes
    n = OutboxNotifier(tmp_path)
    n.send("Hello", "x" * (MAX_MESSAGE + 500))
    assert list((tmp_path / "jobs" / "outbox-tmp").iterdir()) == []
    assert drain(out, cmd, failed, ME) == 1
    [(title, message)] = sent(log)
    assert title == "Hello" and len(message) == MAX_MESSAGE
    assert list(out.iterdir()) == [] and list(failed.iterdir()) == []


def test_drain_refuses_symlinked_or_foreign_directories(tmp_path, boxes):
    out, failed, cmd, log = boxes
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "1-0000abcd.json").write_text(json.dumps({"title": "t", "message": "m"}))
    link = tmp_path / "linked-outbox"
    link.symlink_to(real)
    with pytest.raises(OSError):
        drain(link, cmd, failed, ME)
    with pytest.raises(OSError):
        drain(out, cmd, link, ME)
    with pytest.raises(UnsafeDir):
        drain(out, cmd, failed, ME + 1)  # not owned by the jobs user
    plain = tmp_path / "file"
    plain.write_text("")
    with pytest.raises(OSError):
        drain(plain, cmd, failed, ME)
    assert sent(log) == [] and (real / "1-0000abcd.json").exists()


def test_drain_moves_anything_odd_to_failed_and_sends_plain_argv(tmp_path, boxes):
    out, failed, cmd, log = boxes
    good = {"title": "T; rm -rf / $(id)", "message": "line1\n`id`"}
    (out / "1-0000abcd.json").write_text(json.dumps(good))
    (out / "2-0000abcd.json").write_text(json.dumps({"title": "t" * 1000, "message": "m"}))
    (out / "evil.json").write_text(json.dumps(good))  # not a name the jobs write
    (out / "3-0000abcd.json").write_text("x" * (MAX_FILE + 1))  # too big
    (out / "4-0000abcd.json").write_text("not json")
    (out / "5-0000abcd.json").symlink_to(tmp_path / "secret")
    (tmp_path / "secret").write_text(json.dumps(good))
    (out / "6-0000abcd.json").mkdir()
    assert drain(out, cmd, failed, ME) == 2
    got = sent(log)
    assert got[0] == [good["title"], good["message"]]  # verbatim, as argv, no shell
    assert got[1] == ["t" * MAX_TITLE, "m"]
    assert sorted(p.name for p in failed.iterdir()) == ["3-0000abcd.json", "4-0000abcd.json", "5-0000abcd.json",
                                                         "6-0000abcd.json", "evil.json"]
    assert list(out.iterdir()) == []
    assert (tmp_path / "secret").read_text() == json.dumps(good)  # the link target was never touched


def test_failed_command_keeps_the_message(tmp_path, boxes):
    out, failed, _, _ = boxes
    (out / "1-0000abcd.json").write_text(json.dumps({"title": "t", "message": "m"}))
    assert drain(out, [sys.executable, "-c", "raise SystemExit(3)"], failed, ME) == 0
    assert [p.name for p in failed.iterdir()] == ["1-0000abcd.json"]


def _cfg(tmp_path) -> config_mod.Config:
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"state_dir": str(tmp_path / "state"), "library_root": str(tmp_path)}))
    return config_mod.load(p, env={})


def test_job_lock_lets_only_one_job_run(tmp_path):
    cfg = _cfg(tmp_path)
    with cli.job_lock(cfg, wait=False):
        with pytest.raises(cli.Busy):
            with cli.job_lock(cfg, wait=False):
                pass
        assert oct(stat.S_IMODE(os.stat(cfg.lock_path).st_mode)) == "0o600"
    with cli.job_lock(cfg, wait=False):  # free again
        pass


def test_job_lock_waits_for_the_running_job(tmp_path):
    cfg = _cfg(tmp_path)
    order = []

    def second():
        with cli.job_lock(cfg, wait=True, timeout=30):
            order.append("second")

    with cli.job_lock(cfg, wait=False):
        t = threading.Thread(target=second)
        t.start()
        time.sleep(0.5)
        order.append("first done")
    t.join(10)
    assert order == ["first done", "second"]


def test_busy_sync_exits_cleanly_with_a_message(tmp_path, capsys, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("MEDIA_VOTE_CONFIG", str(tmp_path / "config.json"))
    with cli.job_lock(cfg, wait=False):
        assert cli.main(["sync"]) == 0
        assert cli.main(["plan", "movie:radarr:1"]) == 75
    assert "another media-vote job is running" in capsys.readouterr().err


def test_database_files_are_group_writable_and_symlinks_refused(tmp_path):
    d = tmp_path / "db"
    con = db.connect(d / "media-vote.db")
    con.execute("INSERT INTO meta(k, v) VALUES ('x', 'y')")
    for f in ("media-vote.db", "media-vote.db-wal", "media-vote.db-shm"):
        assert stat.S_IMODE(os.stat(d / f).st_mode) == 0o660, f
    con.close()
    other = tmp_path / "other"
    other.mkdir()
    (other / "x.db").symlink_to(tmp_path / "target.db")
    with pytest.raises(db.StateError):
        db.connect(other / "x.db")
    (other / "y.db-wal").symlink_to(tmp_path / "target-wal")
    with pytest.raises(db.StateError):
        db.connect(other / "y.db")
    assert not (tmp_path / "target.db").exists() and not (tmp_path / "target-wal").exists()


_PROBE = """
import fcntl, os, struct, sys
fd = os.open(sys.argv[1], os.O_RDWR)
req = struct.pack("hhqqi4x", fcntl.F_WRLCK, os.SEEK_SET, int(sys.argv[2]), 1, 0)
print(struct.unpack("hhqqi", fcntl.fcntl(fd, fcntl.F_GETLK, req)[:28])[0] != fcntl.F_UNLCK)
"""


def test_second_connection_keeps_sqlites_locks(tmp_path):
    """db.connect must not open(2)+close(2) a database file that this process already has open:
    the close drops every POSIX lock the process holds on it, SQLite's own included. Seen on the
    NAS 2026-12-22: the jobs lost the -shm dead-man-switch lock (byte 128), another process
    reinitialised the -shm, and the jobs died with SIGBUS in walFindFrame."""
    import subprocess

    def shm_locked() -> bool:
        out = subprocess.run([sys.executable, "-c", _PROBE, str(tmp_path / "m.db-shm"), "128"],
                             capture_output=True, text=True, check=True).stdout.strip()
        return out == "True"

    first = db.connect(tmp_path / "m.db")
    first.execute("INSERT INTO meta(k, v) VALUES ('x', 'y')")
    assert shm_locked()  # the probe sees SQLite's shared lock from this process
    second = db.connect(tmp_path / "m.db")  # what every web request / thread does
    second.execute("SELECT * FROM meta").fetchall()
    assert shm_locked()
    second.close()
    first.close()


# ── the state layout (finding 3)─────────────────────────────────────────────────────────────

GID = os.getgid()


@pytest.fixture(autouse=True)
def special_bits(tmp_path, monkeypatch):
    """The Nix build sandbox refuses setgid/sticky mode bits (seccomp). There the layout tests
    run with those bits stripped; everything else they check is the same."""
    probe = tmp_path / "probe"
    probe.mkdir()
    try:
        probe.chmod(0o3770)
        allowed = stat.S_IMODE(probe.stat().st_mode) == 0o3770
    except PermissionError:
        allowed = False
    probe.rmdir()
    if not allowed:
        monkeypatch.setattr(statedir, "LAYOUT", [(n, m & 0o777, g) for n, m, g in statedir.LAYOUT])
    return allowed


def modes(state: Path) -> dict:
    return {p.name: oct(stat.S_IMODE(os.lstat(p).st_mode)) for p in [state, *sorted(state.iterdir())]}


def test_state_layout_is_created_with_exact_modes(tmp_path, special_bits):
    state = tmp_path / "srv" / "state"
    ensure(state, ME, GID, GID)
    sg, sticky = (0o2000, 0o1000) if special_bits else (0, 0)
    assert modes(state) == {"state": "0o750", "backup": "0o700", "db": oct(0o770 | sg | sticky), "jobs": "0o700",
                            "outbox": oct(0o770 | sg), "outbox-failed": oct(0o770 | sg)}
    # wrong modes are fixed; files inside are never touched
    (state / "db").chmod(0o777)
    f = state / "db" / "media-vote.db"
    f.write_text("x")
    f.chmod(0o600)
    ensure(state, ME, GID, GID)
    assert modes(state)["db"] == oct(0o770 | sg | sticky) and oct(stat.S_IMODE(f.stat().st_mode)) == "0o600"


@pytest.mark.parametrize("name", ["db", "outbox", "jobs"])
def test_state_layout_refuses_a_symlinked_subdirectory(tmp_path, name):
    state = tmp_path / "state"
    ensure(state, ME, GID, GID)
    target = tmp_path / "victim"
    target.mkdir(mode=0o700)
    (state / name).rename(tmp_path / "moved")
    (state / name).symlink_to(target)
    with pytest.raises(UnsafeStateDir):
        ensure(state, ME, GID, GID)
    assert oct(stat.S_IMODE(target.stat().st_mode)) == "0o700"


def test_state_layout_refuses_a_file_or_a_symlinked_state_dir(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "jobs").write_text("not a dir")
    with pytest.raises(UnsafeStateDir):
        ensure(state, ME, GID, GID)
    link = tmp_path / "link"
    link.symlink_to(state)
    with pytest.raises(UnsafeStateDir):
        ensure(link, ME, GID, GID)
