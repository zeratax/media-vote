"""The jobs and the deletion engine end to end against fake services and a real (temporary)
library with hardlinked torrent files: rule 1 (only approved titles), rule 4 (dry run sends no
destructive call), rule 5 (fresh re-check, any doubt holds), rule 6 (only API deletes), R5-R9."""

import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from fakes import ALICE, BOB, CAROL, env_for, jid, make_world
from media_vote import config as config_mod
from media_vote import db, engine, jobs
from media_vote.http import DataError
from media_vote.notify import LogNotifier
from media_vote.snapshot import build_sources

NOW = datetime(2026, 6, 15, 9, 0, tzinfo=timezone.utc)
OLD = "2025-01-01T00:00:00Z"
H1 = "1" * 40


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(engine, "WAIT_SECONDS", 1)


@pytest.fixture
def berlin(monkeypatch):
    """Dates on badges are local: pin the zone so they don't depend on the machine's. A POSIX rule,
    not "Europe/Berlin": the nix build sandbox has no zoneinfo."""
    monkeypatch.setenv("TZ", "CET-1CEST,M3.5.0,M10.5.0/3")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def world(tmp_path):
    w = make_world(tmp_path)
    (tmp_path / "state").mkdir()
    # 1: never played, hardlinked from a torrent -> candidate
    w.add_movie(1, "Old Film", 2005, "/data/Movies/Old Film (2005)", "old.mkv", OLD, 501, [jid(1)],
                torrent="Old Film", history=[H1.upper()])
    w.add_torrent(H1, "Old Film", ["Old Film/old.mkv"])
    # 2: liked -> protected
    w.add_movie(2, "Liked Film", 2006, "/data/Movies/Liked Film (2006)", "liked.mkv", OLD, 502, [jid(2)])
    w.ud(BOB, jid(2), Likes=True)
    # 3: requested by carol, unwatched -> protected
    w.add_movie(3, "Wished Film", 2007, "/data/Movies/Wished Film (2007)", "wished.mkv", OLD, 503, [jid(3)])
    w.add_request(30, "movie", CAROL, 3, tmdb=503)
    # 4: new file -> too young
    w.add_movie(4, "New Film", 2026, "/data/Movies/New Film (2026)", "new.mkv", "2026-06-01T00:00:00Z", 504, [jid(4)])
    # 5: series, sonarr season numbers, disliked on the series by bob, watched recently
    w.add_series(5, "Some Show", "/data/Shows/Some Show", 605, jid(50),
                 [(1, 501, "s1e1.mkv", jid(51), 1), (1, 502, "s1e2.mkv", jid(52), 1)], OLD)
    w.ud(BOB, jid(50), Likes=False)
    w.ud(BOB, jid(51), Played=True, PlayCount=1, LastPlayedDate="2026-06-10T00:00:00Z")
    yield w
    for s in (w.jf, w.radarr, w.sonarr, w.seerr, w.qbit):
        s.close()


def setup(w, **over):
    path = w.root / "config.json"
    path.write_text(json.dumps(w.config(**over)))
    cfg = config_mod.load(path, env=env_for(w))
    con = db.connect(cfg.db_path)
    return cfg, con


def sources(cfg, cmd="daily"):
    return build_sources(cfg, write=(cmd == "daily" and not cfg.dry_run), jellyfin_write=True)


def destructive(w):
    return [(s.name, r.method, r.path) for s in (w.radarr, w.sonarr, w.seerr, w.qbit) for r in s.writes()]


