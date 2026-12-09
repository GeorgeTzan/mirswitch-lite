"""The FastAPI app: settings, the guard middleware (login, same-origin, body cap, audit),
login routes and the static pages.

The guard is default-deny: every path but /login, /api/login and /static/* needs a session
(401 for /api/* and /ws/*, a redirect to /login for pages). Every request whose method is not
GET, HEAD or OPTIONS, and every WebSocket handshake, needs a same-origin `Origin` header
(Settings.public_origin when set, else the Host header); HTTP ones also need
`X-Requested-With: mirweb`. Bodies of such requests are capped at 64 KiB, logged in or not.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection

from mirweb import audit, auth, limits

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
PUBLIC_PATHS = {"/login", "/api/login"}
PUBLIC_PREFIXES = ("/static/",)
MAX_BODY = 64 * 1024
SECURITY_HEADERS = [
    (b"content-security-policy",
     b"default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
     b"frame-ancestors 'none'; form-action 'self'"),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    (b"cache-control", b"no-store"),
]
# login failures, each per 10 min: per (IP, user), per user over all IPs, per IP over all users
LOGIN_PAIR, LOGIN_USER, LOGIN_IP = (5, 600), (20, 600), (30, 600)
# audit lines for unauthenticated denials: per IP, and over all IPs, per minute; past that they
# are counted and the next line written says how many were left out
DENY_AUDIT, DENY_AUDIT_ALL = (60, 60), (600, 60)


@dataclass
class Settings:
    users_path: str
    audit_path: str
    repo_root: str
    session_ttl_s: int = 28800
    secure_cookies: bool = True
    public_origin: str | None = None  # e.g. "https://lab.example.org": exact Origin required
    results_root: str | None = None  # default <repo_root>/docs/results (experiments write there)
    figure_cache: str | None = None  # default ~/.cache/mirweb/figures

    @property
    def cookie(self) -> str:
        # __Host- makes the browser insist on Secure, Path=/ and no Domain
        return "__Host-mirweb" if self.secure_cookies else "mirweb"


def same_origin(headers: Headers, public_origin: str | None = None) -> bool:
    """The Origin header names this site: exactly `public_origin` when given, else the
    host the browser addressed (the Host header)."""
    origin, host = headers.get("origin"), headers.get("host")
    if not origin:
        return False
    if public_origin:
        return origin.rstrip("/").lower() == public_origin.rstrip("/").lower()
    if not host:
        return False
    try:
        u = urlsplit(origin)
    except ValueError:
        return False
    return u.scheme in ("http", "https") and u.netloc.lower() == host.lower() and not u.path


def client_ip(scope) -> str | None:
    client = scope.get("client")
    return client[0] if client else None


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


class Guard:
    """Pure ASGI middleware (it also sees WebSockets): origin checks, the body cap, the
    session lookup (scope state `user` and `token`), default-deny login, and audit lines:
    denials, and before and after each authenticated state change (the before-line is
    written first, so an action that cannot be audited does not run)."""

    def __init__(self, app, sessions: auth.SessionStore, settings: Settings) -> None:
        self.app, self.sessions, self.settings = app, sessions, settings
        self._deny_ip, self._deny_all = limits.Bucket(*DENY_AUDIT), limits.Bucket(*DENY_AUDIT_ALL)
        self._suppressed = 0
        self._mu = threading.Lock()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        ws = scope["type"] == "websocket"
        headers = Headers(scope=scope)
        method = "WS" if ws else scope.get("method", "GET")
        path = scope["path"]
        unsafe = ws or method not in SAFE_METHODS
        token = HTTPConnection(scope).cookies.get(self.settings.cookie)
        user = self.sessions.get(token)
        state = scope.setdefault("state", {})
        state["user"], state["token"] = user, (token if user else None)
        if unsafe and (not same_origin(headers, self.settings.public_origin)
                       or (not ws and headers.get("x-requested-with") != "mirweb")):
            return await self._deny(scope, receive, send, 403, "cross-origin or missing header", user)
        if user is None and not is_public(path):
            if not ws and method in SAFE_METHODS and not path.startswith("/api/"):
                self._audit_denial(scope, None, 303)
                return await RedirectResponse("/login", status_code=303)(scope, receive, send)
            return await self._deny(scope, receive, send, 401, "login required", None)
        if ws or not unsafe:
            return await self.app(scope, receive, send)
        # a state change: read the (small) body under the cap, logged in or not
        try:
            declared = int(headers.get("content-length") or 0)
        except ValueError:
            declared = MAX_BODY + 1
        if declared > MAX_BODY:
            return await self._deny(scope, receive, send, 413, "request body too large", user)
        body = b""
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            body += msg.get("body", b"")
            if len(body) > MAX_BODY:
                return await self._deny(scope, receive, send, 413, "request body too large", user)
            if not msg.get("more_body"):
                break
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        if user is None:  # /api/login: it writes its own audit lines
            return await self.app(scope, replay, send)
        action, args = f"{method} {path}", _args(body)
        audit.write(user, client_ip(scope), action, args, "begin")  # raises: nothing runs
        status = []

        async def send_status(msg):
            if msg["type"] == "http.response.start":
                status.append(msg["status"])
            await send(msg)

        try:
            await self.app(scope, replay, send_status)
        finally:
            audit.write(user, client_ip(scope), action, args, status[0] if status else "error")

    def _audit_denial(self, scope, user, code: int) -> None:
        """Authenticated denials are always written; unauthenticated ones up to DENY_AUDIT
        per IP and DENY_AUDIT_ALL in all per minute, then counted (a flood cannot fill the
        disk the fail-closed audit log needs)."""
        extra = None
        if user is None:
            ip = client_ip(scope)
            if not (self._deny_ip.take(ip) and self._deny_all.take("*")):
                with self._mu:
                    self._suppressed += 1
                return
            with self._mu:
                if self._suppressed:
                    extra, self._suppressed = {"suppressed": self._suppressed}, 0
        audit_denial(scope, user, code, extra)

    async def _deny(self, scope, receive, send, code: int, why: str, user):
        self._audit_denial(scope, user, code)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4000 + code, "reason": why})
            return
        await JSONResponse({"detail": why}, status_code=code)(scope, receive, send)


def audit_denial(scope, user, code: int, args=None) -> None:
    method = "WS" if scope["type"] == "websocket" else scope.get("method", "GET")
    audit.write(user, client_ip(scope), f"deny {method} {scope['path']}", args, code)


def _args(body: bytes):
    try:
        args = json.loads(body) if body else None
    except ValueError:
        return {"unparsed_bytes": len(body)}
    if isinstance(args, dict):
        args = {k: ("***" if "password" in str(k).lower() else v) for k, v in args.items()}
    return args


class SecurityHeaders:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def add(msg):
            if msg["type"] == "http.response.start":
                msg = {**msg, "headers": [*msg.get("headers", []), *SECURITY_HEADERS]}
            await send(msg)
        await self.app(scope, receive, add)


class LoginBody(BaseModel):
    user: str = Field(max_length=64)
    password: str = Field(max_length=1024)


def _cookie(token: str, settings: Settings, clear: bool = False) -> str:
    parts = [f"{settings.cookie}={'' if clear else token}", "HttpOnly"]
    if settings.secure_cookies:
        parts.append("Secure")
    parts += ["SameSite=Strict", "Path=/"]
    if clear:
        parts.append("Max-Age=0")
    return "; ".join(parts)


def create_app(settings: Settings) -> FastAPI:
    audit.configure(settings.audit_path)
    app = FastAPI(title="MirSwitch-lite", docs_url=None, redoc_url=None, openapi_url=None)
    users = auth.UserStore(settings.users_path)
    sessions = auth.SessionStore(settings.session_ttl_s, fingerprint=users.fingerprint)
    buckets = [(limits.Bucket(*LOGIN_IP), lambda ip, u: ip),
               (limits.Bucket(*LOGIN_USER), lambda ip, u: u),
               (limits.Bucket(*LOGIN_PAIR), lambda ip, u: (ip, u))]
    app.state.settings, app.state.sessions, app.state.users = settings, sessions, users

    @app.post("/api/login", status_code=204)
    def login(body: LoginBody, request: Request):
        ip = client_ip(request.scope)
        # take a token from every bucket before the (slow) check, so parallel tries cannot
        # all pass; a right password gives them back
        taken = []
        for b, key in buckets:
            if not b.take(key(ip, body.user)):
                for tb, k in taken:
                    tb.give(k)
                audit.write(None, ip, "login", {"user": body.user}, "limited")
                raise HTTPException(429, "too many failed logins; try again later")
            taken.append((b, key(ip, body.user)))
        try:
            ok = users.check(body.user, body.password)
        except auth.ScryptBusy:
            for b, k in taken:
                b.give(k)
            audit.write(None, ip, "login", {"user": body.user}, "busy")
            raise HTTPException(503, "busy; try again in a moment") from None
        if not ok:
            audit.write(None, ip, "login", {"user": body.user}, "fail")
            raise HTTPException(401, "wrong user name or password")
        for b, k in taken:
            b.give(k)
        sessions.drop(request.cookies.get(settings.cookie))  # no session fixation / pile-up
        audit.write(body.user, ip, "login", {"user": body.user}, "ok")
        r = Response(status_code=204)
        r.headers.append("set-cookie", _cookie(sessions.create(body.user), settings))
        return r

    @app.post("/api/logout", status_code=204)
    def logout(request: Request, user: str = Depends(auth.current_user)):
        sessions.drop(request.cookies.get(settings.cookie))
        r = Response(status_code=204)
        r.headers.append("set-cookie", _cookie("", settings, clear=True))
        return r

    @app.get("/api/me")
    def me(user: str = Depends(auth.current_user)):
        return {"user": user}

    @app.get("/login", include_in_schema=False)
    def login_page():
        return FileResponse(os.path.join(STATIC, "login.html"))

    @app.get("/", include_in_schema=False)
    def index(user: str = Depends(auth.current_user)):
        page = os.path.join(STATIC, "index.html")
        if os.path.exists(page):
            return FileResponse(page)
        return Response("logged in; the lab pages are not built yet\n", media_type="text/plain")

    # these import mlab; keep auth importable alone
    from mirweb import console, experiments, faults, flows, hw, jobs, lab, translate
    app.state.lab = lab.Lab(settings.repo_root)
    app.state.runner = jobs.Runner(workers=2)
    app.state.lab_lock = limits.Lock("lab")  # one deploy/reset at a time, globally
    app.state.fault_lock = limits.Lock("faults")  # an open fault window blocks deploy/reset
    app.state.flows_lock = limits.Lock("flows")  # so does a flows job sending packets
    app.include_router(lab.router(app.state.lab, app.state.runner, app.state.lab_lock,
                                  app.state.fault_lock, app.state.flows_lock))
    app.include_router(console.router(app.state.lab, (app.state.lab_lock, app.state.fault_lock,
                                                      app.state.flows_lock)))
    app.include_router(faults.router(app.state.lab, app.state.lab_lock, app.state.fault_lock,
                                     app.state.flows_lock))
    app.include_router(flows.router(app.state.lab, app.state.runner, app.state.lab_lock,
                                    app.state.flows_lock, app.state.fault_lock))
    app.include_router(hw.router(app.state.lab, app.state.lab_lock, app.state.fault_lock,
                                 app.state.flows_lock))
    app.include_router(experiments.router(
        app.state.lab, app.state.runner, app.state.lab_lock, app.state.fault_lock,
        app.state.flows_lock,
        results_root=settings.results_root or os.path.join(settings.repo_root, "docs", "results"),
        cache_dir=settings.figure_cache or os.path.join(os.path.expanduser("~"), ".cache", "mirweb", "figures"),
        repo_root=settings.repo_root))
    app.include_router(translate.router(app.state.lab))

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.add_middleware(Guard, sessions=sessions, settings=settings)
    app.add_middleware(SecurityHeaders)  # outermost: also on the guard's 401/403
    return app
