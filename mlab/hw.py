"""Peripheral event injection: `mlab hw get|set` on a mir switch's hw-state.json.

The fake fans, PSUs, thermals and optics of the MirLab BSP read that file on every call
(mirswitch/env/hwstate.py), so a write here is a hardware event SONiC's pmon daemons see.
The web app calls apply()/get() too: paths are matched against a whitelist, docker gets
argv lists (no shell) and the file is replaced by a rename inside the container.

Paths (index: 0-based, as in the file):
  fans.<i>.rpm                      0..12000
  fans.<i>.status, psus.<i>.status  ok|fail
  thermals.<i>.temp_c               -10..120
  sfps.<port>.present               true|false
  sfps.<port>.rx_power_dbm, sfps.<port>.tx_power_dbm   -40..5, applied to every lane
A numeric path also takes flicker:<low>:<high>:<period_s> (square wave) and `steady`
(drop the flicker, back to the stored value). Setting a plain value also drops it.
Input is canonical ASCII only: an index is 0 or has no leading
zero, a number is [-]digits[.digits] (no `+`, `_`, exponent, spaces or non-ASCII digits,
all of which int()/float() would take), and `steady` is refused where nothing can flicker.
apply() holds a per-switch lock (flock on LOCK_DIR/hw-<container>.lock, LOCK_DIR =
$MLAB_LOCK_DIR or /tmp/mlab-locks-<uid>, owner and mode checked) around its
read-modify-write, so concurrent applies from the CLI and the web app all survive.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import math
import os
import re
import secrets
import stat
import tempfile
import time

from mlab.cli import cname
from mlab.runtime import base
from mlab.runtime.mir import HW_STATE_PATH
from mlab.topo import Topology

PLATFORM = "mir"
_I = r"(0|[1-9][0-9]*)"  # ASCII only: \d would match any Unicode digit
# (path pattern, kind, low, high)
_FIELDS = (
    (rf"fans\.{_I}\.rpm", "int", 0, 12000),
    (rf"(?:fans|psus)\.{_I}\.status", "status", None, None),
    (rf"thermals\.{_I}\.temp_c", "float", -10, 120),
    (rf"sfps\.{_I}\.present", "bool", None, None),
    (rf"sfps\.{_I}\.(?:rx|tx)_power_dbm", "float", -40, 5),
)
_CHOICES = {"status": {"ok": "ok", "fail": "fail"}, "bool": {"true": True, "false": False}}
_GET_PATH = re.compile(r"[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*")
_INDEX = re.compile(_I)
_NUMBER = {"int": re.compile(r"-?(0|[1-9][0-9]{0,5})"),
           "float": re.compile(r"-?(0|[1-9][0-9]{0,5})(\.[0-9]{1,6})?")}
MAX_PATH = 64
# host-side lock files, one per switch container; shared by every mlab process of this user
# (not XDG_RUNTIME_DIR: a login shell has it and the systemd service may not, and both
# must use the same files; ownership and mode are checked before use, see _lock_dir)
LOCK_DIR = os.environ.get("MLAB_LOCK_DIR") or os.path.join(tempfile.gettempdir(),
                                                           f"mlab-locks-{os.geteuid()}")
LOCK_WAIT_S = 30.0


class HwError(ValueError):
    """A refused request; str() is the one-line reason."""


def _field(state: dict, path: str):
    """(container, key, kind, low, high) for a whitelisted path that exists in state."""
    for pattern, kind, low, high in _FIELDS:
        if len(path) <= MAX_PATH and re.fullmatch(pattern, path):
            top, index, key = path.split(".")
            try:
                node = state[top][index if top == "sfps" else int(index)]
                node[key]
            except (KeyError, IndexError, TypeError):
                raise HwError(f"no such path {path!r} on this switch") from None
            return node, key, kind, low, high
    raise HwError(f"path {path!r} cannot be set (settable: fans.<i>.rpm|status, "
                  "psus.<i>.status, thermals.<i>.temp_c, "
                  "sfps.<port>.present|rx_power_dbm|tx_power_dbm)")


def _value(path: str, text: str, kind: str, low, high):
    if kind in _CHOICES:
        if text in _CHOICES[kind]:
            return _CHOICES[kind][text]
        raise HwError(f"{path}: {text!r} is not one of {'|'.join(_CHOICES[kind])}")
    v = None
    if _NUMBER[kind].fullmatch(text):  # canonical ASCII only; no nan/inf can get through
        v = int(text) if kind == "int" else float(text)
    if v is None or not low <= v <= high:
        what = "an integer" if kind == "int" else "a number"
        raise HwError(f"{path}: {text!r} is not {what} in {low}..{high}")
    return v


def _flicker(path: str, text: str, kind: str, low, high) -> dict:
    if kind in _CHOICES:
        raise HwError(f"{path}: cannot flicker, takes {'|'.join(_CHOICES[kind])}")
    parts = text.split(":")
    if len(parts) != 4:
        raise HwError(f"{path}: want flicker:<low>:<high>:<period_s>, got {text!r}")
    lo, hi = (float(_value(path, p, kind, low, high)) for p in parts[1:3])
    period = float(parts[3]) if _NUMBER["float"].fullmatch(parts[3]) else 0.0
    if not (period > 0 and math.isfinite(period)):
        raise HwError(f"{path}: period_s must be a number of seconds > 0, got {parts[3]!r}")
    return {"low": lo, "high": hi, "period_s": period}


def set_path(state: dict, path: str, value: str) -> dict:
    """A copy of `state` with `path` set to `value`; HwError (a ValueError) if refused."""
    out = copy.deepcopy(state)
    node, key, kind, low, high = _field(out, path)
    flicker = out.get("flicker")
    flicker = dict(flicker) if isinstance(flicker, dict) else {}
    if value.startswith("flicker:"):
        flicker[path] = _flicker(path, value, kind, low, high)
    elif value == "steady" and kind in _CHOICES:
        raise HwError(f"{path}: 'steady' ends a flicker, and this path cannot flicker; "
                      f"takes {'|'.join(_CHOICES[kind])}")
    else:
        if value != "steady":
            v = _value(path, value, kind, low, high)
            node[key] = [v] * len(node[key]) if isinstance(node[key], list) else v
        flicker.pop(path, None)
    out["flicker"] = flicker
    return out


def _check_target(topo: Topology, platform: str, switch: str) -> str:
    """The switch's container name."""
    if platform != PLATFORM:
        raise HwError(f"no hardware on {platform}")
    if switch not in {s.name for s in topo.switches}:
        raise HwError(f"no switch {switch!r} in topology {topo.name} "
                      f"(switches: {', '.join(s.name for s in topo.switches)})")
    return cname(topo, platform, switch)