def test_candidates_find_exactly_the_unprotected_old_titles(world):
    cfg, con = setup(world)
    n = LogNotifier()
    out = jobs.candidates(cfg, con, sources(cfg, "candidates"), n, NOW)
    states = {r["key"]: r["state"] for r in con.execute("SELECT key, state FROM titles")}
    assert states == {"movie:radarr:1": "candidate", "series:sonarr:5": "candidate"}
    assert out["new"] == 2 and "2 new candidates" in n.sent[0][1]
    card = json.loads(db.title(con, "movie:radarr:1")["card"])
    assert card["reasons"] == ["never_played"] and card["freed_now"] == 1000
    assert card["torrent_groups"][0]["hashes"] == [H1] and card["poster"] == jid(1)
    show = json.loads(db.title(con, "series:sonarr:5")["card"])
    assert show["reasons"] == ["disliked:bob"] and show["votes"] == [{"user": "bob", "user_id": BOB, "vote": "dislike"}]
    prot = db.get_snapshot(con, "protected")
    assert [(p["key"], p["kind"]) for p in prot["titles"]] == [("movie:radarr:3", "request")]
    assert destructive(world) == []
    # carol is prompted 6 months after availability
    st = json.loads(con.execute("SELECT data FROM user_state WHERE user_id=?", (CAROL,)).fetchone()["data"])
    assert st["prompts"][0]["request_id"] == 30
    # a second run keeps them, nothing new
    out = jobs.candidates(cfg, con, sources(cfg, "candidates"), n, NOW)
    assert out["new"] == 0 and out["candidates"] == 2


def test_candidate_withdrawn_when_it_stops_qualifying(world):
    cfg, con = setup(world)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    world.ud(CAROL, jid(1), IsFavorite=True)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    row = db.title(con, "movie:radarr:1")
    assert row["state"] == "withdrawn" and "favorite" in row["reason"]
    world.ud(CAROL, jid(1), IsFavorite=False)
    out = jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    assert db.state(con, "movie:radarr:1") == "candidate" and out["new"] == 1


def approve(cfg, con, key="movie:radarr:1"):
    db.approve(con, key, ALICE, "alice", cfg.grace_days, NOW, dry_run=cfg.dry_run)


def test_dry_run_runs_the_whole_engine_but_sends_nothing_destructive(world):
    cfg, con = setup(world)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=1))
    assert out["waiting"] == ["movie:radarr:1"] and db.state(con, "movie:radarr:1") == "approved"
    n = LogNotifier()
    out = jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=15))
    assert out["dry_run"] == ["movie:radarr:1"]
    row = db.title(con, "movie:radarr:1")
    assert row["state"] == "deleted" and row["dry_run"] == 1
    assert destructive(world) == []
    assert world.host("/data/Movies/Old Film (2005)/old.mkv").exists()
    lines = cfg.manifest_path.read_text().splitlines()
    m = json.loads(lines[-1])
    assert m["dry_run"] is True and m["files"][0]["nlink"] == 2 and m["torrents"][0]["action"] == "would remove"
    assert any(a["method"] == "DELETE" and "deleteFiles=true" in a["url"] and "addImportExclusion=true" in a["url"]
               for a in m["would_call"])
    assert all("key" not in a["url"].lower() for a in m["would_call"])
    assert oct(os.stat(cfg.manifest_path).st_mode & 0o777) == "0o600"
    # the approval was used up: nothing happens on the next run
    assert db.open_approval(con, "movie:radarr:1") is None
    jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=16))
    assert len(cfg.manifest_path.read_text().splitlines()) == 1


def test_live_deletion_goes_through_the_apis_only(world):
    world.add_request(31, "movie", BOB, 1, tmdb=501, media_id=777)
    world.ud(BOB, jid(1), Played=True, PlayCount=1, LastPlayedDate="2025-02-01T00:00:00Z")
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg, "candidates"), LogNotifier(), NOW)
    approve(cfg, con)
    n = LogNotifier()
    out = jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=15))
    assert out["deleted"] == ["movie:radarr:1"], out
    assert destructive(world) == [
        ("radarr", "DELETE", "/api/v3/movie/1"),
        ("seerr", "DELETE", "/api/v1/media/777"),
        ("qbit", "POST", "/api/v2/torrents/delete"),
    ] or sorted(destructive(world)) == sorted([
        ("radarr", "DELETE", "/api/v3/movie/1"), ("seerr", "DELETE", "/api/v1/media/777"),
        ("qbit", "POST", "/api/v2/torrents/delete")])
    d = world.radarr.writes()[0]
    assert d.query == {"deleteFiles": ["true"], "addImportExclusion": ["true"]}
    # the library copy is in the recycle bin (renamed, same inode), the torrent's link is gone
    assert (world.lib / ".recycle" / "Old Film (2005)" / "old.mkv").exists()
    assert not world.host("/data/torrents/Old Film/old.mkv").exists()
    m = json.loads(cfg.manifest_path.read_text().splitlines()[-1])
    assert m["dry_run"] is False and m["torrents"][0]["action"] == "removed" and m["arr_status"] == 200
    assert {c["method"] for c in m["calls"]} == {"DELETE", "POST"}
    assert "Restore" in n.sent[-1][1] or "restore" in n.sent[-1][1].lower()
    assert db.title(con, "movie:radarr:1")["state"] == "deleted"
    # order: the arr delete went first, Seerr only after it
    order = [c["url"] for c in m["calls"]]
    assert order.index(next(u for u in order if "/api/v3/movie/1" in u)) < order.index(next(u for u in order if "/media/777" in u))


