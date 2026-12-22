"""The API clients against fake HTTP servers: auth headers, BOM, paging, exact delete parameters,
and the read-only guard (rule 4: a refused write is never sent)."""

import pytest

from fakes import FakeServer
from media_vote.clients import Arr, Jellyfin, QBittorrent, Seerr, mb_header
from media_vote.http import DataError, Http, HttpError, WriteBlocked


@pytest.fixture
def srv():
    s = FakeServer("x", bom=True)
    yield s
    s.close()


def test_jellyfin_auth_header_bom_and_paging(srv):
    rows = [{"Id": f"{i:032x}"} for i in range(5)]

    def items(req):
        assert req.headers["Authorization"].startswith('MediaBrowser Client="media-vote"')
        assert 'Token="k"' in req.headers["Authorization"] and "api_key" not in req.query
        s, n = int(req.q("StartIndex")), int(req.q("Limit"))
        return 200, {"Items": rows[s:s + n], "TotalRecordCount": len(rows)}

    srv.route("GET", r"/Items", items)
    jf = Jellyfin(srv.url, "k")
    jf.PAGE = 2
    assert [r["Id"] for r in jf.items({"Recursive": "true"})] == [r["Id"] for r in rows]
    assert len(srv.log) == 3


def test_header_has_no_token_before_sign_in():
    h = mb_header(None, "dev-1")
    assert "Token" not in h and 'DeviceId="dev-1"' in h
    # quotes and commas cannot break out of the header's quoted fields
    assert 'Token="ab "' in mb_header('a"b,', "d")


def test_read_only_client_never_sends_a_write(srv):
    srv.route("DELETE", r"/api/v3/movie/(\d+)", lambda r, i: (200, None))
    srv.route("POST", r"/api/v2/torrents/delete", lambda r: (200, ""))
    srv.route("DELETE", r"/api/v1/media/(\d+)", lambda r, i: (204, None))
    radarr = Arr("radarr", srv.url, "k", allow_write=False)
    with pytest.raises(WriteBlocked):
        radarr.delete(5, True)
    with pytest.raises(WriteBlocked):
        QBittorrent(srv.url).delete(["a" * 40])
    with pytest.raises(WriteBlocked):
        Seerr(srv.url, "k").delete_media(3)
    assert srv.log == []
    assert radarr.http.calls[0].note.startswith("blocked")


def test_arr_delete_parameters_are_exact(srv):
    seen = []
    srv.route("DELETE", r"/api/v3/movie/(\d+)", lambda r, i: (seen.append((r.path, r.query, r.headers["X-Api-Key"])), (200, None))[1])
    srv.route("DELETE", r"/api/v3/series/(\d+)", lambda r, i: (seen.append((r.path, r.query, r.headers["X-Api-Key"])), (200, None))[1])
    Arr("radarr", srv.url, "rk", allow_write=True).delete(5, True)
    Arr("sonarr", srv.url, "sk", allow_write=True).delete(7, False)
    assert seen[0] == ("/api/v3/movie/5", {"deleteFiles": ["true"], "addImportExclusion": ["true"]}, "rk")
    assert seen[1] == ("/api/v3/series/7", {"deleteFiles": ["true"], "addImportListExclusion": ["false"]}, "sk")
    # the key is a header, never part of a logged URL
    assert all("rk" not in c.url for c in Arr("radarr", srv.url, "rk").http.calls)


def test_history_hashes_only_40_hex(srv):
    srv.route("GET", r"/api/v3/history/movie", lambda r: (200, [
        {"downloadId": "ABCDEF0123456789ABCDEF0123456789ABCDEF01"},
        {"downloadId": "SABnzbd_nzo_abc123"},
        {"downloadId": None, "data": {"torrentInfoHash": "1111111111111111111111111111111111111111"}},
    ]))
    assert Arr("radarr", srv.url, "k").history_hashes(1) == {"abcdef0123456789abcdef0123456789abcdef01", "1" * 40}


def test_qbittorrent_delete_form_and_seerr_paging(srv):
    got = {}
    srv.route("POST", r"/api/v2/torrents/delete", lambda r: (got.update(r.form()), (200, ""))[1])
    QBittorrent(srv.url, allow_write=True).delete(["a" * 40, "b" * 40])
    assert got == {"hashes": "a" * 40 + "|" + "b" * 40, "deleteFiles": "true"}
    reqs = [{"id": i} for i in range(250)]
    srv.route("GET", r"/api/v1/request", lambda r: (200, {"pageInfo": {"results": 250},
                                                          "results": reqs[int(r.q("skip")):int(r.q("skip")) + int(r.q("take"))]}))
    assert len(Seerr(srv.url, "k").requests()) == 250


