"""`mlab sai`: look into a mir switch's semantic adaptor and set its TCAM size.

The adaptor (mirswitch/semantic/Introspect.h, inside syncd) writes tables.json and the
SAI->VPP log sai2vpp.jsonl[.1] under SEMANTIC_DIR, and reads CAPACITY_PATH again before the
next route add after the file changed.
"""
from __future__ import annotations

import json
import secrets

from mlab.cli import cname
from mlab.runtime import base
from mlab.topo import Topology

PLATFORM = "mir"
SEMANTIC_DIR = "/var/run/mirswitch/semantic"
LOG_FILE = "sai2vpp.jsonl"
TABLES_FILE = "tables.json"
CAPACITY_PATH = "/etc/mirswitch/semantic.json"


class SaiError(ValueError):
    """A refused request; str() is the one-line reason."""


def _check_target(topo: Topology, platform: str, switch: str) -> str:
    """The switch's container name."""
    if platform != PLATFORM:
        raise SaiError(f"no semantic adaptor on {platform}")
    if switch not in {s.name for s in topo.switches}:
        raise SaiError(f"no switch {switch!r} in topology {topo.name} "
                       f"(switches: {', '.join(s.name for s in topo.switches)})")
    return cname(topo, platform, switch)


def tables(topo: Topology, platform: str, switch: str) -> dict:
    """The shadow tables: prefixes, nexthops, groups, parked, used, capacity."""
    name = _check_target(topo, platform, switch)
    path = f"{SEMANTIC_DIR}/{TABLES_FILE}"
    text = base.docker("exec", name, "cat", path)
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise SaiError(f"{name}: {path} is not a JSON object")
    return data


def log(topo: Topology, platform: str, switch: str, tail: int = 50) -> list[dict]:
    """The last `tail` log entries, oldest first, across the previous and current file."""
    name = _check_target(topo, platform, switch)
    if tail < 1:
        raise SaiError(f"--tail must be at least 1, got {tail}")
    have = set(base.docker("exec", name, "ls", SEMANTIC_DIR).split())
    paths = [f"{SEMANTIC_DIR}/{f}" for f in (f"{LOG_FILE}.1", LOG_FILE) if f in have]
    if not paths:
        return []
    entries = []
    for line in base.docker("exec", name, "tail", "-q", "-n", str(tail), *paths).splitlines():
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue  # a line still being written
    return entries[-tail:]


def set_capacity(topo: Topology, platform: str, switch: str, n: int) -> None:
    """Set the TCAM size. The file is replaced atomically, as hw.apply does. Routes already
    installed stay when n is below their number."""
    name = _check_target(topo, platform, switch)
    if type(n) is not int or n < 1:
        raise SaiError(f"capacity must be a whole number, at least 1, got {n!r}")
    tmp = f"{CAPACITY_PATH}.{secrets.token_hex(4)}.tmp"
    try:
        base.copy_text(name, json.dumps({"tcam_routes": n}) + "\n", tmp)
        base.docker("exec", name, "mv", "-f", tmp, CAPACITY_PATH)
    except BaseException:
        base.docker("exec", name, "rm", "-f", tmp, check=False)
        raise
