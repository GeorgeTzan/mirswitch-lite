"""Login, sessions, origin checks, password hashing, users file, audit."""
import base64
import json
import os
import re
import stat

import pytest
from fastapi.testclient import TestClient

from mirweb import auth
from tests.web.conftest import COOKIE, ORIGIN, UNSAFE, ws_headers


def _login(c, pw, user="alice", headers=UNSAFE):
    return c.post("/api/login", json={"user": user, "password": pw}, headers=headers)


def test_login_ok_sets_secure_cookie(make_app):
    app, pw = make_app()
    c = TestClient(app, base_url=ORIGIN)
    r = _login(c, pw)
    assert r.status_code == 204
    cookies = r.headers.get_list("set-cookie")
    assert len(cookies) == 1
    m = re.fullmatch(r"__Host-mirweb=([A-Za-z0-9_-]+); HttpOnly; Secure; SameSite=Strict; Path=/",
                     cookies[0])
    assert m, cookies[0]
    assert len(base64.urlsafe_b64decode(m.group(1) + "=")) == 32  # 32 random bytes
    assert c.get("/api/me").json() == {"user": "alice"}


def test_login_without_secure_cookies_for_plain_http_dev(make_app):
    app, pw = make_app(secure_cookies=False)
    r = _login(TestClient(app, base_url=ORIGIN), pw)
    parts = r.headers["set-cookie"].split("; ")
    assert "Secure" not in parts and parts[0].startswith("mirweb=")  # __Host- needs Secure


def test_login_bad_password_401(make_app):
    app, pw = make_app()
    c = TestClient(app, base_url=ORIGIN)
    assert _login(c, pw + "x").status_code == 401
    assert _login(c, pw, user="bob").status_code == 401  # no such user
    assert "set-cookie" not in _login(c, pw + "x").headers
    assert c.get("/api/me").status_code == 401


def test_login_rate_limited_after_5(make_app):
    app, pw = make_app()
    c = TestClient(app, base_url=ORIGIN)
    for _ in range(5):
        assert _login(c, "wrong").status_code == 401
    assert _login(c, pw).status_code == 429  # even the right password: 5 failures per 10 min
    # per (IP, user): another user name from the same IP is not blocked
    assert _login(c, "wrong", user="bob").status_code == 401


def test_login_limit_refills_after_10_min(make_app, monkeypatch):
    from mirweb import limits
    t = [1000.0]
    monkeypatch.setattr(limits, "now", lambda: t[0])
    app, pw = make_app()
    c = TestClient(app, base_url=ORIGIN)
    for _ in range(5):
        _login(c, "wrong")
    assert _login(c, pw).status_code == 429
    t[0] += 600
    assert _login(c, pw).status_code == 204


