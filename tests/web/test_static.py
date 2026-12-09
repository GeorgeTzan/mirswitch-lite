"""The single-page app is served after login and loads nothing from elsewhere."""
import pathlib
import re

from fastapi.testclient import TestClient

from tests.web.conftest import ORIGIN, REPO

STATIC = pathlib.Path(REPO) / "mirweb" / "static"


def test_index_served_after_login(client, make_app):
    r = client.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert '<script type="module" src="/static/app.js">' in r.text
    app, _ = make_app()
    anon = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    r = anon.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_static_has_no_external_urls():
    files = [p for p in STATIC.rglob("*") if p.is_file()]
    assert any(p.name == "app.js" for p in files) and any(p.parent.name == "panels" for p in files)
    hits = [f"{p.relative_to(STATIC)}:{i}" for p in files
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
            if re.search(r"https?://|//[a-z0-9.-]+\.[a-z]{2,}/|@import|\burl\(\s*['\"]?(?!data:|#)", line, re.I)]
    assert hits == []


def test_static_modules_are_served(client):
    for name in ("app.js", "style.css", "topo.js", "panels/console.js", "panels/fabric.js",
                 "panels/lab.js", "panels/oracle.js", "panels/chassis.js", "panels/xray.js",
                 "panels/oneshot.js", "panels/experiments.js"):
        r = client.get(f"/static/{name}")
        assert r.status_code == 200, name


def test_csp_allows_only_self():
    from mirweb.app import SECURITY_HEADERS
    csp = dict(SECURITY_HEADERS)[b"content-security-policy"].decode()
    assert "default-src 'self'" in csp and "http" not in csp
