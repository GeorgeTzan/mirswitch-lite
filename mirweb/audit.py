"""Audit log: one JSON line per authenticated action, {ts, user, ip, action, args, result}.

The path is set once by create_app (configure); the service's is
/var/log/mirswitch-web/audit.jsonl. The file is created mode 0600 and only appended to.
A failed write raises: an action that cannot be audited is not silently let through.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone

_path: str | None = None
_lock = threading.Lock()


def configure(path: str) -> None:
    global _path
    _path = path


def write(user, ip, action: str, args, result) -> None:
    if _path is None:
        raise RuntimeError("audit log path not configured")
    rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
           "user": user, "ip": ip, "action": action, "args": args, "result": result}
    line = (json.dumps(rec, default=str, ensure_ascii=True) + "\n").encode("ascii")
    with _lock:
        parent = os.path.dirname(_path)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        fd = os.open(_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
