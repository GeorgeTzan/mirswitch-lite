"""Passwords (scrypt), the users file and in-memory sessions.

Hashes: `scrypt$<n>$<r>$<p>$<salt_b64>$<hash_b64>` with n=2^14, r=8, p=1, a 16-byte salt and a
32-byte key. The users file ({name: hash}, JSON) lives outside the repo
(/etc/mirswitch-web/users.json) and is written only by `python -m mirweb adduser`, which
prompts through getpass: no password is ever typed into or stored by anything else.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time

from fastapi import HTTPException, Request

N, R, P = 2 ** 14, 8, 1
SALT_BYTES, KEY_BYTES = 16, 32
MAX_N = 2 ** 16  # a stored hash asking for more work than this is refused, not computed
USER_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
TOKEN_BYTES = 32


def now() -> float:
    """The sessions' clock (tests patch it)."""
    return time.monotonic()


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _scrypt(pw: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=KEY_BYTES,
                          maxmem=256 * n * r + (1 << 20))


def hash_password(pw: str) -> str:
    salt = os.urandom(SALT_BYTES)
    return f"scrypt${N}${R}${P}${_b64(salt)}${_b64(_scrypt(pw, salt, N, R, P))}"


def verify(pw: str, stored: str) -> bool:
    """True if `pw` matches `stored`; False for any malformed hash. Constant-time compare."""
    try:
        algo, n, r, p, salt, want = stored.split("$")
        n, r, p = int(n), int(r), int(p)
        salt, want = base64.b64decode(salt, validate=True), base64.b64decode(want, validate=True)
    except (ValueError, AttributeError):
        return False
    if algo != "scrypt" or not (2 <= n <= MAX_N and n & (n - 1) == 0 and 1 <= r <= 16
                                and 1 <= p <= 4 and salt and len(want) == KEY_BYTES):
        return False
    return hmac.compare_digest(_scrypt(pw, salt, n, r, p), want)


# a well-formed hash nobody knows the password of, so an unknown user costs one scrypt too
_DUMMY = hash_password(secrets.token_urlsafe(16))


class UserStore:
    """{name: hash} in a JSON file. Read again whenever the file's identity (inode, size,
    mtime) changes, so adduser/deluser apply without a restart while the per-request session
    check does not parse the file each time."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._cached: tuple | None = None  # (stat key, data)

    def _load(self) -> dict:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return {}
        key = (st.st_ino, st.st_size, st.st_mtime_ns)
        hit = self._cached
        if hit is not None and hit[0] == key:
            return dict(hit[1])
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)
        data = data if isinstance(data, dict) else {}
        self._cached = (key, data)
        return dict(data)

    def add(self, name: str, pw: str) -> None:
        """Add or replace a user; the other users are kept. The file is written atomically
        (temp file, mode 0600, in the same directory, then rename)."""
        if not USER_NAME.fullmatch(name):
            raise ValueError("user names are 1-32 of a-z 0-9 _ -, starting with a letter or digit")
        if not pw:
            raise ValueError("empty password")
        with self._lock:
            data = self._load()
            data[name] = hash_password(pw)
            self._write(data)

    def remove(self, name: str) -> bool:
        """Remove one user (their sessions end at their next request); the others are kept.
        False when there was no such user."""
        with self._lock:
            data = self._load()
            if name not in data:
                return False
            del data[name]
            self._write(data)
            return True

    def names(self) -> list[str]:
        return sorted(self._load())

    def _write(self, data: dict) -> None:
        d = os.path.dirname(os.path.abspath(self.path))
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".users.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def check(self, name: str, pw: str) -> bool:
        """The password check; ScryptBusy when SCRYPT_SLOTS checks already run (each scrypt
        takes ~16 MiB and ~50 ms of CPU, so their number is capped, not queued)."""
        stored = self._load().get(name)
        if not _scrypt_slots.acquire(timeout=SCRYPT_WAIT_S):
            raise ScryptBusy("too many password checks at once")
        try:
            ok = verify(pw, stored if isinstance(stored, str) else _DUMMY)
        finally:
            _scrypt_slots.release()
        return ok and isinstance(stored, str)

    def fingerprint(self, name: str) -> str | None:
        """A digest of the user's stored hash: it changes when the password changes, and is
        None when the user is gone (sessions compare it, so adduser revokes old sessions)."""
        stored = self._load().get(name)
        if not isinstance(stored, str):
            return None
        return hashlib.sha256(stored.encode("utf-8")).hexdigest()[:32]


# a busy check fails fast with 503: waiting would hold a thread of the shared pool
SCRYPT_SLOTS, SCRYPT_WAIT_S = 2, 0.1
_scrypt_slots = threading.BoundedSemaphore(SCRYPT_SLOTS)


class ScryptBusy(RuntimeError):
    """Every password-check slot is taken: answer 503, do not queue."""


class SessionStore:
    """Session token -> (user, expiry, password fingerprint), in memory: a restart logs
    everyone out. At most MAX_PER_USER sessions per user (the oldest is dropped). With a
    `fingerprint` function, a session ends when its user's password changes or the user goes."""

    MAX_PER_USER = 10

    def __init__(self, ttl_s: float = 28800, fingerprint=None) -> None:
        self.ttl_s = ttl_s
        self._fp = fingerprint
        self._s: dict[str, tuple[str, float, str | None]] = {}  # insertion order = age
        self._lock = threading.Lock()

    def create(self, user: str) -> str:
        token = base64.urlsafe_b64encode(secrets.token_bytes(TOKEN_BYTES)).decode("ascii").rstrip("=")
        fp = self._fp(user) if self._fp else None
        with self._lock:
            t = now()
            self._s = {k: v for k, v in self._s.items() if v[1] > t}  # drop expired ones
            mine = [k for k, v in self._s.items() if v[0] == user]
            for k in mine[:max(0, len(mine) - self.MAX_PER_USER + 1)]:
                del self._s[k]
            self._s[token] = (user, t + self.ttl_s, fp)
        return token

    def get(self, token: str | None) -> str | None:
        if not token:
            return None
        with self._lock:
            entry = self._s.get(token)
            if entry is None:
                return None
            if now() >= entry[1]:
                del self._s[token]
                return None
        if self._fp is not None and self._fp(entry[0]) != entry[2]:
            self.drop(token)  # password changed or user removed
            return None
        return entry[0]

    def drop(self, token: str | None) -> None:
        with self._lock:
            self._s.pop(token or "", None)


def ws_user(ws) -> str | None:
    """The WebSocket's user, re-checked now: None after logout, expiry or a password change
    (the guard stored the handshake's token in scope state)."""
    state = ws.scope.get("state", {})
    return ws.app.state.sessions.get(state.get("token"))


def current_user(request: Request) -> str:
    """FastAPI dependency: the logged-in user (set by the app's guard middleware), else 401."""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="login required")
    return user