def test_unapproved_titles_are_never_deleted(world):
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=60))
    assert destructive(world) == []
    with pytest.raises(db.StateError):
        db.approve(con, "movie:radarr:2", ALICE, "alice", 14, NOW)  # not a candidate


def test_like_after_deleting_is_set_cancels_before_the_arr_delete(world, monkeypatch):
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    real = engine.jellyfin_userdata
    seen = {}

    def late_like(jf, users, ids):
        seen["state"] = db.state(con, "movie:radarr:1")
        world.ud(CAROL, jid(1), Likes=True)
        return real(jf, users, ids)

    monkeypatch.setattr(engine, "jellyfin_userdata", late_like)
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert seen["state"] == "deleting"
    assert out["cancelled"] == ["movie:radarr:1"] and destructive(world) == []
    assert "last moment" in db.title(con, "movie:radarr:1")["reason"]


@pytest.mark.parametrize("change", ["claim", "play", "upgrade", "request", "favorite"])
def test_daily_recheck_cancels(world, change):
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    if change == "claim":
        con.execute("INSERT INTO claims(key, user_id, user_name, created_at) VALUES ('movie:radarr:1', ?, 'carol', ?)",
                    (CAROL, db.ts(NOW)))
    elif change == "play":
        world.ud(BOB, jid(1), Played=False, PlaybackPositionTicks=1234, LastPlayedDate="2026-06-16T00:00:00Z")
    elif change == "upgrade":
        world.movies[0]["movieFile"]["size"] = 5000
    elif change == "request":
        world.add_request(40, "movie", BOB, 1, tmdb=501, status=1, created="2026-06-16T00:00:00.000Z")
    elif change == "favorite":
        world.ud(BOB, jid(1), IsFavorite=True)
    n = LogNotifier()
    out = jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=3))
    assert out["cancelled"] == ["movie:radarr:1"], (change, out)
    assert db.open_approval(con, "movie:radarr:1") is None
    assert destructive(world) == []
    # the cancellation reaches the owner through the queue (sync)
    jobs.sync(cfg, con, sources(cfg, "sync"), n, NOW + timedelta(days=3))
    assert any("cancelled" in t.lower() for t, _ in n.sent)


@pytest.mark.parametrize("problem", ["unknown-video", "no-recycle", "forbidden-dir", "missing-file", "playing"])
def test_doubt_holds(world, problem):
    if problem == "forbidden-dir":
        world.add_movie(9, "Odd Film", 2001, "/data/torrents/Odd Film", "odd.mkv", OLD, 509, [jid(9)])
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    key = "movie:radarr:9" if problem == "forbidden-dir" else "movie:radarr:1"
    approve(cfg, con, key)
    if problem == "unknown-video":
        world.file("/data/Movies/Old Film (2005)/old.extended.mkv")
    elif problem == "no-recycle":
        world.recycle["recycleBin"] = ""
    elif problem == "missing-file":
        world.host("/data/Movies/Old Film (2005)/old.mkv").unlink()
    elif problem == "playing":
        world.sessions.append({"Id": "s1", "UserName": "bob", "UserId": BOB, "NowPlayingItem": {"Id": jid(1)}})
    n = LogNotifier()
    out = jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=15))
    if problem == "missing-file":
        # a file that vanished changes the fingerprint too: cancel or hold, never delete
        assert out["held"] + out["cancelled"] == [key]
    else:
        assert out["held"] == [key], out
    assert destructive(world) == []
    held_msgs = [m for t, m in n.sent if t == "Deletion held"]
    if out["held"]:
        assert len(held_msgs) == 1
        # held again tomorrow: no second push
        jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=16))
        assert len([m for t, m in n.sent if t == "Deletion held"]) == 1
        # held for 14 days: cancelled
        out = jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=30))
        assert out["cancelled"] == [key]
    assert destructive(world) == []


