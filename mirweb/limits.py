"""Rate limits (token buckets), per-key slot caps and the non-blocking global locks."""
from __future__ import annotations

import collections
import threading
import time


def now() -> float:
    """The limits' clock (tests patch it)."""
    return time.monotonic()


class Bucket:
    """`rate` actions per `per_s` seconds per key, refilled continuously, at most `rate` stored.
    Past MAX_KEYS keys the least recently used ones are forgotten (O(1) per call)."""

    MAX_KEYS = 10000

    def __init__(self, rate: int, per_s: float) -> None:
        if rate < 1 or per_s <= 0:
            raise ValueError("rate >= 1 and per_s > 0")
        self.rate, self.per_s = rate, per_s
        self._b: collections.OrderedDict = collections.OrderedDict()  # key -> (tokens, at)
        self._lock = threading.Lock()

    def _level(self, key, t: float) -> float:
        tokens, at = self._b.get(key, (float(self.rate), t))
        return min(float(self.rate), tokens + (t - at) * self.rate / self.per_s)

    def _store(self, key, level: float, t: float) -> None:
        self._b[key] = (level, t)
        self._b.move_to_end(key)
        while len(self._b) > self.MAX_KEYS:
            self._b.popitem(last=False)

    def peek(self, key) -> bool:
        """Whether take(key) would succeed now; takes nothing."""
        with self._lock:
            return self._level(key, now()) >= 1.0

    def take(self, key) -> bool:
        """Take one token for `key`; False (and nothing taken) when the bucket is empty."""
        with self._lock:
            t = now()
            level = self._level(key, t)
            if level < 1.0:
                self._store(key, level, t)
                return False
            self._store(key, level - 1.0, t)
            return True

    def give(self, key) -> None:
        """Give back a token taken by take() (e.g. a login that turned out right)."""
        with self._lock:
            t = now()
            self._store(key, min(float(self.rate), self._level(key, t) + 1.0), t)


class Slots:
    """At most `limit` concurrent holders per key (open sockets, commands in flight)."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._n: dict = {}
        self._lock = threading.Lock()

    def acquire(self, key) -> bool:
        with self._lock:
            if self._n.get(key, 0) >= self.limit:
                return False
            self._n[key] = self._n.get(key, 0) + 1
            return True

    def release(self, key) -> None:
        with self._lock:
            n = self._n.get(key, 0) - 1
            if n > 0:
                self._n[key] = n
            else:
                self._n.pop(key, None)


class Lock:
    """A named global lock that never blocks: acquire() says at once whether it got it, and
    `owner` names who holds it (e.g. the running job's id, for `409 {"busy": id}`)."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._owner: str | None = None
        self._lock = threading.Lock()

    def acquire(self, owner: str) -> bool:
        with self._lock:
            if self._owner is not None:
                return False
            self._owner = owner
            return True

    def release(self) -> None:
        with self._lock:
            self._owner = None

    @property
    def owner(self) -> str | None:
        with self._lock:
            return self._owner
