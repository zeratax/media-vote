"""The web app (Flask, served by waitress). It holds NO admin or arr/qBittorrent/Seerr key: it
talks to Jellyfin only as the signed-in user (their own token, stored encrypted, never sent to
the browser) and otherwise reads and writes the database; everything else it shows was put there
by the jobs. For users who could delete media in Jellyfin (administrators, content deletion
rights) it keeps no token at all: the token is revoked right after sign-in, their votes are queued
in the database and applied by the jobs' sync, and their watched list comes from the jobs.

Security: server-side sessions (`__Host-mv`, Secure, HttpOnly, SameSite=Lax; the cookie holds a
random id, the DB only its SHA-256), 30 days for users, 24 h idle for admins; a CSRF token on
every POST plus an Origin (or Referer) check; per-IP and per-username sign-in throttles with one
uniform error and HTTP 401; X-Forwarded-For only from a loopback proxy; CSP `default-src 'self'`
and no inline script.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from flask import Flask, Response, abort, g, jsonify, make_response, redirect, render_template, request, url_for

from . import db, i18n, rules
from .auth import AuthFailed, Identity, SignIn
from .clients import ITEM_ID, Jellyfin
from .config import Config
from .http import HttpError

COOKIE = "__Host-mv"
PRE = "__Host-mvpre"
LANG = "mv-lang"
KEY_RE = re.compile(r"^(movie:radarr|series:sonarr):\d+$")
PAGE = 20
LATER_DAYS = 30  # "later" on a request prompt hides it this long
IP_LIMIT, IP_WINDOW = 10, 600
USER_LIMIT, USER_WINDOW = 5, 900
LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
# Where a no-JS form may send the browser back to (path, optional query): nothing else.
BACK_RE = re.compile(r"^/(review|plan/(movie:radarr|series:sonarr):\d+)?(\?[A-Za-z0-9_=&%.:+-]*)?$")


def throttle_key(ip: str) -> str:
    """IPv6 clients are counted per /64 (one host usually owns the whole /64)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def fernet(secret: str) -> Fernet:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"media-vote", info=b"jellyfin-token").derive(secret.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def create_app(cfg: Config, signin: SignIn | None = None, clock: Callable[[], float] = time.time,
               user_client: Callable[[str, str], Jellyfin] | None = None) -> Flask:
    if not cfg.secret or len(cfg.secret) < 32:
        raise SystemExit("MEDIA_VOTE_SECRET is missing or shorter than 32 characters")
    app = Flask(__name__, template_folder=str(Path(__file__).parent / "templates"),
                static_folder=str(Path(__file__).parent / "static"))
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
    box = fernet(cfg.secret)
    origin = "{0.scheme}://{0.netloc}".format(urlparse(cfg.public_url))
    signin = signin or SignIn(cfg.urls["jellyfin"], cfg.admin_users)
    user_client = user_client or (lambda token, device: Jellyfin(cfg.urls["jellyfin"], token, device, allow_write=True, timeout=30))
    cache: dict[str, tuple[float, Any]] = {}

    def con():
        if "con" not in g:
            g.con = db.connect(cfg.db_path)
        return g.con

    @app.teardown_appcontext
    def _close(_exc):
        c = g.pop("con", None)
        if c is not None:
            c.close()

    def now_dt() -> datetime:
        return datetime.fromtimestamp(clock(), timezone.utc)

    # ── request plumbing ───────────────────────────────────────────────────────────────────
    def client_ip() -> str:
        ip = request.remote_addr or ""
        if ip in LOOPBACK:
            xff = request.headers.get("X-Forwarded-For", "")
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                return parts[-1]
        return ip

    def lang() -> str:
        return i18n.pick(request.cookies.get(LANG), request.headers.get("Accept-Language"))

    @app.context_processor
    def _ctx():
        lg = lang()
        return {"t": lambda key, **kw: i18n.t(lg, key, **kw), "lang": lg, "me": g.get("me"),
                "csrf": g.get("csrf", ""), "cfg": cfg, "human": human}

    @app.after_request
    def _headers(resp: Response) -> Response:
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'; form-action 'self'; base-uri 'none'; object-src 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["X-Frame-Options"] = "DENY"
        if "Cache-Control" not in resp.headers:
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def same_origin() -> bool:
        o = request.headers.get("Origin")
        if o:
            return o == origin
        ref = request.headers.get("Referer")
        return bool(ref) and (ref == origin or ref.startswith(origin + "/"))

    def set_cookie(resp: Response, name: str, value: str, max_age: int | None) -> None:
        resp.set_cookie(name, value, max_age=max_age, secure=True, httponly=True, samesite="Lax", path="/")

    # ── sessions ───────────────────────────────────────────────────────────────────────────
    def load_session() -> dict | None:
        raw = request.cookies.get(COOKIE)
        if not raw or len(raw) > 100:
            return None
        row = con().execute("SELECT * FROM sessions WHERE id_hash=?", (sha(raw),)).fetchone()
        if row is None:
            return None
        t = clock()
        if row["expires_at"] < t or (row["is_admin"] and row["last_seen"] < t - cfg.admin_idle_hours * 3600):
            end_session(row)
            return None
        token = None
        if not row["privileged"]:
            try:
                token = box.decrypt(row["token_enc"].encode()).decode()
            except InvalidToken:
                return None
        if t - row["last_seen"] > 60:
            con().execute("UPDATE sessions SET last_seen=? WHERE id_hash=?", (t, row["id_hash"]))
        return {"id_hash": row["id_hash"], "user_id": row["user_id"], "name": row["user_name"],
                "is_admin": bool(row["is_admin"]), "privileged": bool(row["privileged"]), "token": token,
                "device_id": row["device_id"], "csrf": row["csrf"]}

    def end_session(row) -> None:
        if not row["privileged"]:
            try:
                token = box.decrypt(row["token_enc"].encode()).decode()
                signin.logout(token, row["device_id"])
            except (InvalidToken, Exception):  # noqa: BLE001 - best effort; the jobs revoke the device
                con().execute("INSERT OR IGNORE INTO expired_devices(device_id, at) VALUES (?, ?)",
                              (row["device_id"], clock()))
        con().execute("DELETE FROM sessions WHERE id_hash=?", (row["id_hash"],))

    def start_session(ident: Identity) -> Response:
        raw = secrets.token_urlsafe(32)
        t = clock()
        token_enc = ""
        if ident.privileged:
            # The jobs apply queued votes only for users who signed in like this.
            con().execute("INSERT OR REPLACE INTO privileged_signins(user_id, at) VALUES (?, ?)", (ident.user_id, t))
            # Could delete media in Jellyfin: never keep this token. Revoke it now.
            try:
                signin.logout(ident.token, ident.device_id)
            except Exception:  # noqa: BLE001 - the jobs revoke the device later
                con().execute("INSERT OR IGNORE INTO expired_devices(device_id, at) VALUES (?, ?)", (ident.device_id, t))
        else:
            token_enc = box.encrypt(ident.token.encode()).decode()
        con().execute(
            "INSERT INTO sessions(id_hash, user_id, user_name, is_admin, token_enc, device_id, csrf, created_at,"
            " last_seen, expires_at, privileged) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (sha(raw), ident.user_id, ident.name, 1 if ident.is_admin else 0, token_enc,
             ident.device_id, secrets.token_urlsafe(24), t, t, t + cfg.session_days * 86400,
             1 if ident.privileged else 0))
        resp = redirect(url_for("review" if ident.is_admin and request.args.get("next") == "review" else "home"), 303)
        set_cookie(resp, COOKIE, raw, cfg.session_days * 86400)
        resp.delete_cookie(PRE, path="/", secure=True, httponly=True, samesite="Lax")
        return resp

    def login_required(admin: bool = False):
        def deco(fn):
            @wraps(fn)
            def wrapper(*a, **kw):
                s = load_session()
                if s is None:
                    if request.method == "POST" or request.path.startswith("/poster/"):
                        abort(401)
                    return redirect(url_for("login", next="review" if admin else None))
                if admin and not s["is_admin"]:
                    abort(403)
                g.me, g.csrf = s, s["csrf"]
                if request.method == "POST":
                    if not same_origin():
                        abort(403)
                    sent = request.form.get("csrf") or request.headers.get("X-CSRF-Token") or ""
                    if not hmac.compare_digest(sent, s["csrf"]):
                        abort(403)
                return fn(*a, **kw)
            return wrapper
        return deco

    def done(message: str = "") -> Response:
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": True, "message": message or i18n.t(lang(), "done")})
        return redirect(safe_back(request.form.get("back") or request.referrer), 303)

    def safe_back(back: str | None) -> str:
        """Only our own pages: an absolute URL must be on our origin, and what remains must match
        BACK_RE (no "//host", no backslashes, no other paths)."""
        if back and back.startswith(origin + "/"):
            back = back[len(origin):]
        if back and BACK_RE.match(back):
            return back
        return url_for("home")

    # ── sign-in ────────────────────────────────────────────────────────────────────────────
    def pre_token() -> tuple[str, bool]:
        raw = request.cookies.get(PRE)
        if raw and 20 <= len(raw) <= 100:
            return raw, False
        return secrets.token_urlsafe(32), True

    def pre_csrf(raw: str) -> str:
        return hmac.new(cfg.secret.encode(), b"login:" + raw.encode(), "sha256").hexdigest()

    def throttled(bucket: str, k: str, limit: int, window: int) -> bool:
        n = con().execute("SELECT COUNT(*) FROM throttle WHERE bucket=? AND k=? AND at>?", (bucket, k, clock() - window)).fetchone()[0]
        return n >= limit

    def note(bucket: str, k: str) -> None:
        con().execute("INSERT INTO throttle(bucket, k, at) VALUES (?,?,?)", (bucket, k, clock()))

    def login_page(error: str | None = None, status: int = 200, code: str | None = None):
        raw, fresh = pre_token()
        g.csrf = pre_csrf(raw)
        resp = make_response(render_template("login.html", error=error, code=code, nxt=request.args.get("next")), status)
        if fresh:
            set_cookie(resp, PRE, raw, 900)
        return resp

    def check_pre() -> str:
        raw = request.cookies.get(PRE) or ""
        if not raw or not same_origin() or not hmac.compare_digest(request.form.get("csrf", ""), pre_csrf(raw)):
            abort(403)
        return raw

    @app.get("/login")
    def login():
        if load_session():
            return redirect(url_for("home"))
        raw = request.cookies.get(PRE)
        code = None
        if raw:
            row = con().execute("SELECT code FROM pending_logins WHERE id_hash=?", (sha(raw),)).fetchone()
            code = row["code"] if row else None
        return login_page(code=code)

    @app.post("/login/password")
    def login_password():
        check_pre()
        ip = throttle_key(client_ip())
        username = (request.form.get("username") or "").strip()[:128]
        password = request.form.get("password") or ""
        ukey = username.lower()
        if throttled("ip", ip, IP_LIMIT, IP_WINDOW):
            return login_page(i18n.t(lang(), "too_many"), 429)
        if throttled("user", ukey, USER_LIMIT, USER_WINDOW):
            return login_page(i18n.t(lang(), "too_many_user"), 429)
        note("ip", ip)
        try:
            if not username or not password:
                raise AuthFailed("empty")
            ident = signin.password(username, password)
        except (AuthFailed, HttpError):
            note("user", ukey)
            return login_page(i18n.t(lang(), "login_failed"), 401)
        return start_session(ident)

    @app.post("/login/qc")
    def login_qc():
        raw = check_pre()
        ip = throttle_key(client_ip())
        if throttled("ip", ip, IP_LIMIT, IP_WINDOW):
            return login_page(i18n.t(lang(), "too_many"), 429)
        note("ip", ip)
        try:
            code, secret, device = signin.quick_connect_start()
        except (AuthFailed, HttpError):
            return login_page(i18n.t(lang(), "login_failed"), 401)
        con().execute("INSERT OR REPLACE INTO pending_logins(id_hash, secret_enc, code, device_id, created_at) VALUES (?,?,?,?,?)",
                      (sha(raw), box.encrypt(secret.encode()).decode(), code, device, clock()))
        return redirect(url_for("login"), 303)

    def qc_poll() -> tuple[str, Identity | None]:
        raw = request.cookies.get(PRE) or ""
        row = con().execute("SELECT * FROM pending_logins WHERE id_hash=?", (sha(raw),)).fetchone() if raw else None
        if row is None or row["created_at"] < clock() - 600:
            return "expired", None
        try:
            ident = signin.quick_connect_poll(box.decrypt(row["secret_enc"].encode()).decode(), row["device_id"])
        except (AuthFailed, HttpError, InvalidToken):
            con().execute("DELETE FROM pending_logins WHERE id_hash=?", (row["id_hash"],))
            return "expired", None
        if ident is None:
            return "pending", None
        con().execute("DELETE FROM pending_logins WHERE id_hash=?", (row["id_hash"],))
        return "ok", ident

    @app.get("/login/qc/status")
    def login_qc_status():
        if not same_origin() and request.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
            abort(403)
        st, ident = qc_poll()
        if ident is None:
            return jsonify({"state": st})
        resp = start_session(ident)
        out = jsonify({"state": "ok", "next": resp.headers["Location"]})
        for c in resp.headers.getlist("Set-Cookie"):
            out.headers.add("Set-Cookie", c)
        return out

    @app.post("/login/qc/check")
    def login_qc_check():
        check_pre()
        st, ident = qc_poll()
        if ident is not None:
            return start_session(ident)
        if st == "expired":
            return login_page(i18n.t(lang(), "qc_expired"), 401)
        return redirect(url_for("login"), 303)

    @app.post("/logout")
    @login_required()
    def logout():
        row = con().execute("SELECT * FROM sessions WHERE id_hash=?", (g.me["id_hash"],)).fetchone()
        if row:
            end_session(row)
        resp = redirect(url_for("login"), 303)
        resp.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="Lax")
        return resp

    @app.get("/lang/<code>")
    def set_lang(code: str):
        if code not in i18n.LANGS:
            abort(404)
        resp = redirect(request.referrer if request.referrer and request.referrer.startswith(origin + "/") else url_for("home"), 303)
        resp.set_cookie(LANG, code, max_age=365 * 86400, secure=True, httponly=True, samesite="Lax", path="/")
        return resp

    @app.get("/healthz")
    def healthz():
        con().execute("SELECT 1")
        return "ok"

    # ── home ───────────────────────────────────────────────────────────────────────────────
    def leaving_soon(uid: str) -> list[dict]:
        out = []
        rows = con().execute(
            "SELECT t.*, a.approved_at FROM titles t JOIN approvals a ON a.key=t.key AND a.used_at IS NULL "
            "WHERE t.state IN ('approved','held','deleting') ORDER BY a.grace_end").fetchall()
        mine = {r["key"] for r in con().execute("SELECT key FROM claims WHERE user_id=? AND released_at IS NULL", (uid,))}
        for r in rows:
            card = json.loads(r["card"] or "{}")
            out.append({"key": r["key"], "title": r["title"], "year": r["year"], "poster": card.get("poster"),
                        "days": rules.days_left(db.from_ts(r["approved_at"]), cfg.grace_days, now_dt()),
                        "likes": card.get("likes", 0), "dislikes": card.get("dislikes", 0),
                        "claimed": r["key"] in mine, "deleting": r["state"] == "deleting"})
        return out

    def user_state(uid: str) -> dict:
        r = con().execute("SELECT data FROM user_state WHERE user_id=?", (uid,)).fetchone()
        data = json.loads(r["data"]) if r else {"prompts": []}
        answered = con().execute("SELECT req_ident, claim_id, at FROM answers WHERE user_id=?", (uid,)).fetchall()
        released = {r["id"] for r in con().execute("SELECT id FROM claims WHERE user_id=? AND released_at IS NOT NULL", (uid,))}
        snap_at = None
        if r:
            snap_at = con().execute("SELECT updated_at FROM user_state WHERE user_id=?", (uid,)).fetchone()["updated_at"]
        done_req = {a["req_ident"] for a in answered if a["req_ident"] and (not snap_at or a["at"] >= snap_at)}
        done_claim = {a["claim_id"] for a in answered if a["claim_id"] is not None and (not snap_at or a["at"] >= snap_at)}
        now = now_dt()
        later = {r["ident"] for r in con().execute("SELECT ident, until FROM prompt_later WHERE user_id=?", (uid,))
                 if db.from_ts(r["until"]) > now}
        data["prompts"] = [p for p in data.get("prompts", [])
                           if not (p.get("req_ident") in done_req or p.get("claim_id") in done_claim
                                   or p.get("claim_id") in released or prompt_ident(p) in later)]
        return data

    def prompt_ident(p: dict) -> str:
        return f"req:{p['req_ident']}" if p.get("req_ident") else f"claim:{p.get('claim_id')}"

    def put_away(uid: str, ident: str) -> None:
        now = now_dt()
        con().execute("INSERT OR REPLACE INTO prompt_later(user_id, ident, until, at) VALUES (?,?,?,?)",
                      (uid, ident, db.ts(now + timedelta(days=LATER_DAYS)), db.ts(now)))

    def queued_votes(uid: str) -> dict[str, bool | None]:
        """The latest vote per item this user made through the queue (privileged users)."""
        out: dict[str, bool | None] = {}
        for r in con().execute("SELECT item_id, value FROM rating_queue WHERE user_id=? ORDER BY id", (uid,)):
            out[r["item_id"]] = None if r["value"] == "clear" else r["value"] == "like"
        return out

    def watched(me: dict) -> list[dict]:
        if me["privileged"]:
            items = [dict(i) for i in user_state(me["user_id"]).get("watched", [])]
            votes = queued_votes(me["user_id"])
            for i in items:
                if i["id"] in votes:
                    i["likes"] = votes[i["id"]]
            return items
        hit = cache.get(me["user_id"])
        if hit and hit[0] > clock() - 60:
            return hit[1]
        jf = user_client(me["token"], me["device_id"])
        base = {"userId": me["user_id"], "Recursive": "true", "Filters": "IsPlayed", "SortBy": "DatePlayed",
                "SortOrder": "Descending", "EnableImageTypes": "None", "Fields": "ProductionYear"}
        movies = jf.items({**base, "IncludeItemTypes": "Movie"})
        eps = jf.items({**base, "IncludeItemTypes": "Episode"})
        last: dict[str, str] = {}
        for e in eps:
            sid = e.get("SeriesId")
            lp = (e.get("UserData") or {}).get("LastPlayedDate") or ""
            if sid and lp > last.get(sid, ""):
                last[sid] = lp
        series = jf.items_by_ids(list(last), {"userId": me["user_id"], "EnableImageTypes": "None", "Fields": "ProductionYear"})
        out = []
        for m in movies:
            ud = m.get("UserData") or {}
            out.append({"id": m["Id"], "name": m.get("Name"), "year": m.get("ProductionYear"), "type": "Movie",
                        "last": ud.get("LastPlayedDate") or "", "likes": ud.get("Likes")})
        for s in series:
            ud = s.get("UserData") or {}
            out.append({"id": s["Id"], "name": s.get("Name"), "year": s.get("ProductionYear"), "type": "Series",
                        "last": last.get(s["Id"], ""), "likes": ud.get("Likes")})
        out.sort(key=lambda x: x["last"], reverse=True)
        cache[me["user_id"]] = (clock(), out)
        return out

    @app.get("/")
    @login_required()
    def home():
        me = g.me
        tab = request.args.get("tab", "unrated")
        page = max(0, int(request.args.get("page", "0") or 0))
        skipped = {r["item_id"] for r in con().execute("SELECT item_id FROM skips WHERE user_id=?", (me["user_id"],))}
        error = None
        try:
            items = watched(me)
        except HttpError:
            items, error = [], i18n.t(lang(), "error")
        if tab == "rated":
            items = [i for i in items if i["likes"] is not None or i["id"] in skipped]
        else:
            tab = "unrated"
            items = [i for i in items if i["likes"] is None and i["id"] not in skipped]
        for i in items:
            i["skipped"] = i["id"] in skipped
        pending_votes = me["privileged"] and con().execute(
            "SELECT 1 FROM rating_queue WHERE user_id=? AND done_at IS NULL LIMIT 1", (me["user_id"],)).fetchone()
        return render_template("home.html", prompts=user_state(me["user_id"])["prompts"], pending_votes=pending_votes,
                               leaving=leaving_soon(me["user_id"]), items=items[page * PAGE:(page + 1) * PAGE],
                               more=len(items) > (page + 1) * PAGE, page=page, tab=tab, error=error)

    @app.post("/rate")
    @login_required()
    def rate():
        me = g.me
        item = request.form.get("item", "")
        value = request.form.get("value", "")
        if not ITEM_ID.match(item) or value not in ("like", "dislike", "clear", "skip", "unskip"):
            abort(400)
        if value == "skip":
            con().execute("INSERT OR REPLACE INTO skips(user_id, item_id, at) VALUES (?,?,?)", (me["user_id"], item, db.ts(now_dt())))
        elif value == "unskip":
            con().execute("DELETE FROM skips WHERE user_id=? AND item_id=?", (me["user_id"], item))
        else:
            message = write_vote(me, item, value)
            if value != "clear":
                mark_claims_rated(me["user_id"], item)
            if value == "like":
                cancel_for_item(item, f"{me['name']} liked it")
            cache.pop(me["user_id"], None)
            return done(message)
        cache.pop(me["user_id"], None)
        return done()

    def write_vote(me: dict, item: str, value: str) -> str:
        """Likes go to Jellyfin with the user's own token; for users whose token the web may not
        keep they are queued and applied by the jobs' sync within minutes."""
        if me["privileged"]:
            con().execute("INSERT INTO rating_queue(user_id, item_id, value, created_at) VALUES (?,?,?,?)",
                          (me["user_id"], item, value, db.ts(now_dt())))
            return i18n.t(lang(), "queued")
        jf = user_client(me["token"], me["device_id"])
        try:
            if value == "clear":
                jf.clear_rating(item)
            else:
                jf.set_rating(item, value == "like")
        except HttpError:
            abort(502)
        return ""

    def mark_claims_rated(uid: str, item: str) -> None:
        """A rating on the site after a keep-claim releases the claim (rules.claim_protection)."""
        for r in con().execute("SELECT c.id, t.card FROM claims c JOIN titles t ON t.key=c.key "
                               "WHERE c.user_id=? AND c.released_at IS NULL AND c.rated_at IS NULL", (uid,)).fetchall():
            if item in json.loads(r["card"] or "{}").get("items", []):
                con().execute("UPDATE claims SET rated_at=? WHERE id=?", (db.ts(now_dt()), r["id"]))

    def cancel_for_item(item: str, reason: str) -> None:
        """A like on a Leaving-soon title cancels it right away (the daily check would anyway)."""
        for r in con().execute("SELECT key, card FROM titles WHERE state IN ('approved','held')").fetchall():
            if item in json.loads(r["card"] or "{}").get("items", []):
                with db.tx(con()):
                    db.cancel(con(), r["key"], g.me["name"], reason, now_dt())

    @app.post("/like")
    @login_required()
    def like_leaving():
        key = request.form.get("key", "")
        if not KEY_RE.match(key):
            abort(400)
        row = db.title(con(), key)
        if row is None or row["state"] not in db.ACTIVE:
            abort(409)
        items = json.loads(row["card"] or "{}").get("items", [])
        if not items:
            abort(409)
        message = write_vote(g.me, items[0], "like")
        mark_claims_rated(g.me["user_id"], items[0])
        cache.pop(g.me["user_id"], None)
        if row["state"] in ("approved", "held"):
            with db.tx(con()):
                db.cancel(con(), key, g.me["name"], f"{g.me['name']} liked it", now_dt())
        return done(message)

    @app.post("/claim")
    @login_required()
    def claim():
        key = request.form.get("key", "")
        if not KEY_RE.match(key):
            abort(400)
        me = g.me
        with db.tx(con()):
            row = db.title(con(), key)
            if row is None or row["state"] not in ("approved", "held"):
                # `deleting`: too late for a claim (a like still goes to Jellyfin and is re-read).
                abort(409)
            con().execute("INSERT OR IGNORE INTO claims(key, user_id, user_name, created_at) VALUES (?,?,?,?)",
                          (key, me["user_id"], me["name"], db.ts(now_dt())))
            db.event(con(), key, me["name"], "claim", {"user_id": me["user_id"]})
            db.cancel(con(), key, me["name"], f"{me['name']} still wants to watch it", now_dt())
        return done()

    @app.post("/answer")
    @login_required()
    def answer():
        me = g.me
        ans = request.form.get("answer")
        if ans not in ("yes", "no", "later"):
            abort(400)
        ident, cid = request.form.get("req_ident"), request.form.get("claim_id")
        prompts = user_state(me["user_id"])["prompts"]
        with db.tx(con()):
            if ident:
                # Only the requester's own prompt; keyed by the request's full identity.
                p = next((p for p in prompts if p.get("req_ident") == ident), None)
                if p is None:
                    abort(404)
                if ans == "later":  # not an answer: hidden for LATER_DAYS, protection unchanged
                    put_away(me["user_id"], prompt_ident(p))
                else:
                    con().execute("INSERT INTO answers(req_ident, request_id, key, user_id, answer, at) VALUES (?,?,?,?,?,?)",
                                  (ident, p["request_id"], p["key"], me["user_id"], ans, db.ts(now_dt())))
            elif cid and cid.isdigit():
                row = con().execute("SELECT * FROM claims WHERE id=? AND user_id=? AND released_at IS NULL",
                                    (int(cid), me["user_id"])).fetchone()
                if row is None:
                    abort(404)
                if ans == "later":
                    put_away(me["user_id"], f"claim:{int(cid)}")
                else:
                    con().execute("INSERT INTO answers(claim_id, key, user_id, answer, at) VALUES (?,?,?,?,?)",
                                  (int(cid), row["key"], me["user_id"], ans, db.ts(now_dt())))
                if ans == "no":
                    con().execute("UPDATE claims SET released_at=?, release_reason='answered no' WHERE id=?",
                                  (db.ts(now_dt()), int(cid)))
            else:
                abort(400)
            db.event(con(), None, me["name"], f"answer:{ans}", {"req_ident": ident, "claim_id": cid, "user_id": me["user_id"]})
        return done()

    # .jpg whatever the format is (the Content-Type says it): log-based crawl detection (CrowdSec) tells
    # images from pages by the extension, and a page full of posters would get its visitor banned.
    @app.get("/poster/<item>.jpg")
    @login_required()
    def poster(item: str):
        if not ITEM_ID.match(item):
            abort(404)
        try:
            # Jellyfin serves images without auth; with a token when we have one.
            client = user_client(g.me["token"], g.me["device_id"]) if g.me["token"] else \
                Jellyfin(cfg.urls["jellyfin"], None, "media-vote-web", timeout=30)
            body, ctype = client.image(item, 300)
        except (HttpError, ValueError):
            abort(404)
        if not ctype.startswith("image/"):
            abort(404)
        resp = make_response(body)
        resp.headers["Content-Type"] = ctype
        resp.headers["Cache-Control"] = "private, max-age=86400"
        return resp

    # ── review (admin) ─────────────────────────────────────────────────────────────────────
    @app.get("/review")
    @login_required(admin=True)
    def review():
        c = con()
        reason = request.args.get("reason", "")
        library = request.args.get("library", "")
        requester = request.args.get("requester", "")
        page = max(0, int(request.args.get("page", "0") or 0))
        cands = []
        for r in c.execute("SELECT * FROM titles WHERE state='candidate'").fetchall():
            card = json.loads(r["card"] or "{}")
            if reason and not any(x.split(":")[0] == reason for x in card.get("reasons", [])):
                continue
            if library and library not in card.get("libraries", []):
                continue
            if requester and not any((q.get("user") or "") == requester for q in card.get("requests", [])):
                continue
            cands.append({**dict(r), "card": card})
        cands.sort(key=lambda x: (-(x["card"].get("freed_eventually") or 0), -(x["card"].get("size") or 0)))
        libraries = sorted({lib for r in c.execute("SELECT card FROM titles WHERE state='candidate'")
                            for lib in json.loads(r["card"] or "{}").get("libraries", [])})
        leaving = []
        for r in c.execute("SELECT t.*, a.approved_at, a.approved_by, a.grace_end, a.needs_release, "
                           "a.dry_run AS approval_dry FROM titles t JOIN approvals a "
                           "ON a.key=t.key AND a.used_at IS NULL WHERE t.state IN ('approved','held','deleting') "
                           "ORDER BY a.grace_end").fetchall():
            leaving.append({**dict(r), "card": json.loads(r["card"] or "{}"),
                            "days": rules.days_left(db.from_ts(r["approved_at"]), cfg.grace_days, now_dt())})
        cancelled = [dict(r) for r in c.execute(
            "SELECT key, title, year, reason, state_at FROM titles WHERE state='cancelled' ORDER BY state_at DESC LIMIT 50")]
        deleted = [dict(r) for r in c.execute(
            "SELECT d.id, d.key, d.finished_at, d.dry_run, d.outcome, t.title, t.year, t.state, t.dry_run AS title_dry "
            "FROM deletions d JOIN titles t ON t.key=d.key WHERE d.outcome IN ('deleted','dry-run') "
            "ORDER BY d.id DESC LIMIT 50")]
        runs = [dict(r) for r in c.execute("SELECT * FROM job_runs ORDER BY id DESC LIMIT 15")]
        tq = [dict(r) for r in c.execute("SELECT * FROM torrent_queue WHERE done_at IS NULL ORDER BY id")]
        protected = db.get_snapshot(c, "protected", {"titles": [], "unresolved": [], "owner_released_by_played": 0})
        released = {r["req_ident"] for r in c.execute("SELECT req_ident FROM releases")}
        unmanaged = db.get_snapshot(c, "unmanaged", {"entities": [], "items": [], "ambiguous": []})
        requesters = sorted({q.get("user") or "" for x in cands for q in x["card"].get("requests", [])} - {""})
        return render_template(
            "review.html", cands=cands[page * PAGE:(page + 1) * PAGE], total=len(cands), page=page,
            more=len(cands) > (page + 1) * PAGE, reason=reason, library=library, requester=requester,
            libraries=libraries, requesters=requesters, leaving=leaving, cancelled=cancelled, deleted=deleted,
            runs=runs, tq=tq, protected=protected, released=released, unmanaged=unmanaged)

    @app.post("/review/action")
    @login_required(admin=True)
    def review_action():
        keys = request.form.getlist("key")
        if len(keys) != 1 or not KEY_RE.match(keys[0]):
            abort(400)  # one title per click, always
        key, action, me, now = keys[0], request.form.get("action"), g.me, now_dt()
        c = con()
        try:
            if action == "approve":
                db.approve(c, key, me["user_id"], me["name"], cfg.grace_days, now, dry_run=cfg.dry_run)
            else:
                with db.tx(c):
                    if action == "skip":
                        db.transition(c, key, "snoozed", me["name"], "skipped", now, expect={"candidate"},
                                      snooze_until=db.ts(rules.months_after(now, cfg.months)))
                    elif action == "exempt":
                        db.transition(c, key, "exempt", me["name"], "exempt", now)
                    elif action == "unexempt":
                        db.transition(c, key, "withdrawn", me["name"], "exemption removed", now, expect={"exempt"})
                    elif action == "cancel":
                        if not db.cancel(c, key, me["name"], "cancelled by the owner", now):
                            abort(409)
                    elif action == "resume":
                        # An interrupted deletion: the owner checked the arr and the files.
                        db.resume(c, key, me["name"], now)
                    elif action == "reset":
                        row = db.title(c, key)
                        if row is None or row["state"] != "deleted" or not row["dry_run"]:
                            abort(409)
                        db.transition(c, key, "withdrawn", me["name"], "dry-run result reset", now, expect={"deleted"})
                    else:
                        abort(400)
        except db.TooLate:
            return too_late()
        except db.StateError:
            abort(409)
        return done()

    def too_late() -> Response:
        msg = i18n.t(lang(), "too_late")
        if request.headers.get("X-Requested-With") == "fetch":
            return make_response(jsonify({"ok": False, "message": msg}), 409)
        return make_response(msg, 409)

    @app.post("/review/release")
    @login_required(admin=True)
    def review_release():
        """The owner's explicit release of ONE request that could not be resolved to exactly one
        title or to a Jellyfin user (it protects every title it could mean until then)."""
        ident = request.form.get("req_ident", "")
        prot = db.get_snapshot(con(), "protected", {"titles": []})
        hits = [p for p in prot["titles"] if p.get("request_ident") == ident
                and p.get("kind") in ("request_ambiguous", "request_unresolved")]
        if not ident or not hits:
            abort(404)
        with db.tx(con()):
            con().execute("INSERT OR IGNORE INTO releases(req_ident, request_id, by_id, by_name, at, note) VALUES (?,?,?,?,?,?)",
                          (ident, hits[0].get("request_id"), g.me["user_id"], g.me["name"], db.ts(now_dt()),
                           f"{hits[0].get('kind')} released by the owner"))
            db.event(con(), None, g.me["name"], "release:request", {"req_ident": ident,
                                                                  "titles": sorted({h["key"] for h in hits})})
        return done()

    @app.get("/plan/<key>")
    @login_required(admin=True)
    def plan(key: str):
        if not KEY_RE.match(key):
            abort(404)
        row = con().execute("SELECT * FROM plans WHERE key=?", (key,)).fetchone()
        t = db.title(con(), key)
        manifests = [json.loads(r["manifest"]) for r in con().execute(
            "SELECT manifest FROM deletions WHERE key=? AND manifest IS NOT NULL ORDER BY id DESC", (key,))]
        events = [dict(r) for r in con().execute("SELECT * FROM events WHERE key=? ORDER BY id DESC LIMIT 50", (key,))]
        return render_template("plan.html", key=key, title=t, plan=json.loads(row["plan"]) if row else None,
                               computed=row["computed_at"] if row else None, manifests=manifests, events=events)

    return app


def human(n: Any) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1000
    return f"{n:.1f} TB"


def serve(cfg: Config) -> None:
    from waitress import serve as wserve

    app = create_app(cfg)
    wserve(app, host=cfg.listen, port=cfg.port, threads=8, ident="media-vote")