def test_interrupted_deleting_is_held_until_the_owner_releases_it(world):
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    with db.tx(con):
        db.transition(con, "movie:radarr:1", "deleting", "engine", "test", NOW)
    # past the grace period: the interrupted title is held, and NOT executed in this run
    n = LogNotifier()
    out = jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=15))
    assert out["held"] == ["movie:radarr:1"] and out["needs_release"] == [] and destructive(world) == []
    assert db.open_approval(con, "movie:radarr:1")["needs_release"] == 1
    assert any("interrupted" in m.lower() for _, m in n.sent)
    # nor in any later run, until the owner releases it on the review page
    out = jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=16))
    assert out["needs_release"] == ["movie:radarr:1"] and destructive(world) == []
    with db.tx(con):
        db.resume(con, "movie:radarr:1", "alice", NOW + timedelta(days=16))
    out = jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=17))
    assert out["deleted"] == ["movie:radarr:1"], out
    assert ("radarr", "DELETE", "/api/v3/movie/1") in destructive(world)


def test_interrupted_and_never_released_is_cancelled_after_14_days(world):
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    with db.tx(con):
        db.transition(con, "movie:radarr:1", "deleting", "engine", "test", NOW)
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=30))
    assert out["cancelled"] == ["movie:radarr:1"] and destructive(world) == []


def test_seeding_guard_queues_torrent_and_retries_daily(world):
    world.torrents[0]["seeding_time"] = 86400
    world.torrents[0]["ratio"] = 0.1
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert db.state(con, "movie:radarr:1") == "deleted"
    assert [w[1:] for w in destructive(world)] == [("DELETE", "/api/v3/movie/1")]
    q = con.execute("SELECT * FROM torrent_queue").fetchall()
    assert len(q) == 1 and q[0]["done_at"] is None
    # still under the guard tomorrow
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=16))
    assert len(world.qbit.writes()) == 0
    # guard passes (the library copy now sits in the recycle bin: same inode, still explained)
    world.torrents[0]["seeding_time"] = 20 * 86400
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=17))
    assert len(world.qbit.writes()) == 1
    assert con.execute("SELECT done_at FROM torrent_queue").fetchone()["done_at"] is not None


def test_sync_computes_the_plan_with_read_only_clients(world):
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    src = build_sources(cfg, write=False, jellyfin_write=True)
    out = jobs.sync(cfg, con, src, LogNotifier(), NOW)
    assert out["plans"] == 1 and destructive(world) == []
    plan = json.loads(con.execute("SELECT plan FROM plans").fetchone()["plan"])
    assert plan["holds"] == [] and plan["cancels"] == [] and plan["freed_now"] == 1000


def test_publish_collection_adds_and_removes(world):
    cfg, con = setup(world, publish_collection=True)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert list(world.collections.values()) == [[jid(1)]]
    with db.tx(con):
        db.cancel(con, "movie:radarr:1", "alice", "test", NOW)
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert list(world.collections.values()) == [[]]


def test_collection_untouched_when_not_published(world):
    cfg, con = setup(world)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert world.collections == {} and world.jf.writes() == []


def test_nudge_once_a_week_only_when_enabled(world):
    cfg, con = setup(world, nudge_enable=True)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    world.sessions.append({"Id": "s1", "UserName": "carol", "UserId": CAROL, "NowPlayingItem": {"Id": jid(4)}})
    world.jf.route("POST", r"/Sessions/(\w+)/Message", lambda r, s: (204, None))
    assert jobs.nudge(cfg, con, sources(cfg, "sync"), NOW, local_hour=12) == 1
    assert jobs.nudge(cfg, con, sources(cfg, "sync"), NOW + timedelta(days=1), local_hour=12) == 0
    assert jobs.nudge(cfg, con, sources(cfg, "sync"), NOW + timedelta(days=8), local_hour=3) == 0
    assert jobs.nudge(cfg, con, sources(cfg, "sync"), NOW + timedelta(days=8), local_hour=12) == 1
    cfg.nudge_enable = False
    assert jobs.nudge(cfg, con, sources(cfg, "sync"), NOW + timedelta(days=30), local_hour=12) == 0


