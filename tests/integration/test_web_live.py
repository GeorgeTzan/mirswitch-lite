"""The web app as installed: the running service on the VM.

    .venv/bin/pytest -m integration tests/integration/test_web_live.py -v

Environment (defaults in brackets):
  MIRWEB_LIVE_URL     where the service answers          [http://127.0.0.1:8080]
  MIRWEB_LIVE_ORIGIN  the Origin the service expects     [its --public-origin from
                      /etc/mirswitch-web/web.env, else MIRWEB_LIVE_URL]
  MIRWEB_USERS        the service's users file           [/etc/mirswitch-web/users.json]
  MIRWEB_LIVE_FABRIC  "stem/platform" for the console    [fabric/vs]

A throwaway account (random name and password, generated here, never printed) is added to
the users file and removed afterwards; every other account is left as it was. The console
check needs that fabric up: when no mlab container exists the test deploys it through the
API and clears the lab at the end; when another lab is up (someone is using it) and it is
not that fabric, the console check is skipped rather than disturb it.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import ssl
import time

import httpx
import pytest

from mirweb.auth import UserStore
from mlab import cli

pytestmark = pytest.mark.integration

URL = os.environ.get("MIRWEB_LIVE_URL", "http://127.0.0.1:8080").rstrip("/")
USERS = os.environ.get("MIRWEB_USERS", "/etc/mirswitch-web/users.json")
FABRIC = os.environ.get("MIRWEB_LIVE_FABRIC", "fabric/vs")


def _origin() -> str:
    if os.environ.get("MIRWEB_LIVE_ORIGIN"):
        return os.environ["MIRWEB_LIVE_ORIGIN"]
    try:
        with open("/etc/mirswitch-web/web.env", encoding="utf-8") as f:
            m = re.search(r"--public-origin[ =](\S+)", f.read())
        if m:
            return m.group(1).strip("\"'")
    except OSError:
        pass
    return URL


ORIGIN = _origin()


@pytest.fixture(scope="module")
def account():
    """(name, password) of a throwaway user; removed (with its sessions) afterwards."""
    store = UserStore(USERS)
    name = f"zz-live-{secrets.token_hex(4)}"
    pw = secrets.token_urlsafe(24)
    before = set(store.names())
    store.add(name, pw)
    try:
        yield name, pw
    finally:
        store.remove(name)
        assert set(store.names()) == before  # every other account as it was


@pytest.fixture(scope="module")
def session(account):
    """httpx client and the session cookie header. The cookie is sent by hand: the service
    sets a Secure (__Host-) cookie, which a client talking plain http to 127.0.0.1 keeps."""
    c = httpx.Client(base_url=URL, timeout=60, verify=False)
    r = c.post("/api/login", json={"user": account[0], "password": account[1]},
               headers={"Origin": ORIGIN, "X-Requested-With": "mirweb"})
    assert r.status_code == 204, r.text
    m = re.match(r"([^=]+)=([^;]+)", r.headers["set-cookie"])
    cookie = f"{m.group(1)}={m.group(2)}"
    yield c, cookie
    c.post("/api/logout", headers={"Origin": ORIGIN, "X-Requested-With": "mirweb", "Cookie": cookie})
    c.close()


def _get(session, path):
    c, cookie = session
    return c.get(path, headers={"Cookie": cookie})


def _post(session, path, body=None):
    c, cookie = session
    return c.post(path, json=body, headers={"Cookie": cookie, "Origin": ORIGIN, "X-Requested-With": "mirweb"})


def test_lab_status_200(session):
    r = _get(session, "/api/lab")
    assert r.status_code == 200 and r.json()["state"] in ("up", "partial", "down")


def test_unauthenticated_401():
    r = httpx.get(f"{URL}/api/lab", timeout=30, verify=False)
    assert r.status_code == 401


def test_state_change_without_header_403(session):
    c, cookie = session
    stem, plat = FABRIC.split("/")
    r = c.post("/api/lab/reset", json={"topo": stem, "platform": plat},
               headers={"Cookie": cookie, "Origin": ORIGIN})  # no X-Requested-With
    assert r.status_code == 403
    r = c.post("/api/lab/reset", json={"topo": stem, "platform": plat},
               headers={"Cookie": cookie, "Origin": "https://evil.example", "X-Requested-With": "mirweb"})
    assert r.status_code == 403


AUDIT = os.environ.get("MIRWEB_AUDIT", "/var/log/mirswitch-web/audit.jsonl")


def test_forwarded_for_is_not_trusted():
    """Behind the socat forwarder a client's own X-Forwarded-For must not
    become its address in the login limits or the audit log (web.env has no
    --trust-proxy-headers while socat is the front end)."""
    try:
        with open("/etc/mirswitch-web/web.env", encoding="utf-8") as f:
            settings = [x for x in f.read().splitlines() if not x.lstrip().startswith("#")]
            if any("--trust-proxy-headers" in x for x in settings):
                pytest.skip("the service trusts proxy headers: a rewriting proxy is configured")
    except OSError:
        pass
    fake, user = "203.0.113.77", f"zz-nouser-{secrets.token_hex(4)}"  # no such account
    r = httpx.post(f"{URL}/api/login", json={"user": user, "password": secrets.token_urlsafe(12)},
                   headers={"Origin": ORIGIN, "X-Requested-With": "mirweb", "X-Forwarded-For": fake},
                   timeout=30, verify=False)
    assert r.status_code == 401
    with open(AUDIT, "rb") as f:
        f.seek(max(0, os.path.getsize(AUDIT) - 256 * 1024))
        tail = f.read().decode("utf-8", "replace").splitlines()[1:]
    recs = [json.loads(x) for x in tail if user in x]
    assert recs and all(rec["ip"] != fake for rec in recs), recs


def _wait_job(session, job, timeout=600):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        j = _get(session, f"/api/jobs/{job}").json()
        if j["state"] != "running":
            return j
        time.sleep(3)
    raise AssertionError(f"job {job} still running")


def test_console_show_version_on_leaf1(session):
    stem, plat = FABRIC.split("/")
    running = cli.labelled_containers()
    up = any(d["topo"] == stem and d["platform"] == plat and d["state"] == "up"
             for d in _get(session, "/api/lab").json()["deployed"])
    deployed_here = False
    if not up:
        if running:
            pytest.skip(f"another lab is up ({len(running)} containers): not touching it")
        r = _post(session, "/api/lab/deploy", {"topo": stem, "platform": plat})
        assert r.status_code == 202, r.text
        deployed_here = True
        assert _wait_job(session, r.json()["job"])["state"] == "done"
    try:
        from websockets.sync.client import connect
        c, cookie = session
        ws_url = URL.replace("http", "ws", 1) + f"/ws/console/{stem}/{plat}/leaf1"
        kw = {"ssl": ssl._create_unverified_context()} if ws_url.startswith("wss") else {}
        with connect(ws_url, additional_headers={"Origin": ORIGIN, "Cookie": cookie},
                     open_timeout=30, **kw) as ws:
            ws.send(json.dumps({"line": "show version"}))
            out = None
            end = time.monotonic() + 60
            while time.monotonic() < end:
                m = json.loads(ws.recv(timeout=60))
                if "rc" in m:
                    out = m
                    break
                assert "rejected" not in m and "error" not in m, m
        assert out is not None and out["rc"] == 0, out
        assert "SONiC" in out["stdout"]
    finally:
        if deployed_here:
            r = _post(session, "/api/lab/clear")
            assert r.status_code == 202
            assert _wait_job(session, r.json()["job"])["state"] == "done"
