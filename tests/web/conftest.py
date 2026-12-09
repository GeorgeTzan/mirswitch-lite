"""Shared fixtures for the web app tests. Passwords are generated per test run, never stored."""
import secrets
from pathlib import Path

import pytest

REPO = str(Path(__file__).resolve().parents[2])
ORIGIN = "https://testserver"
UNSAFE = {"Origin": ORIGIN, "X-Requested-With": "mirweb"}
COOKIE = "__Host-mirweb"  # Settings.cookie with secure_cookies (the default)


def ws_headers(client) -> dict:
    """WebSocket handshake headers: the TestClient connects over ws://, where it does not
    send the Secure session cookie by itself."""
    return {"Origin": ORIGIN, "Cookie": f"{COOKIE}={client.cookies[COOKIE]}"}


@pytest.fixture
def make_app(tmp_path):
    """make() -> (app, password of user 'alice'); keyword arguments go to Settings. Every
    app of one test shares the users file and alice's password (a new password would end
    the other apps' sessions)."""
    from mirweb import auth
    from mirweb.app import Settings, create_app
    users = tmp_path / "users.json"
    pw = secrets.token_urlsafe(16)
    auth.UserStore(str(users)).add("alice", pw)

    def make(**kw):
        kw.setdefault("repo_root", REPO)
        settings = Settings(users_path=str(users), audit_path=str(tmp_path / "audit.jsonl"), **kw)
        return create_app(settings), pw
    return make


@pytest.fixture
def client(make_app):
    """A TestClient logged in as alice."""
    from fastapi.testclient import TestClient
    app, pw = make_app()
    c = TestClient(app, base_url=ORIGIN)
    r = c.post("/api/login", json={"user": "alice", "password": pw}, headers=UNSAFE)
    assert r.status_code == 204
    return c


@pytest.fixture(autouse=True)
def _no_real_counterpoll(monkeypatch):
    """Deploy/reset jobs enable port counters with docker exec; tests never reach docker."""
    from mirweb import lab
    monkeypatch.setattr(lab, "_counterpoll", lambda container: None)
    monkeypatch.setattr(lab, "STATUS_CACHE_S", 0.0)  # tests change what runs between calls


@pytest.fixture
def deployed(monkeypatch):
    """deployed([("fab", "mir"), ("fbb", "vs")]): those fabrics' four switches run (mlab's
    container listing and status faked); call again to change what runs."""
    from mlab import cli
    running: list = []

    def rows():
        out = []
        for name, plat in running:
            for n in ("spine1", "spine2", "leaf1", "leaf2"):
                out.append({"name": f"{name}-{plat}-{n}", "state": "running", "topo": name,
                            "platform": plat, "role": "switch"})
        return out

    def status(topo, platform=None):
        up = {r["name"] for r in rows()}
        return {"switches": {s.name: "running" if cli.cname(topo, platform, s.name) in up
                             else "missing" for s in topo.switches}, "hosts": {}}
    monkeypatch.setattr(cli, "labelled_containers", rows)
    monkeypatch.setattr(cli, "status", status)

    def set_(fabrics):
        running[:] = list(fabrics)
    return set_