def test_gets_are_retried_writes_are_not(srv):
    n = {"get": 0, "post": 0}

    def flaky(req):
        n["get"] += 1
        return (503, None) if n["get"] < 2 else (200, {"ok": 1})

    def post(req):
        n["post"] += 1
        return 503, None

    srv.route("GET", r"/x", flaky)
    srv.route("POST", r"/y", post)
    h = Http(srv.url, allow_write=True, retries=2)
    h_sleep = __import__("time").sleep
    try:
        __import__("time").sleep = lambda s: None
        assert h.get_json("/x") == {"ok": 1}
        with pytest.raises(HttpError):
            h.request("POST", "/y")
    finally:
        __import__("time").sleep = h_sleep
    assert n == {"get": 2, "post": 1}


def test_jellyfin_client_sends_only_allowlisted_writes(srv):
    """Finding 13: even with the admin key and writes allowed, only the calls media-vote needs
    leave the client; DELETE /Items and everything else raise before anything is sent."""
    for m in ("POST", "DELETE"):
        srv.route(m, r"/.*", lambda r: (204, None))
    jf = Jellyfin(srv.url, "admin", allow_write=True)
    item = "a" * 32
    for method, path in [("DELETE", f"/Items/{item}"), ("DELETE", "/Items"), ("POST", f"/Items/{item}"),
                         ("POST", "/Users/New"), ("POST", f"/Users/{item}/Policy"), ("DELETE", f"/Users/{item}"),
                         ("POST", "/Library/Refresh"), ("POST", "/System/Restart"), ("DELETE", f"/Collections/{item}"),
                         ("POST", f"/UserItems/{item}/Rating/../../Items")]:
        with pytest.raises(WriteBlocked):
            jf.http.request(method, path)
    assert srv.log == []
    jf.set_rating(item, True, user_id="b" * 32)
    jf.clear_rating(item, user_id="b" * 32)
    jf.add_to_collection(item, [item])
    jf.remove_from_collection(item, [item])
    jf.delete_device("media-vote-" + "1" * 24)
    jf.send_message("abc-123", "h", "t")
    assert [(r.method, r.path) for r in srv.log] == [
        ("POST", f"/UserItems/{item}/Rating"), ("DELETE", f"/UserItems/{item}/Rating"),
        ("POST", f"/Collections/{item}/Items"), ("DELETE", f"/Collections/{item}/Items"),
        ("DELETE", "/Devices"), ("POST", "/Sessions/abc-123/Message")]
    assert srv.log[0].query["userId"] == ["b" * 32]


@pytest.mark.parametrize("page", [
    {"Items": [{"Id": "1"}]},  # no TotalRecordCount
    {"TotalRecordCount": 3},  # no Items
    [{"Id": "1"}],  # not a page at all
])
def test_jellyfin_paging_without_a_total_fails_the_run(srv, page):
    """Finding 17: a response without paging information is an error, never "one page"."""
    srv.route("GET", r"/Items", lambda r: (200, page))
    with pytest.raises(DataError):
        Jellyfin(srv.url, "k").items({"Recursive": "true"})


def test_jellyfin_short_read_fails_the_run(srv):
    srv.route("GET", r"/Items", lambda r: (200, {"Items": [{"Id": "1"}] if r.q("StartIndex") == "0" else [],
                                                 "TotalRecordCount": 5}))
    with pytest.raises(DataError):
        Jellyfin(srv.url, "k").items({})


@pytest.mark.parametrize("page", [
    {"results": [{"id": 1}]},  # no pageInfo
    {"pageInfo": {}, "results": [{"id": 1}]},
    {"pageInfo": {"results": 1}},  # no results
])
def test_seerr_paging_without_page_info_fails_the_run(srv, page):
    srv.route("GET", r"/api/v1/request", lambda r: (200, page))
    with pytest.raises(DataError):
        Seerr(srv.url, "k").requests()


@pytest.mark.parametrize("status,body,cookie,ok", [
    (204, "", "SID=abc; HttpOnly; path=/", True),            # qBittorrent 5
    (200, "Ok.", "QBT_SID_8080=abc; HttpOnly", True),        # qBittorrent 4.x
    (200, "Fails.", "", False),                              # 4.x refusal
    (204, "", "", False),                                    # no session cookie
    (200, "", "SID=abc", False),                             # 200 without "Ok."
])
def test_qbittorrent_login_answers(srv, status, body, cookie, ok):
    seen = {}

    def login(r):
        seen.update(r.form())
        return status, body, ({"Set-Cookie": cookie} if cookie else {})

    srv.route("POST", r"/api/v2/auth/login", login)
    srv.route("GET", r"/api/v2/torrents/info", lambda r: (200, [{"hash": "a" * 40}]))
    q = QBittorrent(srv.url, user="u", password="p w'd")
    if ok:
        assert q.torrents() == [{"hash": "a" * 40}]
        assert seen == {"username": "u", "password": "p w'd"}
        assert q.http.headers["Cookie"].endswith("=abc")
        assert not any("p w" in c.url for c in q.http.calls)
    else:
        with pytest.raises(HttpError):
            q.torrents()
        assert not any(r.path == "/api/v2/torrents/info" for r in srv.log)