def test_expired_sessions_revoke_their_jellyfin_device(world):
    cfg, con = setup(world)
    t = NOW.timestamp()
    d1, d2, d3 = ("media-vote-" + c * 24 for c in "123")
    ins = "INSERT INTO sessions VALUES (?, ?, ?, ?, 'x', ?, 'c', ?, ?, ?, 0)"
    con.execute(ins, ("h1", BOB, "bob", 0, d1, t - 40 * 86400, t - 40 * 86400, t - 10 * 86400))
    con.execute(ins, ("h2", ALICE, "alice", 1, d2, t - 2 * 86400, t - 2 * 86400, t + 20 * 86400))
    con.execute(ins, ("h3", CAROL, "carol", 0, d3, t - 2 * 86400, t - 2 * 86400, t + 20 * 86400))
    # Something the web wrote that is not a device id this app made: never revoked (finding 12).
    for bad in ("other-client-device", "media-vote-dev1", "media-vote-" + "1" * 23 + "\n"):
        con.execute("INSERT INTO expired_devices(device_id, at) VALUES (?, ?)", (bad, t))
    assert jobs.prune_sessions(cfg, con, sources(cfg), NOW) == 2
    assert [r["id_hash"] for r in con.execute("SELECT id_hash FROM sessions")] == ["h3"]
    assert sorted(r.q("id") for r in world.jf.writes()) == [d1, d2]
    assert con.execute("SELECT COUNT(*) FROM expired_devices").fetchone()[0] == 0


def test_backup_is_consistent_and_private(world):
    cfg, con = setup(world)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    dest = cfg.state_dir / "backup" / "media-vote.db"
    db.backup(con, dest)
    assert oct(os.stat(dest).st_mode & 0o777) == "0o600"
    copy = db.connect(dest)
    assert copy.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 2


def test_request_made_during_the_run_cancels_before_the_arr_delete(world, monkeypatch):
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    real = engine.jellyfin_userdata

    def late_request(jf, users, ids):
        world.add_request(41, "movie", BOB, 1, tmdb=501, status=1, created="2026-06-29T00:00:00.000Z")
        return real(jf, users, ids)

    monkeypatch.setattr(engine, "jellyfin_userdata", late_request)
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert out["cancelled"] == ["movie:radarr:1"] and destructive(world) == []
    assert "new request #41" in db.title(con, "movie:radarr:1")["reason"] or "pending_request" in db.title(con, "movie:radarr:1")["reason"]


def test_approval_by_someone_no_longer_admin_is_cancelled(world):
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    db.approve(con, "movie:radarr:1", BOB, "bob", cfg.grace_days, NOW)
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert out["cancelled"] == ["movie:radarr:1"] and destructive(world) == []


def test_dry_run_approval_stays_dry_after_switching_live(world):
    """Finding 6: an approval made while dryRun was on never deletes, even with dryRun off now."""
    cfg, con = setup(world)  # dry run
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    assert db.open_approval(con, "movie:radarr:1")["dry_run"] == 1
    cfg.dry_run = False
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert out["dry_run"] == ["movie:radarr:1"] and destructive(world) == []
    assert world.host("/data/Movies/Old Film (2005)/old.mkv").exists()


def test_live_approval_runs_dry_when_dry_run_is_back_on(world):
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    cfg.dry_run = True
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert out["dry_run"] == ["movie:radarr:1"] and destructive(world) == []


def _flip_to_cancelled(con, key="movie:radarr:1"):
    # What an owner's cancel would do if it got through (e.g. from the admin CLI).
    with db.tx(con):
        db.cancel(con, key, "alice", "cancelled by the owner", NOW, allow_deleting=True)


