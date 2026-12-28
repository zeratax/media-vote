"""The web unit: sign-in throttles, CSRF + Origin, sessions (expiry, admin idle, logout), one title
per click, claims/likes cancelling, no admin keys needed (R12, R13)."""

import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from fakes import ALICE, BOB, CAROL, env_for, jid, make_world
from media_vote import config as config_mod
from media_vote import db, jobs
from media_vote.auth import AuthFailed, Identity
from media_vote.clients import Jellyfin
from media_vote.notify import LogNotifier
from media_vote.snapshot import build_sources
from media_vote.web import create_app

ORIGIN = "https://vote.example"
NOW = datetime(2026, 6, 15, 9, 0, tzinfo=timezone.utc)
OLD = "2025-01-01T00:00:00Z"


class FakeSignIn:
    """The narrow sign-in interface (auth.SignIn), without Jellyfin."""

    # name -> (user id, admin of this app, privileged: Jellyfin admin or may delete content)
    accounts = {"alice": (ALICE, True, True), "bob": (BOB, False, False), "carol": (CAROL, False, False)}

    def __init__(self):
        self.logged_out = []
        self.qc = {}
        self.n = 0

    def _ident(self, name):
        uid, admin, privileged = self.accounts[name]
        self.n += 1
        return Identity(uid, name, admin, f"tok-{uid}", f"media-vote-dev{self.n}", privileged=privileged)

    def password(self, username, password):
        if username in self.accounts and password == "right":
            return self._ident(username)
        raise AuthFailed("no")

    def quick_connect_start(self):
        self.qc["sec"] = None
        return "123456", "sec", "media-vote-qc"

    def quick_connect_poll(self, secret, device):
        who = self.qc.get(secret)
        return self._ident(who) if who else None

    def logout(self, token, device):
        self.logged_out.append((token, device))


class Clock:
    def __init__(self):
        self.t = NOW.timestamp()

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    w = make_world(tmp_path)
    (tmp_path / "state").mkdir()
    w.add_movie(1, "Old Film", 2005, "/data/Movies/Old Film (2005)", "old.mkv", OLD, 501, [jid(1)])
    w.add_movie(2, "Other Film", 2006, "/data/Movies/Other Film (2006)", "other.mkv", OLD, 502, [jid(2)])
    w.ud(BOB, jid(2), Played=True, PlayCount=1, LastPlayedDate="2026-06-01T00:00:00Z")
    path = tmp_path / "config.json"
    path.write_text(json.dumps(w.config()))
    jobs_cfg = config_mod.load(path, env=env_for(w))
    con = db.connect(jobs_cfg.db_path)
    jobs.candidates(jobs_cfg, con, build_sources(jobs_cfg, False), LogNotifier(), NOW)
    # The web unit's environment: the secret only, no API key at all.
    web_cfg = config_mod.load(path, env={"MEDIA_VOTE_SECRET": "s" * 40})
    assert not any(web_cfg.keys.values())
    signin = FakeSignIn()
    clock = Clock()
    app = create_app(web_cfg, signin=signin, clock=clock,
                     user_client=lambda tok, dev: Jellyfin(w.jf.url, tok, dev, allow_write=True))
    app.testing = True
    yield {"w": w, "app": app, "signin": signin, "clock": clock, "con": con, "cfg": jobs_cfg}
    for s in (w.jf, w.radarr, w.sonarr, w.seerr, w.qbit):
        s.close()


def client(env, ip="203.0.113.9"):
    c = env["app"].test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def login(env, name="bob", password="right", ip="203.0.113.9", c=None, headers=None):
    c = c or client(env, ip)
    page = c.get("/login", base_url=ORIGIN)
    tok = csrf_of(page.get_data(as_text=True))
    r = c.post("/login/password", data={"username": name, "password": password, "csrf": tok},
               base_url=ORIGIN, headers={"Origin": ORIGIN, **(headers or {})})
    return c, r


def post(env, c, path, data):
    page = c.get("/", base_url=ORIGIN) if not path.startswith("/review") else c.get("/review", base_url=ORIGIN)
    tok = csrf_of(page.get_data(as_text=True))
    return c.post(path, data={**data, "csrf": tok}, base_url=ORIGIN, headers={"Origin": ORIGIN})


