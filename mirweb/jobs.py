"""Background jobs (deploy, reset, later experiments): a thread pool of 2, the last 200 log
lines per job, and an optional global Lock held from submit until the job ends."""
from __future__ import annotations

import collections
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Sequence

from mirweb.limits import Lock

LOG_LINES = 200
KEEP_JOBS = 100  # finished jobs remembered for GET /api/jobs/{id}


class Busy(Exception):
    """The lock is held; job_id is its owner (the running job)."""

    def __init__(self, job_id: str | None, kind: str | None = None) -> None:
        super().__init__(f"busy: {job_id}")
        self.job_id, self.kind = job_id, kind  # kind: the holding lock's name if not `lock`


class _Job:
    def __init__(self, job_id: str, kind: str) -> None:
        self.id, self.kind = job_id, kind
        self.state = "running"
        self.result = None
        self.started, self.ended = time.time(), None
        self.log_lines: collections.deque[str] = collections.deque(maxlen=LOG_LINES)

    def view(self) -> dict:
        return {"id": self.id, "kind": self.kind, "state": self.state,
                "log_tail": list(self.log_lines), "result": self.result,
                "started": self.started, "ended": self.ended}


class Runner:
    def __init__(self, workers: int = 2) -> None:
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mirweb-job")
        self._jobs: collections.OrderedDict[str, _Job] = collections.OrderedDict()
        self._mu = threading.Lock()

    def submit(self, kind: str, fn: Callable[[Callable[[str], None]], object],
               lock: Lock | None = None,
               also_free: Lock | Sequence[Lock | None] | None = None,
               before_start: Callable[[], None] | None = None) -> str:
        """Run fn(log) in the pool and return the job id at once. With `lock`, the lock is
        taken now (Busy(owner) if held) and released when fn returns or raises. With
        `also_free` (one lock or several), those must not be held either: they are checked
        after `lock` is taken, so a holder of one of them that checks `lock` after taking
        its own cannot slip past. `before_start` runs with the locks held, before the job is
        queued; whatever it raises is raised here (the locks given back)."""
        job = _Job(secrets.token_hex(8), kind)
        if lock is not None and not lock.acquire(job.id):
            raise Busy(lock.owner)
        others = [also_free] if isinstance(also_free, Lock) else list(also_free or ())
        for other in others:
            if other is not None and other.owner is not None:
                owner = other.owner
                if lock is not None:
                    lock.release()
                raise Busy(owner, other.name)
        if before_start is not None:
            try:
                before_start()
            except BaseException:
                if lock is not None:
                    lock.release()
                raise
        with self._mu:
            self._jobs[job.id] = job
            finished = [k for k, j in self._jobs.items() if j.state != "running"]
            for k in finished[:max(0, len(self._jobs) - KEEP_JOBS)]:
                del self._jobs[k]

        def log(line: str) -> None:
            for part in str(line).splitlines() or [""]:
                job.log_lines.append(part)

        def run() -> None:
            state, result = "failed", None
            try:
                result, state = fn(log), "done"
            except BaseException as e:  # SystemExit from mlab (e.g. not enough RAM) included
                log(f"error: {' '.join(str(e).split()) or type(e).__name__}")
            finally:
                # release first: a client that sees "done" may submit the next job at once
                if lock is not None:
                    lock.release()
                job.result, job.ended = result, time.time()
                job.state = state

        try:
            self._pool.submit(run)
        except BaseException:
            if lock is not None:
                lock.release()
            raise
        return job.id

    def get(self, job_id: str) -> dict | None:
        with self._mu:
            job = self._jobs.get(job_id)
        return job.view() if job else None