def test_state_change_while_deleting_aborts_before_the_arr_delete(world, monkeypatch):
    """Finding 4: right before the arr DELETE the engine re-asserts `deleting` + open approval."""
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    real = engine.jellyfin_userdata

    def cancel_meanwhile(jf, users, ids):
        _flip_to_cancelled(con)
        return real(jf, users, ids)

    monkeypatch.setattr(engine, "jellyfin_userdata", cancel_meanwhile)
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert out["aborted"] == ["movie:radarr:1"] and destructive(world) == []
    assert db.state(con, "movie:radarr:1") == "cancelled"
    steps = json.loads(con.execute("SELECT steps FROM deletions ORDER BY id DESC").fetchone()["steps"])
    assert any(s["step"] == "arr-delete:aborted" for s in steps)


def test_state_change_after_the_arr_delete_stops_torrents_and_seerr(world, monkeypatch):
    world.add_request(31, "movie", BOB, 1, tmdb=501, media_id=777)
    world.ud(BOB, jid(1), Played=True, PlayCount=1, LastPlayedDate="2025-02-01T00:00:00Z")
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    real = engine._wait_gone

    def cancel_meanwhile(arr, arr_id, folder):
        res = real(arr, arr_id, folder)
        _flip_to_cancelled(con)
        return res

    monkeypatch.setattr(engine, "_wait_gone", cancel_meanwhile)
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert out["aborted"] == ["movie:radarr:1"]
    assert destructive(world) == [("radarr", "DELETE", "/api/v3/movie/1")]


def test_torrent_group_with_a_symlink_is_kept_and_queued(world):
    """Finding 7a: a cross-seed made of a symlink is grouped through the link target and the
    group is never removed automatically."""
    sym = world.host("/data/torrents/Old Film Sym/old.mkv")
    sym.parent.mkdir(parents=True)
    os.symlink(world.host("/data/torrents/Old Film/old.mkv"), sym)
    world.add_torrent("2" * 40, "Old Film Sym", ["Old Film Sym/old.mkv"])
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    card = json.loads(db.title(con, "movie:radarr:1")["card"])
    [group] = card["torrent_groups"]
    assert sorted(group["hashes"]) == [H1, "2" * 40] and group["action"] == "queue"
    assert any("symlink" in w for w in group["why"])
    approve(cfg, con)
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert [w[1:] for w in destructive(world)] == [("DELETE", "/api/v3/movie/1")]
    assert con.execute("SELECT COUNT(*) FROM torrent_queue WHERE done_at IS NULL").fetchone()[0] == 1
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=40))
    assert world.qbit.writes() == []


def test_queued_group_is_removed_only_if_it_is_still_exactly_that_group(world):
    """Finding 7b: retry recomputes the group from the full torrent list."""
    world.torrents[0]["seeding_time"] = 86400
    world.torrents[0]["ratio"] = 0.1
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert con.execute("SELECT COUNT(*) FROM torrent_queue WHERE done_at IS NULL").fetchone()[0] == 1
    # a new cross-seed of the same data appears (hardlink), then the guard would pass
    world.file("/data/torrents/Cross/old.mkv", link_to="/data/torrents/Old Film/old.mkv")
    world.add_torrent("3" * 40, "Cross", ["Cross/old.mkv"])
    world.torrents[0]["seeding_time"] = 20 * 86400
    n = LogNotifier()
    out = jobs.daily(cfg, con, sources(cfg), n, NOW + timedelta(days=17))
    assert world.qbit.writes() == []
    assert "group changed" in out["torrents"][0]["reason"]
    assert any(t == "Torrent removal waiting" for t, _ in n.sent)


def test_unreadable_subfolder_holds(world):
    """Finding 14: a directory the walk cannot read might hide anything."""
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    locked = world.host("/data/Movies/Old Film (2005)/Extras")
    locked.mkdir()
    locked.chmod(0)
    try:
        out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    finally:
        locked.chmod(0o755)
    assert out["held"] == ["movie:radarr:1"] and destructive(world) == []
    assert "cannot read all of" in db.title(con, "movie:radarr:1")["reason"]