def _fill(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def _all_routes(routes, prefix=""):
    """Every route, including those of included routers (FastAPI 0.165 keeps them behind
    an _IncludedRouter wrapper in app.routes)."""
    for r in routes:
        inner = getattr(r, "original_router", None)
        if inner is not None:
            yield from _all_routes(inner.routes, prefix + r.include_context.prefix)
        elif hasattr(r, "path"):
            r.full_path = prefix + r.path
            yield r


def test_every_route_requires_auth(make_app):
    """Every route but /login and /api/login: 401 (API), 303 to /login (pages), a refused
    handshake (WebSockets). The guard is default-deny, so this holds for routes added later."""
    from fastapi.routing import APIRoute, APIWebSocketRoute
    from starlette.websockets import WebSocketDisconnect
    app, _ = make_app()
    c = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    checked = ws_checked = 0
    for route in _all_routes(app.routes):
        path = route.full_path
        if isinstance(route, APIWebSocketRoute):
            with pytest.raises(WebSocketDisconnect) as e:
                with c.websocket_connect(_fill(path), headers={"Origin": ORIGIN}) as ws:
                    ws.receive_json()
            assert e.value.code == 4401, path
            ws_checked += 1
            continue
        if not isinstance(route, APIRoute) or path in ("/login", "/api/login"):
            continue
        for method in route.methods:
            r = c.request(method, _fill(path), headers=UNSAFE, json={})
            want = 401 if path.startswith("/api/") or method != "GET" else 303
            assert r.status_code == want, (method, path, r.status_code)
            checked += 1
    assert checked >= 12 and ws_checked >= 2  # /api/*, "/", the console and fault sockets
    assert c.get("/api/nosuch").status_code == 401  # unknown API paths too
    assert c.get("/figures/x.png").status_code == 303  # and unknown pages


def test_guard_is_default_deny_for_routes_added_later(make_app):
    app, _ = make_app()
    app.add_api_route("/figures/{name}", lambda name: {"secret": name})
    app.add_api_route("/other", lambda: {"ok": 1}, methods=["PUT"])
    c = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    assert c.get("/figures/a").status_code == 303
    assert c.put("/other", headers=UNSAFE).status_code == 401
    assert c.put("/other").status_code == 403  # any non-GET/HEAD/OPTIONS method is a state change


def test_public_origin_is_exact(make_app):
    app, pw = make_app(public_origin="https://lab.example.org")
    c = TestClient(app, base_url=ORIGIN)
    assert _login(c, pw).status_code == 403  # Origin = the Host header is not enough now
    ok = {"Origin": "https://lab.example.org", "X-Requested-With": "mirweb"}
    assert _login(c, pw, headers=ok).status_code == 204
    assert _login(c, pw, headers={**ok, "Origin": "http://lab.example.org"}).status_code == 403


def test_unauthenticated_body_capped(make_app):
    app, _ = make_app()
    c = TestClient(app, base_url=ORIGIN)
    big = '{"user": "alice", "password": "' + "x" * 70000 + '"}'
    r = c.post("/api/login", content=big, headers={**UNSAFE, "Content-Type": "application/json"})
    assert r.status_code == 413


def test_parallel_bad_logins_reach_check_at_most_5_times(make_app):
    import threading
    import time
    app, pw = make_app()
    calls = []

    def slow_check(name, password):
        calls.append(name)
        time.sleep(0.05)
        return False
    app.state.users.check = slow_check
    c = TestClient(app, base_url=ORIGIN)
    codes = []
    threads = [threading.Thread(target=lambda: codes.append(_login(c, "wrong").status_code))
               for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) <= 5 and codes.count(401) == len(calls) and codes.count(429) == 20 - len(calls)


def test_right_password_gives_tokens_back(make_app):
    app, pw = make_app()
    c = TestClient(app, base_url=ORIGIN)
    for _ in range(4):
        assert _login(c, "wrong").status_code == 401
    for _ in range(3):  # successes do not use up the last try
        assert _login(c, pw).status_code == 204
    assert _login(c, "wrong").status_code == 401
    assert _login(c, pw).status_code == 429


def test_scrypt_slots_full_is_503(make_app, monkeypatch):
    import threading
    from mirweb import auth as a
    app, pw = make_app()
    monkeypatch.setattr(a, "_scrypt_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(a, "SCRYPT_WAIT_S", 0.01)
    a._scrypt_slots.acquire()
    c = TestClient(app, base_url=ORIGIN)
    assert _login(c, pw).status_code == 503
    a._scrypt_slots.release()
    assert _login(c, pw).status_code == 204  # 503 does not count as a failure


def test_password_change_ends_sessions(client, tmp_path):
    assert client.get("/api/me").status_code == 200
    auth.UserStore(str(tmp_path / "users.json")).add("alice", "a-new-password-123")
    assert client.get("/api/me").status_code == 401


def test_sessions_capped_per_user_and_relogin_drops_old_token(client, make_app):
    s = client.app.state.sessions
    old = client.cookies[COOKIE]
    _, pw = make_app()
    assert _login(client, pw).status_code == 204
    assert s.get(old) is None and s.get(client.cookies[COOKIE]) == "alice"
    tokens = [s.create("alice") for _ in range(auth.SessionStore.MAX_PER_USER)]
    assert s.get(client.cookies[COOKIE]) is None  # the oldest went
    assert all(s.get(t) == "alice" for t in tokens)


def test_denials_are_audited(make_app, tmp_path):
    app, _ = make_app()
    c = TestClient(app, base_url=ORIGIN)
    c.get("/api/me")
    c.post("/api/logout", headers={"Origin": "https://evil.example", "X-Requested-With": "mirweb"})
    lines = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [(r["action"], r["result"]) for r in lines] == [
        ("deny GET /api/me", 401), ("deny POST /api/logout", 403)]


def test_logout_invalidates(client):
    token = client.cookies[COOKIE]
    sessions = client.app.state.sessions
    assert sessions.get(token) == "alice"
    r = client.post("/api/logout", headers=UNSAFE)
    assert r.status_code == 204
    assert sessions.get(token) is None  # the server-side session is gone
    # the old cookie, replayed, is refused
    c2 = TestClient(client.app, base_url=ORIGIN, cookies={COOKIE: token})
    assert c2.get("/api/me").status_code == 401
    assert c2.post("/api/logout", headers=UNSAFE).status_code == 401


def test_expired_session_rejected(client, monkeypatch):
    token = client.cookies[COOKIE]
    t0 = auth.now()
    monkeypatch.setattr(auth, "now", lambda: t0 + 28800 - 1)
    assert client.get("/api/me").status_code == 200
    monkeypatch.setattr(auth, "now", lambda: t0 + 28800 + 1)
    assert client.get("/api/me").status_code == 401
    monkeypatch.setattr(auth, "now", lambda: t0)  # back in time: still gone server-side
    assert client.app.state.sessions.get(token) is None
    assert client.get("/api/me").status_code == 401


def test_state_change_needs_origin_and_header(client):
    xrw = {"X-Requested-With": "mirweb"}
    assert client.post("/api/logout", headers=xrw).status_code == 403  # no Origin
    assert client.post("/api/logout", headers={**xrw, "Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/logout", headers={**xrw, "Origin": "null"}).status_code == 403
    assert client.post("/api/logout", headers={"Origin": ORIGIN}).status_code == 403  # no header
    assert client.post("/api/logout",
                       headers={"Origin": ORIGIN, "X-Requested-With": "XMLHttpRequest"}).status_code == 403
    assert client.get("/api/me").status_code == 200  # still logged in: nothing happened
    assert client.post("/api/logout", headers=UNSAFE).status_code == 204


def test_login_itself_needs_origin_and_header(make_app):
    app, pw = make_app()
    c = TestClient(app, base_url=ORIGIN)
    assert _login(c, pw, headers={"Origin": ORIGIN}).status_code == 403


def test_password_hash_format_and_verify():
    h = auth.hash_password("correct horse")
    m = re.fullmatch(r"scrypt\$16384\$8\$1\$([A-Za-z0-9+/=]+)\$([A-Za-z0-9+/=]+)", h)
    assert m, h
    assert len(base64.b64decode(m.group(1))) == 16
    assert auth.verify("correct horse", h)
    assert not auth.verify("correct horsE", h)
    assert h != auth.hash_password("correct horse")  # salted
    for bad in ("", "plain", "scrypt$16384$8$1$x", "scrypt$1048577$8$1$AAAA$AAAA",
                "md5$1$2$3$4$5", h.replace("scrypt$16384", "scrypt$abc")):
        assert auth.verify("correct horse", bad) is False


def test_users_file_mode_0600(tmp_path):
    p = tmp_path / "users.json"
    p.write_text("{}")
    os.chmod(p, 0o644)
    store = auth.UserStore(str(p))
    store.add("team", "pw-one-xyz")
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    store.add("prof", "pw-two-xyz")
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    data = json.loads(p.read_text())
    assert set(data) == {"team", "prof"} and all(v.startswith("scrypt$") for v in data.values())
    assert "pw-one-xyz" not in p.read_text()
    assert store.check("team", "pw-one-xyz") and not store.check("team", "pw-two-xyz")
    assert not store.check("nobody", "pw-one-xyz")
    assert not [f for f in os.listdir(tmp_path) if f != "users.json"]  # no temp file left
    with pytest.raises(ValueError):
        store.add("../x", "pw")


def test_audit_records_actions_without_passwords(make_app, tmp_path):
    app, pw = make_app()
    c = TestClient(app, base_url=ORIGIN)
    _login(c, "wrong")
    _login(c, pw)
    c.post("/api/logout", headers=UNSAFE)
    lines = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [(r["action"], r["result"]) for r in lines] == [
        ("login", "fail"), ("login", "ok"),
        ("POST /api/logout", "begin"), ("POST /api/logout", 204)]  # written before and after
    for r in lines:
        assert set(r) == {"ts", "user", "ip", "action", "args", "result"}
    assert lines[3]["user"] == "alice" and lines[1]["args"] == {"user": "alice"}
    assert pw not in (tmp_path / "audit.jsonl").read_text()
    assert stat.S_IMODE(os.stat(tmp_path / "audit.jsonl").st_mode) == 0o600


def test_action_not_run_when_audit_cannot_be_written(client, monkeypatch):
    from mirweb import audit
    s = client.app.state.sessions
    token = client.cookies[COOKIE]

    def broken(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(audit, "write", broken)
    with pytest.raises(OSError):
        client.post("/api/logout", headers=UNSAFE)
    assert s.get(token) == "alice"  # the logout did not happen


def test_pages_need_login(make_app):
    app, pw = make_app()
    c = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    r = c.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = c.get("/login")
    assert r.status_code == 200 and "<form" in r.text
    assert r.headers["content-security-policy"].startswith("default-src 'self'")


# --- smaller cases ----------------------------------------------
def test_scrypt_busy_fails_fast(make_app, monkeypatch):
    """A full set of scrypt slots answers 503 at once, not after a 2 s wait that holds a
    thread of the shared pool."""
    import threading
    import time
    from mirweb import auth as a
    assert a.SCRYPT_WAIT_S <= 0.1
    app, pw = make_app()
    monkeypatch.setattr(a, "_scrypt_slots", threading.BoundedSemaphore(1))
    a._scrypt_slots.acquire()
    try:
        c = TestClient(app, base_url=ORIGIN)
        t0 = time.monotonic()
        assert _login(c, pw).status_code == 503
        assert time.monotonic() - t0 < 0.5
    finally:
        a._scrypt_slots.release()


def test_unauthenticated_denials_audit_is_capped(make_app, tmp_path, monkeypatch):
    """Unauthenticated traffic cannot grow the audit log without bound: per IP at most
    DENY_AUDIT lines a minute, then one line says how many were left out."""
    from mirweb import app as appmod, limits
    t = [1000.0]
    monkeypatch.setattr(limits, "now", lambda: t[0])
    app, _ = make_app()
    c = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    rate = appmod.DENY_AUDIT[0]
    for _ in range(rate + 50):
        assert c.get("/api/me").status_code == 401
    lines = [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert len(lines) == rate
    t[0] += 120
    assert c.get("/").status_code == 303
    last = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert last["action"] == "deny GET /" and last["args"] == {"suppressed": 50}


def test_session_check_reads_users_file_only_when_it_changes(client, tmp_path, monkeypatch):
    """The fingerprint check on every request uses a copy cached by the file's identity
    (inode, size, mtime); a password change is still seen at once."""
    import builtins
    users = str(tmp_path / "users.json")
    opened = []
    real_open = builtins.open

    def counting_open(path, *a, **k):
        if str(path) == users:
            opened.append(path)
        return real_open(path, *a, **k)
    monkeypatch.setattr(builtins, "open", counting_open)
    for _ in range(20):
        assert client.get("/api/me").status_code == 200
    assert len(opened) <= 1
    monkeypatch.setattr(builtins, "open", real_open)
    auth.UserStore(users).add("alice", "another-password-456")
    assert client.get("/api/me").status_code == 401


def test_serve_warns_without_public_origin(monkeypatch, tmp_path, capsys):
    """Without --public-origin the Origin check trusts the Host header, and a proxy that
    sets no X-Forwarded-For turns the per-IP login limit into a global one: serve says so."""
    import uvicorn
    from mirweb import __main__ as m
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    args = ["--users", str(tmp_path / "u.json"), "serve", "--audit", str(tmp_path / "a.jsonl")]
    assert m.main(args) == 0
    err = capsys.readouterr().err
    assert "--public-origin" in err and "X-Forwarded-For" in err
    assert calls[0]["host"] == "127.0.0.1"
    assert m.main(args + ["--public-origin", "https://lab.example.org"]) == 0
    assert "--public-origin" not in capsys.readouterr().err


def test_serve_ignores_proxy_headers_unless_trusted(monkeypatch, tmp_path, capsys):
    """Behind the socat TCP forwarder every connection comes from 127.0.0.1,
    so trusting X-Forwarded-For from there lets any client pick its own address (login limits,
    audit log). Proxy headers are ignored unless --trust-proxy-headers says the proxy in front
    overwrites them."""
    import uvicorn
    from mirweb import __main__ as m
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    args = ["--users", str(tmp_path / "u.json"), "serve", "--audit", str(tmp_path / "a.jsonl"),
            "--public-origin", "https://lab.example.org"]
    assert m.main(args) == 0
    assert calls[-1]["proxy_headers"] is False and "forwarded_allow_ips" not in calls[-1]
    assert "X-Forwarded-For is ignored" in capsys.readouterr().err
    assert m.main(args + ["--trust-proxy-headers"]) == 0
    assert calls[-1]["proxy_headers"] is True and calls[-1]["forwarded_allow_ips"] == "127.0.0.1"
    assert "MUST overwrite" in capsys.readouterr().err


def test_deluser_removes_one_account_and_keeps_the_others(client, tmp_path, capsys):
    from mirweb import __main__ as m
    users = str(tmp_path / "users.json")
    auth.UserStore(users).add("bob", "bob-password-12345")
    assert m.main(["--users", users, "users"]) == 0
    assert capsys.readouterr().out.split() == ["alice", "bob"]
    assert m.main(["--users", users, "deluser", "bob"]) == 0
    assert auth.UserStore(users).names() == ["alice"]
    assert client.get("/api/me").status_code == 200  # alice's session is untouched
    assert m.main(["--users", users, "deluser", "bob"]) == 2
    assert m.main(["--users", users, "deluser", "alice"]) == 0
    assert client.get("/api/me").status_code == 401  # a removed user's session ends