def _read(name: str) -> dict:
    text = base.docker("exec", name, "cat", HW_STATE_PATH)
    try:
        state = json.loads(text)
    except ValueError:
        state = None
    if not isinstance(state, dict):
        raise HwError(f"{name}: {HW_STATE_PATH} is not a JSON object")
    return state


def get(topo: Topology, platform: str, switch: str, path: str | None = None):
    """The stored hw-state (not the flicker's momentary value), or the part at `path`."""
    node = _read(_check_target(topo, platform, switch))
    if path is None:
        return node
    if not _GET_PATH.fullmatch(path):
        raise HwError(f"no such path {path!r}")
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and _INDEX.fullmatch(part) and int(part) < len(node):
            node = node[int(part)]
        else:
            raise HwError(f"no such path {path!r} on this switch")
    return node


def _lock_dir() -> str:
    """LOCK_DIR, created 0700 if missing; refused unless it is a real directory owned by
    this user and not writable by group or others (another account could swap the files)."""
    try:
        os.makedirs(LOCK_DIR, mode=0o700, exist_ok=True)
        st = os.lstat(LOCK_DIR)
    except OSError as e:
        raise HwError(f"lock directory {LOCK_DIR}: {e}") from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise HwError(f"lock directory {LOCK_DIR} is not a directory owned by this user with "
                      "mode 0700; remove it or set MLAB_LOCK_DIR")
    return LOCK_DIR


@contextlib.contextmanager
def switch_lock(name: str):
    """Exclusive per-switch lock across threads and processes (flock on a host file); waits
    at most LOCK_WAIT_S, then HwError (a hung apply elsewhere does not block forever)."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    fd = os.open(os.path.join(_lock_dir(), f"hw-{safe}.lock"),
                 os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise HwError(f"{name}: another hardware change is still running "
                                  f"(waited {LOCK_WAIT_S:.0f} s); try again") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the flock


def apply(topo: Topology, platform: str, switch: str, path: str, value: str) -> None:
    """Set `path` on a deployed switch. The file is replaced atomically (temp file in the
    same directory, then mv), so the BSP never reads half a file, and the read-modify-write
    holds the switch's lock, so a concurrent apply() (CLI or web) is not lost."""
    name = _check_target(topo, platform, switch)
    with switch_lock(name):
        state = set_path(_read(name), path, value)
        tmp = f"{HW_STATE_PATH}.{secrets.token_hex(4)}.tmp"
        try:
            base.copy_text(name, json.dumps(state), tmp)
            base.docker("exec", name, "mv", "-f", tmp, HW_STATE_PATH)
        except BaseException:
            base.docker("exec", name, "rm", "-f", tmp, check=False)
            raise