def test_votes_in_any_library_protect_but_only_movies_and_shows_are_proposed(world):
    """Finding 8: a title whose items live in a home-video or mixed library is linked (its likes,
    plays and favorites count) but never proposed from there."""
    world.add_movie(6, "Home Film", 2003, "/data/Movies/Home Film (2003)", "home.mkv", OLD, 506, [jid(6)],
                    library="Home")
    world.add_movie(7, "Mixed Film", 2004, "/data/Movies/Mixed Film (2004)", "mixed.mkv", OLD, 507, [jid(7)],
                    library="Mixed")
    world.add_movie(8, "Both Film", 2004, "/data/Movies/Both Film (2004)", "both.mkv", OLD, 508, [jid(8), jid(80)])
    world.items[-1]["_lib"] = "Mixed"
    cfg, con = setup(world)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    # linked (not "unmanaged"), old and never played, but not in a movies/tvshows library
    unmanaged = db.get_snapshot(con, "unmanaged")
    assert not {"movie:radarr:6", "movie:radarr:7"} & {e["key"] for e in unmanaged["entities"]}
    assert not {jid(6), jid(7), jid(80)} & {i["id"] for i in unmanaged["items"]}
    assert db.state(con, "movie:radarr:6") is None and db.state(con, "movie:radarr:7") is None
    assert db.state(con, "movie:radarr:8") == "candidate"
    # a like given in the mixed library protects the title
    world.ud(CAROL, jid(80), Likes=True)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    row = db.title(con, "movie:radarr:8")
    assert row["state"] == "withdrawn" and "like" in row["reason"] and "carol" in row["reason"]
    # boxsets/playlists are reference-only "libraries": never read
    assert not any(r.q("ParentId") == jid(900006) for r in world.jf.log if r.path == "/Items")


def test_approval_is_announced_once_with_mode_and_date(world):
    """Finding 11: every approval is pushed to the owner by the jobs."""
    cfg, con = setup(world)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    n = LogNotifier()
    jobs.sync(cfg, con, sources(cfg, "sync"), n, NOW)
    jobs.sync(cfg, con, sources(cfg, "sync"), n, NOW)
    msgs = [m for t, m in n.sent if t == "Approved for deletion"]
    assert msgs == ["Old Film (2005) approved by alice, deleted on 2026-06-29 (dry-run)"]


def test_approval_by_an_admin_who_lost_jellyfin_admin_is_cancelled(world):
    cfg, con = setup(world, dry_run=False)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    world.users[0]["Policy"]["IsAdministrator"] = False
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=15))
    assert out["cancelled"] == ["movie:radarr:1"] and destructive(world) == []
    assert "no longer a Jellyfin administrator" in db.title(con, "movie:radarr:1")["reason"]


def test_claim_records_the_claimants_likes_through_the_admin_key(world):
    cfg, con = setup(world)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    world.ud(CAROL, jid(1), Likes=False)
    con.execute("INSERT INTO claims(key, user_id, user_name, created_at) VALUES ('movie:radarr:1', ?, 'carol', ?)",
                (CAROL, db.ts(NOW)))
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    row = con.execute("SELECT likes_before FROM claims").fetchone()
    assert json.loads(row["likes_before"]) == {jid(1): False}


@pytest.mark.parametrize("change", ["wrong-id", "4k-only", "other-key", "no-key-other-port", "no-key-same-port"])
def test_seerr_service_ids_must_be_the_configured_arrs(world, change):
    """Finding 3 (round 3): requests are linked through externalServiceId, which only means
    something for the Seerr server that is our Radarr/Sonarr: checked at the start of every run."""
    srv = world.seerr_servers["radarr"][0]
    if change == "wrong-id":
        srv["id"] = 1
    elif change == "4k-only":
        srv["is4k"] = True
    elif change == "other-key":
        srv["apiKey"] = "another-radarr"
    elif change.startswith("no-key"):
        del srv["apiKey"]
        srv["port"] = 7979 if change == "no-key-other-port" else int(world.radarr.url.rsplit(":", 1)[1])
    cfg, con = setup(world)
    if change == "no-key-same-port":
        jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
        return
    with pytest.raises(DataError, match="seerr"):
        jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    assert con.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 0