def test_login_logout_and_cookie_flags(env):
    c, r = login(env)
    assert r.status_code == 303
    cookie = [h for h in r.headers.getlist("Set-Cookie") if h.startswith("__Host-mv=")][0]
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Path=/" in cookie
    home = c.get("/", base_url=ORIGIN)
    assert home.status_code == 200
    body = home.get_data(as_text=True)
    assert "tok-" not in body  # the Jellyfin token never reaches the browser
    assert "default-src 'self'" in home.headers["Content-Security-Policy"]
    assert "<script>" not in body and "onclick" not in body
    row = env["con"].execute("SELECT * FROM sessions").fetchone()
    assert "tok-" not in row["token_enc"] and len(row["id_hash"]) == 64
    r = post(env, c, "/logout", {})
    assert r.status_code == 303 and env["signin"].logged_out == [(f"tok-{BOB}", "media-vote-dev1")]
    assert c.get("/", base_url=ORIGIN).status_code == 302


def test_failed_login_is_401_with_one_message(env):
    _, r1 = login(env, "bob", "wrong")
    _, r2 = login(env, "nobody", "x")
    assert r1.status_code == r2.status_code == 401
    msg = lambda r: re.search(r'class="error"[^>]*>([^<]+)<', r.get_data(as_text=True)).group(1)
    assert msg(r1) == msg(r2)


def test_per_ip_and_per_user_throttles(env):
    for _ in range(5):
        _, r = login(env, "bob", "wrong", ip="198.51.100.1")
        assert r.status_code == 401
    # bob is locked for 15 minutes from anywhere, even with the right password
    _, r = login(env, "bob", "right", ip="198.51.100.2")
    assert r.status_code == 429
    # other users from the first IP still have 5 attempts left of 10
    for i in range(5):
        _, r = login(env, f"user{i}", "x", ip="198.51.100.1")
        assert r.status_code == 401
    _, r = login(env, "carol", "right", ip="198.51.100.1")
    assert r.status_code == 429
    env["clock"].t += 16 * 60
    _, r = login(env, "bob", "right", ip="198.51.100.1")
    assert r.status_code == 303


def test_forwarded_for_is_trusted_only_from_loopback(env):
    # behind the proxy: each client counted by its X-Forwarded-For
    for i in range(10):
        _, r = login(env, f"u{i}", "x", ip="127.0.0.1", headers={"X-Forwarded-For": "192.0.2.1"})
    _, r = login(env, "zz", "x", ip="127.0.0.1", headers={"X-Forwarded-For": "192.0.2.1"})
    assert r.status_code == 429
    _, r = login(env, "zz", "x", ip="127.0.0.1", headers={"X-Forwarded-For": "192.0.2.2"})
    assert r.status_code == 401
    # a direct client cannot pick its own address with the header
    for i in range(10):
        login(env, f"v{i}", "x", ip="203.0.113.50", headers={"X-Forwarded-For": f"10.0.0.{i}"})
    _, r = login(env, "zz", "x", ip="203.0.113.50", headers={"X-Forwarded-For": "10.0.0.99"})
    assert r.status_code == 429