def test_badges_mark_leaving_titles_in_the_custom_css_and_leave_the_rest(world, berlin):
    cfg, con = setup(world, publish_badges=True, badge_label="Bald weg · {date}", badge_date_format="%d.%m.")
    owner = world.branding["CustomCss"]
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    out = jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    css = world.branding["CustomCss"]
    assert out["badges"] == {"written": True, "titles": 1}
    assert css.startswith(owner + "\n") and f'.card[data-id="{jid(1)}"]' in css and "Bald weg · 29.06." in css
    assert world.branding["LoginDisclaimer"] == "Hello"  # the rest of the branding is sent back as it was
    # unchanged: no further read or write
    n = len(world.jf.log)
    assert jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)["badges"] == {"unchanged": True}
    assert not [r for r in world.jf.log[n:] if "branding" in r.path]
    with db.tx(con):
        db.cancel(con, "movie:radarr:1", "alice", "test", NOW)
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert world.branding["CustomCss"] == owner + "\n"


def test_badges_off_never_touch_branding_and_switching_off_removes_the_block(world):
    cfg, con = setup(world)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=1))
    assert not [r for r in world.jf.log if "branding" in r.path]
    cfg.publish_badges = True
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert jid(1) in world.branding["CustomCss"]
    cfg.publish_badges = False
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert jid(1) not in world.branding["CustomCss"] and "media-vote" not in world.branding["CustomCss"]
    # once the block is gone, Jellyfin is left alone again, daily included
    n = len(world.jf.log)
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=1))
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW + timedelta(days=1))
    assert not [r for r in world.jf.log[n:] if "branding" in r.path]


def test_badge_date_is_the_local_day_the_grace_period_ends(world, berlin):
    cfg, con = setup(world, publish_badges=True, badge_label="Bald weg · {date}", badge_date_format="%d.%m.")
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    late = datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc)  # already the 16th in Berlin
    db.approve(con, "movie:radarr:1", ALICE, "alice", cfg.grace_days, late, dry_run=cfg.dry_run)
    assert "Bald weg · 30.06." in jobs.badge_block(cfg, con, late)


def test_a_failing_collection_does_not_stop_the_badges(world):
    cfg, con = setup(world, publish_badges=True, publish_collection=True)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    for u in world.users:  # nobody sees every library: the collection can't be listed
        u["Policy"] = {**u["Policy"], "EnableAllFolders": False}
    out = jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert "error" in out["collection"] and out["badges"] == {"written": True, "titles": 1}
    out = jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=1))
    assert "error" in out["collection"] and "error" not in out["badges"]
    world.users[0]["Policy"]["EnableAllFolders"] = True
    out = jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW + timedelta(days=1))
    assert out["collection"] == {"added": 1, "removed": 0} and not jobs._meta(con, "collection_failed")


def test_daily_repairs_the_block_and_drops_the_date_once_it_passed(world):
    cfg, con = setup(world, publish_badges=True)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    world.branding["CustomCss"] = "/* someone cleaned up */"
    jobs.daily(cfg, con, sources(cfg), LogNotifier(), NOW + timedelta(days=1))
    assert world.branding["CustomCss"].startswith("/* someone cleaned up */\n") and jid(1) in world.branding["CustomCss"]
    late = jobs.badge_block(cfg, con, NOW + timedelta(days=cfg.grace_days + 2))
    assert '"Leaving soon"' in late and "Leaving Jun" not in late


def test_damaged_block_is_left_alone(world):
    cfg, con = setup(world, publish_badges=True)
    world.branding["CustomCss"] = "/* media-vote:leaving-soon:begin (managed by media-vote; changes inside are overwritten) */ x"
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    out = jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert "error" in out["badges"] and not [r for r in world.jf.writes() if "branding" in r.path]


def test_switching_publish_collection_on_fills_it_at_the_next_sync(world):
    cfg, con = setup(world)
    jobs.candidates(cfg, con, sources(cfg), LogNotifier(), NOW)
    approve(cfg, con)
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert world.collections == {}
    cfg.publish_collection = True
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert list(world.collections.values()) == [[jid(1)]]
    n = len(world.jf.writes())
    jobs.sync(cfg, con, sources(cfg, "sync"), LogNotifier(), NOW)
    assert len(world.jf.writes()) == n