def test_csrf_and_origin_are_required(env):
    c, _ = login(env)
    tok = csrf_of(c.get("/", base_url=ORIGIN).get_data(as_text=True))
    data = {"item": jid(2), "value": "skip"}
    assert c.post("/rate", data=data, base_url=ORIGIN, headers={"Origin": ORIGIN}).status_code == 403
    assert c.post("/rate", data={**data, "csrf": "nope"}, base_url=ORIGIN, headers={"Origin": ORIGIN}).status_code == 403
    assert c.post("/rate", data={**data, "csrf": tok}, base_url=ORIGIN, headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post("/rate", data={**data, "csrf": tok}, base_url=ORIGIN).status_code == 403  # no Origin, no Referer
    assert c.post("/rate", data={**data, "csrf": tok}, base_url=ORIGIN, headers={"Referer": ORIGIN + "/"}).status_code == 303
    # login forms too
    c2 = client(env)
    assert c2.post("/login/password", data={"username": "bob", "password": "right", "csrf": "x"},
                   base_url=ORIGIN, headers={"Origin": ORIGIN}).status_code == 403


def test_session_expiry_and_admin_idle(env):
    c, _ = login(env, "bob")
    env["clock"].t += 29 * 86400
    assert c.get("/", base_url=ORIGIN).status_code == 200
    env["clock"].t += 2 * 86400
    assert c.get("/", base_url=ORIGIN).status_code == 302
    a, _ = login(env, "alice")
    assert a.get("/review", base_url=ORIGIN).status_code == 200
    env["clock"].t += 23 * 3600
    assert a.get("/review", base_url=ORIGIN).status_code == 200
    env["clock"].t += 25 * 3600
    assert a.get("/review", base_url=ORIGIN).status_code == 302
    # bob's expired session revoked his token; alice's (privileged) was revoked at sign-in already
    assert env["signin"].logged_out == [(f"tok-{BOB}", "media-vote-dev1"), (f"tok-{ALICE}", "media-vote-dev2")]


def test_review_is_admin_only_and_one_title_per_click(env):
    b, _ = login(env, "bob")
    assert b.get("/review", base_url=ORIGIN).status_code == 403
    a, _ = login(env, "alice")
    page = a.get("/review", base_url=ORIGIN).get_data(as_text=True)
    assert "Old Film" in page and "DRY RUN" in page and "not published" in page
    tok = csrf_of(page)
    two = a.post("/review/action", data={"key": ["movie:radarr:1", "movie:radarr:2"], "action": "approve", "csrf": tok},
                 base_url=ORIGIN, headers={"Origin": ORIGIN})
    assert two.status_code == 400
    assert db.state(env["con"], "movie:radarr:1") == "candidate"
    r = a.post("/review/action", data={"key": "movie:radarr:1", "action": "approve", "csrf": tok},
               base_url=ORIGIN, headers={"Origin": ORIGIN, "X-Requested-With": "fetch"})
    assert r.status_code == 200 and r.get_json()["ok"]
    ap = db.open_approval(env["con"], "movie:radarr:1")
    assert ap["approved_by"] == "alice" and ap["approved_by_id"] == ALICE
    # approving twice is refused (single open approval, state no longer candidate)
    r = a.post("/review/action", data={"key": "movie:radarr:1", "action": "approve", "csrf": tok},
               base_url=ORIGIN, headers={"Origin": ORIGIN})
    assert r.status_code == 409
    # a non-admin cannot approve either
    r = post(env, b, "/rate", {"item": jid(2), "value": "skip"})
    tokb = csrf_of(b.get("/", base_url=ORIGIN).get_data(as_text=True))
    assert b.post("/review/action", data={"key": "movie:radarr:1", "action": "cancel", "csrf": tokb},
                  base_url=ORIGIN, headers={"Origin": ORIGIN}).status_code == 403


def test_admin_flag_needs_both_config_and_jellyfin_admin(env):
    from media_vote.auth import SignIn

    s = SignIn("http://127.0.0.1:1", ["alice", "bob"])
    assert s._identity({"AccessToken": "t", "User": {"Id": BOB, "Name": "bob", "Policy": {"IsAdministrator": False}}}, "d").is_admin is False
    assert s._identity({"AccessToken": "t", "User": {"Id": ALICE, "Name": "Alice", "Policy": {"IsAdministrator": True}}}, "d").is_admin is True
    s2 = SignIn("http://127.0.0.1:1", [])
    assert s2._identity({"AccessToken": "t", "User": {"Id": ALICE, "Name": "alice", "Policy": {"IsAdministrator": True}}}, "d").is_admin is False
    # finding 10: who counts as privileged (the web keeps no token for them)
    for policy, privileged in [({"IsAdministrator": True}, True), ({"EnableContentDeletion": True}, True),
                               ({"EnableContentDeletionFromFolders": ["f" * 32]}, True),
                               ({"EnableContentDeletionFromFolders": []}, False), ({}, False)]:
        ident = s2._identity({"AccessToken": "t", "User": {"Id": BOB, "Name": "bob", "Policy": policy}}, "d")
        assert ident.privileged is privileged, policy


def approve(env):
    db.approve(env["con"], "movie:radarr:1", ALICE, "alice", 14, NOW, dry_run=True)


def test_claim_cancels_and_is_refused_while_deleting(env):
    approve(env)
    c, _ = login(env, "carol")
    home = c.get("/", base_url=ORIGIN).get_data(as_text=True)
    assert "Leaving soon" in home and "14 days left" in home
    r = post(env, c, "/claim", {"key": "movie:radarr:1"})
    assert r.status_code == 303
    assert db.state(env["con"], "movie:radarr:1") == "cancelled"
    claim = env["con"].execute("SELECT * FROM claims").fetchone()
    assert claim["user_id"] == CAROL  # keyed by the Jellyfin user id
    # a new approval, then the engine is mid-deletion: claims are refused
    con = env["con"]
    with db.tx(con):
        db.transition(con, "movie:radarr:1", "candidate", "test", "again", NOW)
    approve(env)
    with db.tx(con):
        db.transition(con, "movie:radarr:1", "deleting", "engine", "x", NOW)
    r = post(env, c, "/claim", {"key": "movie:radarr:1"})
    assert r.status_code == 409


def test_like_on_leaving_soon_goes_to_jellyfin_with_the_users_token_and_cancels(env):
    approve(env)
    c, _ = login(env, "bob")
    r = post(env, c, "/like", {"key": "movie:radarr:1"})
    assert r.status_code == 303
    writes = env["w"].jf.writes()
    assert writes[-1].path == f"/UserItems/{jid(1)}/Rating" and f'Token="tok-{BOB}"' in writes[-1].headers["Authorization"]
    assert env["w"].userdata[(BOB, jid(1))]["Likes"] is True
    assert db.state(env["con"], "movie:radarr:1") == "cancelled"


def test_rate_page_lists_watched_unrated_and_writes_likes(env):
    c, _ = login(env, "bob")
    page = c.get("/", base_url=ORIGIN).get_data(as_text=True)
    assert "Other Film" in page and "Old Film" not in page  # only what bob played
    r = post(env, c, "/rate", {"item": jid(2), "value": "dislike"})
    assert r.status_code == 303 and env["w"].userdata[(BOB, jid(2))]["Likes"] is False
    page = c.get("/", base_url=ORIGIN).get_data(as_text=True)
    assert "Other Film" not in page
    assert "Other Film" in c.get("/?tab=rated", base_url=ORIGIN).get_data(as_text=True)
    post(env, c, "/rate", {"item": jid(2), "value": "clear"})
    assert "Likes" not in env["w"].userdata[(BOB, jid(2))]
    post(env, c, "/rate", {"item": jid(2), "value": "skip"})
    assert env["con"].execute("SELECT user_id FROM skips").fetchone()["user_id"] == BOB
    assert post(env, c, "/rate", {"item": "../../x", "value": "like"}).status_code == 400


def test_request_prompt_answers_are_the_requesters_own(env):
    w = env["w"]
    w.add_request(30, "movie", CAROL, 1, tmdb=501)
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    c, _ = login(env, "carol")
    page = c.get("/", base_url=ORIGIN).get_data(as_text=True)
    assert "Still want it?" in page and "Old Film" in page
    ident = re.search(r'name="req_ident" value="([^"]+)"', page).group(1)
    assert ident.startswith("30|")
    b, _ = login(env, "bob")
    assert post(env, b, "/answer", {"req_ident": ident, "answer": "no"}).status_code == 404
    assert post(env, c, "/answer", {"req_ident": "30", "answer": "no"}).status_code == 404  # the id alone is not enough
    assert post(env, c, "/answer", {"req_ident": ident, "answer": "no"}).status_code == 303
    assert "Still want it?" not in c.get("/", base_url=ORIGIN).get_data(as_text=True)
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    assert db.state(env["con"], "movie:radarr:1") == "candidate"


def test_answer_does_not_carry_over_to_a_new_request_with_a_reused_id(env):
    """Finding 16: answers are keyed by (id, createdAt, media ids), not by the Seerr id alone."""
    w = env["w"]
    w.add_request(30, "movie", CAROL, 1, tmdb=501)
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    c, _ = login(env, "carol")
    ident = re.search(r'name="req_ident" value="([^"]+)"', c.get("/", base_url=ORIGIN).get_data(as_text=True)).group(1)
    post(env, c, "/answer", {"req_ident": ident, "answer": "no"})
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    assert db.state(env["con"], "movie:radarr:1") == "candidate"
    # Seerr's database was reset: request 30 now is a NEW request (another date) for the same film
    w.requests[0]["createdAt"] = "2025-03-01T00:00:00.000Z"
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    assert db.state(env["con"], "movie:radarr:1") == "withdrawn"


def test_poster_proxy_needs_a_session_and_a_valid_id(env):
    anon = client(env)
    assert anon.get(f"/poster/{jid(1)}.jpg", base_url=ORIGIN).status_code == 401
    c, _ = login(env)
    r = c.get(f"/poster/{jid(1)}.jpg", base_url=ORIGIN)
    assert r.status_code == 200 and r.headers["Content-Type"] == "image/png" and "max-age" in r.headers["Cache-Control"]
    assert c.get("/poster/not-an-id.jpg", base_url=ORIGIN).status_code == 404
    req = [x for x in env["w"].jf.log if x.path.endswith("/Images/Primary")][-1]
    assert f'Token="tok-{BOB}"' in req.headers["Authorization"] and req.q("fillHeight") == "300"


def test_pages_link_posters_with_an_image_extension(env):
    c, _ = login(env)
    srcs = re.findall(r'src="(/poster/[^"]+)"', c.get("/", base_url=ORIGIN).get_data(as_text=True))
    assert srcs and all(s.endswith(".jpg") for s in srcs)


def test_quick_connect_flow(env):
    c = client(env)
    tok = csrf_of(c.get("/login", base_url=ORIGIN).get_data(as_text=True))
    r = c.post("/login/qc", data={"csrf": tok}, base_url=ORIGIN, headers={"Origin": ORIGIN})
    assert r.status_code == 303
    page = c.get("/login", base_url=ORIGIN).get_data(as_text=True)
    assert "123456" in page
    assert c.get("/login/qc/status", base_url=ORIGIN).get_json() == {"state": "pending"}
    env["signin"].qc["sec"] = "carol"
    r = c.get("/login/qc/status", base_url=ORIGIN)
    assert r.get_json()["state"] == "ok"
    assert c.get("/", base_url=ORIGIN).status_code == 200


def test_requester_gone_or_disabled_needs_no_release(env):
    """Owner decision A: a deleted or disabled requester's request stops protecting by itself."""
    w = env["w"]
    for i in range(25):  # other requests (titles not in the library), so two gone stay under the valve
        w.add_request(200 + i, "movie", BOB, None, tmdb=9000 + i)
    w.add_request(31, "movie", "f" * 32, 1, tmdb=501)
    w.add_request(32, "movie", CAROL, 1, tmdb=501)
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    assert db.state(env["con"], "movie:radarr:1") == "withdrawn"  # carol's request protects
    next(u for u in w.users if u["Id"] == CAROL)["Policy"]["IsDisabled"] = True
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    assert db.state(env["con"], "movie:radarr:1") == "candidate"
    next(u for u in w.users if u["Id"] == CAROL)["Policy"]["IsDisabled"] = False
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    assert db.state(env["con"], "movie:radarr:1") == "withdrawn"


def test_ambiguous_request_protects_every_title_until_the_owner_releases_it(env):
    """Finding 1: Seerr's link points at movie 2, its tmdb id at movie 1: both are protected,
    shown in the Protected panel, and only the owner's release of this request lifts it."""
    w = env["w"]
    w.add_request(33, "movie", BOB, 2, tmdb=501)
    w.ud(BOB, jid(1), Played=True, PlayCount=1, LastPlayedDate="2025-02-01T00:00:00Z")
    w.ud(BOB, jid(2), Played=True, PlayCount=1, LastPlayedDate="2025-02-01T00:00:00Z")
    cfg, con = env["cfg"], env["con"]
    jobs.candidates(cfg, con, build_sources(cfg, False), LogNotifier(), NOW)
    assert db.state(con, "movie:radarr:1") == "withdrawn"
    prot = db.get_snapshot(con, "protected")
    hits = [p for p in prot["titles"] if p["kind"] == "request_ambiguous"]
    assert sorted(p["key"] for p in hits) == ["movie:radarr:1", "movie:radarr:2"]
    a, _ = login(env, "alice")
    page = a.get("/review", base_url=ORIGIN).get_data(as_text=True)
    assert "release this request" in page
    ident = hits[0]["request_ident"]
    assert post(env, a, "/review/release", {"req_ident": "33"}).status_code == 404
    b, _ = login(env, "bob")
    tokb = csrf_of(b.get("/", base_url=ORIGIN).get_data(as_text=True))
    assert b.post("/review/release", data={"req_ident": ident, "csrf": tokb}, base_url=ORIGIN,
                  headers={"Origin": ORIGIN}).status_code == 403
    assert post(env, a, "/review/release", {"req_ident": ident}).status_code == 303
    jobs.candidates(cfg, con, build_sources(cfg, False), LogNotifier(), NOW)
    assert db.state(con, "movie:radarr:1") == "candidate" and db.state(con, "movie:radarr:2") == "candidate"


def test_privileged_user_keeps_no_token_and_votes_go_through_the_jobs(env):
    """Finding 10: a Jellyfin admin (or anyone who may delete content) signs in, the token is
    revoked at once, votes are queued and the jobs' sync applies them with the admin key."""
    w, cfg, con = env["w"], env["cfg"], env["con"]
    w.ud(ALICE, jid(2), Played=True, PlayCount=1, LastPlayedDate="2026-06-01T00:00:00Z")
    jobs.candidates(cfg, con, build_sources(cfg, False), LogNotifier(), NOW)
    a, _ = login(env, "alice")
    assert env["signin"].logged_out == [(f"tok-{ALICE}", "media-vote-dev1")]
    row = con.execute("SELECT * FROM sessions WHERE user_id=?", (ALICE,)).fetchone()
    assert row["privileged"] == 1 and row["token_enc"] == ""
    page = a.get("/", base_url=ORIGIN).get_data(as_text=True)
    assert "Other Film" in page  # the watched list the jobs wrote
    before = len(w.jf.log)
    r = a.post("/rate", data={"item": jid(2), "value": "like",
                              "csrf": csrf_of(page)}, base_url=ORIGIN,
               headers={"Origin": ORIGIN, "X-Requested-With": "fetch"})
    assert r.get_json()["message"] == "Saved, applies within 2 minutes."
    assert len(w.jf.log) == before  # the web did not talk to Jellyfin at all
    rated = a.get("/?tab=rated", base_url=ORIGIN).get_data(as_text=True)
    assert "Other Film" in rated and "Saved, applies within 2 minutes." in rated  # also without JS
    post(env, a, "/rate", {"item": jid(2), "value": "dislike"})
    assert a.get(f"/poster/{jid(2)}.jpg", base_url=ORIGIN).status_code == 200
    assert "Token=" not in w.jf.log[-1].headers.get("Authorization", "")  # images are anonymous
    jobs.sync(cfg, con, build_sources(cfg, False, jellyfin_write=True), LogNotifier(), NOW)
    assert w.rating_log == [("POST", ALICE, jid(2), "true"), ("POST", ALICE, jid(2), "false")]
    assert w.userdata[(ALICE, jid(2))]["Likes"] is False
    assert con.execute("SELECT COUNT(*) FROM rating_queue WHERE done_at IS NULL").fetchone()[0] == 0
    # nothing applied twice
    jobs.sync(cfg, con, build_sources(cfg, False, jellyfin_write=True), LogNotifier(), NOW)
    assert len(w.rating_log) == 2


def test_cancel_while_deleting_is_too_late_and_resume_needs_a_held_title(env):
    con = env["con"]
    approve(env)
    with db.tx(con):
        db.transition(con, "movie:radarr:1", "deleting", "engine", "x", NOW)
    a, _ = login(env, "alice")
    r = post(env, a, "/review/action", {"key": "movie:radarr:1", "action": "cancel"})
    assert r.status_code == 409 and "Too late" in r.get_data(as_text=True)
    assert db.state(con, "movie:radarr:1") == "deleting"
    assert post(env, a, "/review/action", {"key": "movie:radarr:1", "action": "resume"}).status_code == 409
    with db.tx(con):
        db.transition(con, "movie:radarr:1", "held", "engine", "interrupted", NOW)
        con.execute("UPDATE approvals SET needs_release=1")
    page = a.get("/review", base_url=ORIGIN).get_data(as_text=True)
    assert "Resume" in page
    assert post(env, a, "/review/action", {"key": "movie:radarr:1", "action": "resume"}).status_code == 303
    assert db.open_approval(con, "movie:radarr:1")["needs_release"] == 0


@pytest.mark.parametrize("back,ok", [
    ("/review", True), ("/?tab=rated&page=2", True), ("/plan/movie:radarr:1", True),
    (ORIGIN + "/review?reason=x", True),
    ("//evil.example/", False), ("/\\evil.example", False), ("https://evil.example/review", False),
    ("/login/../../x", False), ("javascript:alert(1)", False), ("/review\r\nX: y", False),
])
def test_back_redirect_only_to_our_own_pages(env, back, ok):
    c, _ = login(env, "bob")
    r = post(env, c, "/rate", {"item": jid(2), "value": "skip", "back": back})
    assert r.status_code == 303
    loc = r.headers["Location"]
    expected = back.removeprefix(ORIGIN) if ok else "/"
    assert loc.removeprefix(ORIGIN) == expected, loc


def test_ipv6_clients_are_throttled_per_64_and_the_lockout_points_to_quick_connect(env):
    for i in range(10):
        _, r = login(env, f"u{i}", "x", ip=f"2001:db8:1:2::{i + 1:x}")
        assert r.status_code == 401
    _, r = login(env, "bob", "right", ip="2001:db8:1:2:ffff::1")  # same /64, another address
    assert r.status_code == 429
    _, r = login(env, "bob", "right", ip="2001:db8:1:3::1")  # another /64
    assert r.status_code == 303
    for i in range(5):
        login(env, "carol", "wrong", ip=f"198.51.100.{i + 1}")
    _, r = login(env, "carol", "right", ip="198.51.100.77")
    assert r.status_code == 429 and "Quick Connect still works" in r.get_data(as_text=True)


def test_web_refuses_to_start_without_a_secret(env, tmp_path):
    cfg = config_mod.load(tmp_path / "config.json", env={})
    with pytest.raises(SystemExit):
        create_app(cfg)


def test_lang_toggle(env):
    c, _ = login(env)
    r = c.get("/lang/de", base_url=ORIGIN)
    assert r.status_code == 303
    assert "Bewerte" in c.get("/", base_url=ORIGIN).get_data(as_text=True)
    c2, _ = login(env, "carol")
    assert "Bewerte" in c2.get("/", base_url=ORIGIN, headers={"Accept-Language": "de-DE,de;q=0.9"}).get_data(as_text=True)


def test_candidate_card_shows_keep_claims(env):
    """Finding 2: the owner sees open keep-claims on the card (here one the claimant has since
    fulfilled by rating the title, so it no longer protects)."""
    cfg, con = env["cfg"], env["con"]
    con.execute("INSERT INTO claims(key, user_id, user_name, created_at, likes_before, rated_at) "
                "VALUES ('movie:radarr:1', ?, 'carol', '2026-06-01T00:00:00Z', '{}', '2026-06-02T00:00:00Z')", (CAROL,))
    jobs.candidates(cfg, con, build_sources(cfg, False), LogNotifier(), NOW)
    assert db.state(con, "movie:radarr:1") == "candidate"
    card = json.loads(db.title(con, "movie:radarr:1")["card"])
    assert card["claims"][0]["user"] == "carol" and card["claims"][0]["protects"] is False
    a, _ = login(env, "alice")
    assert "Keep-claims: carol since 2026-06-01 (rated)" in a.get("/review", base_url=ORIGIN).get_data(as_text=True)
    # an open claim that still protects: not a candidate at all
    con.execute("UPDATE claims SET rated_at=NULL")
    jobs.candidates(cfg, con, build_sources(cfg, False), LogNotifier(), NOW)
    assert db.state(con, "movie:radarr:1") == "withdrawn"


def test_unresolved_requester_protects_until_the_owner_releases_it(env):
    """Finding 2: Seerr names no Jellyfin user (null id, unknown name): fail closed."""
    w, cfg, con = env["w"], env["cfg"], env["con"]
    w.add_request(34, "movie", None, 1, tmdb=501)
    w.requests[-1]["requestedBy"]["jellyfinUsername"] = None
    jobs.candidates(cfg, con, build_sources(cfg, False), LogNotifier(), NOW)
    assert db.state(con, "movie:radarr:1") == "withdrawn"
    [hit] = [p for p in db.get_snapshot(con, "protected")["titles"] if p["kind"] == "request_unresolved"]
    a, _ = login(env, "alice")
    assert "release this request" in a.get("/review", base_url=ORIGIN).get_data(as_text=True)
    assert post(env, a, "/review/release", {"req_ident": hit["request_ident"]}).status_code == 303
    jobs.candidates(cfg, con, build_sources(cfg, False), LogNotifier(), NOW)
    assert db.state(con, "movie:radarr:1") == "candidate"


def test_queued_votes_are_refused_unless_privileged_signed_in_and_a_known_item(env):
    """Finding 1 (round 3): the jobs apply a queued vote with the admin key only for a user who is
    privileged right now and signed in as such, on an item Jellyfin knows."""
    w, cfg, con = env["w"], env["cfg"], env["con"]
    login(env, "alice")  # privileged sign-in recorded
    t = "2026-06-15T09:00:00Z"
    rows = [(ALICE, jid(2), "like"),          # ok
            (BOB, jid(2), "like"),            # not privileged in Jellyfin
            (ALICE, jid(77), "like"),         # no such item
            (CAROL, jid(2), "dislike")]       # privileged in Jellyfin below, but never signed in so
    next(u for u in w.users if u["Id"] == CAROL)["Policy"]["EnableContentDeletion"] = True
    for uid, item, value in rows:
        con.execute("INSERT INTO rating_queue(user_id, item_id, value, created_at) VALUES (?,?,?,?)", (uid, item, value, t))
    out = jobs.sync(cfg, con, build_sources(cfg, False, jellyfin_write=True), LogNotifier(), NOW)
    assert out["ratings_applied"] == 1 and w.rating_log == [("POST", ALICE, jid(2), "true")]
    results = [r["result"] for r in con.execute("SELECT result FROM rating_queue ORDER BY id")]
    assert results[0] == "ok" and all(r.startswith("refused: ") for r in results[1:])
    # alice loses her admin rights: her next queued vote is refused too
    w.users[0]["Policy"]["IsAdministrator"] = False
    con.execute("INSERT INTO rating_queue(user_id, item_id, value, created_at) VALUES (?,?,?,?)", (ALICE, jid(2), "clear", t))
    jobs.sync(cfg, con, build_sources(cfg, False, jellyfin_write=True), LogNotifier(), NOW)
    assert len(w.rating_log) == 1


def test_session_of_a_user_who_became_privileged_is_ended_and_revoked(env):
    """Finding 4 (round 3): a stored token of a user who is now admin or may delete content."""
    w, cfg, con = env["w"], env["cfg"], env["con"]
    b, _ = login(env, "bob")
    row = con.execute("SELECT * FROM sessions WHERE user_id=?", (BOB,)).fetchone()
    assert row["privileged"] == 0 and row["token_enc"]
    jobs.sync(cfg, con, build_sources(cfg, False, jellyfin_write=True), LogNotifier(), NOW)
    assert con.execute("SELECT COUNT(*) FROM sessions WHERE user_id=?", (BOB,)).fetchone()[0] == 1
    next(u for u in w.users if u["Id"] == BOB)["Policy"]["EnableContentDeletionFromFolders"] = ["x" * 32]
    # (the fake sign-in's device ids do not have the real format, which revocation insists on)
    con.execute("UPDATE sessions SET device_id=? WHERE user_id=?", ("media-vote-" + "1" * 24, BOB))
    jobs.sync(cfg, con, build_sources(cfg, False, jellyfin_write=True), LogNotifier(), NOW)
    assert con.execute("SELECT COUNT(*) FROM sessions WHERE user_id=?", (BOB,)).fetchone()[0] == 0
    assert [r.q("id") for r in w.jf.writes() if r.path == "/Devices"] == ["media-vote-" + "1" * 24]
    assert b.get("/", base_url=ORIGIN).status_code == 302


def test_home_renders_the_swipe_deck_in_left_up_right_order(env):
    c, _ = login(env)  # bob watched "Other Film" and hasn't rated it
    body = c.get("/", base_url=ORIGIN).get_data(as_text=True)
    deck = body[body.index('class="deck"'):body.index('class="deck-end"')]
    assert "Other Film" in deck
    dirs = re.findall(r'data-dir="(left|up|right)"', deck)
    assert dirs == ["left", "up", "right"]
    # each direction is the matching form: dislike / skip / like
    values = re.findall(r'data-dir="(\w+)">.*?name="value" value="(\w+)"', deck, re.S)
    assert values == [("left", "dislike"), ("up", "skip"), ("right", "like")]
    assert "<script>" not in body and "onclick" not in body
    rated = c.get("/?tab=rated", base_url=ORIGIN).get_data(as_text=True)
    assert 'class="deck"' not in rated


def test_both_languages_have_the_same_strings():
    from media_vote.i18n import STRINGS
    assert set(STRINGS["en"]) == set(STRINGS["de"])


def test_later_hides_a_request_prompt_for_30_days_without_answering_it(env):
    w = env["w"]
    w.add_request(30, "movie", CAROL, 1, tmdb=501)
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    c, _ = login(env, "carol")
    page = c.get("/", base_url=ORIGIN).get_data(as_text=True)
    ident = re.search(r'name="req_ident" value="([^"]+)"', page).group(1)
    b, _ = login(env, "bob")
    assert post(env, b, "/answer", {"req_ident": ident, "answer": "later"}).status_code == 404  # carol's own only
    assert post(env, c, "/answer", {"req_ident": ident, "answer": "later"}).status_code == 303
    assert "Still want it?" not in c.get("/", base_url=ORIGIN).get_data(as_text=True)
    assert env["con"].execute("SELECT COUNT(*) FROM answers").fetchone()[0] == 0  # not an answer
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    assert db.state(env["con"], "movie:radarr:1") != "candidate"  # still protected by the request
    assert carol_prompts(env) == []  # the Jellyfin pop-up doesn't count it either
    env["clock"].t += 29 * 86400
    c, _ = login(env, "carol")  # sessions last 30 days: sign in again
    assert "Still want it?" not in c.get("/", base_url=ORIGIN).get_data(as_text=True)
    env["clock"].t += 2 * 86400
    # back with the next weekly candidates run after the 30 days
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW + timedelta(days=31))
    assert len(carol_prompts(env)) == 1
    c, _ = login(env, "carol")
    assert "Still want it?" in c.get("/", base_url=ORIGIN).get_data(as_text=True)
    assert env["con"].execute("SELECT COUNT(*) FROM prompt_later").fetchone()[0] == 0  # expired rows go


def carol_prompts(env):
    row = env["con"].execute("SELECT data FROM user_state WHERE user_id=?", (CAROL,)).fetchone()
    return json.loads(row["data"])["prompts"]


def test_deck_shows_watched_titles_before_request_prompts(env):
    w = env["w"]
    w.ud(CAROL, jid(2), Played=True, PlayCount=1, LastPlayedDate="2026-06-01T00:00:00Z")
    w.add_request(30, "movie", CAROL, 1, tmdb=501)
    jobs.candidates(env["cfg"], env["con"], build_sources(env["cfg"], False), LogNotifier(), NOW)
    c, _ = login(env, "carol")
    body = c.get("/", base_url=ORIGIN).get_data(as_text=True)
    deck = body[body.index('class="deck"'):body.index('class="deck-end"')]
    assert deck.index("Other Film") < deck.index('name="req_ident"')
