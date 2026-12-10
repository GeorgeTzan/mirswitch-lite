"""The X-ray room's API: what a mir switch's semantic adaptor made of SONiC's SAI calls.

GET /api/sai/{switch}/tables[?topo=]     mlab.sai.tables: prefixes, next hops, groups, used,
                                         capacity (the TCAM gauge)
GET /api/sai/{switch}/log?tail=50        mlab.sai.log: the last 1..500 SAI->VPP entries
GET /api/vppfib/{switch}?prefix=<cidr>   `vppctl show ip fib <cidr>` (ip6 fib for IPv6) with
                                         a fixed argv; the prefix must parse as an IP network
                                         and is passed in its normalised form. The answer
                                         carries the raw text and the load-balance buckets
                                         parsed from its forwarding section.
mir only, the fabric chosen as in hw.target.
"""
from __future__ import annotations

import ipaddress
import re

from fastapi import APIRouter, Depends, HTTPException, Query

from mirweb import console
from mirweb.auth import current_user
from mirweb.hw import PLATFORM, target
from mlab import _sh, sai

MAX_PREFIX = 64
_BUCKET = re.compile(r"\s*\[(\d+)\] \[@\d+\]: ip(?:v4|6) via (\S+) ([^:\s]+):")


def parse_fib(text: str) -> list[dict]:
    """[{bucket, via, iface}] from the forwarding section of `show ip fib <prefix>`."""
    out = []
    forwarding = False
    for line in text.splitlines():
        if line.strip().startswith("forwarding:"):
            forwarding = True
            continue
        m = _BUCKET.match(line) if forwarding else None
        if m:
            out.append({"bucket": int(m[1]), "via": m[2], "iface": m[3]})
    return out


def _prefix(text: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    if len(text) > MAX_PREFIX or not re.fullmatch(r"[0-9A-Fa-f.:/]+", text):
        raise HTTPException(400, "prefix must be an IP network like 192.168.12.0/24")
    try:
        return ipaddress.ip_network(text, strict=False)
    except ValueError:
        raise HTTPException(400, f"{text!r} is not an IP network") from None


def router(lab) -> APIRouter:
    r = APIRouter(prefix="/api", dependencies=[Depends(current_user)])

    def call(fn, *args):
        try:
            return fn(*args)
        except (sai.SaiError, _sh.ShellError, OSError) as e:
            raise HTTPException(502, f"switch not readable: {' '.join(str(e).split())[:300]}") from None

    @r.get("/sai/{switch}/tables")
    def tables(switch: str, topo: str | None = None):
        _, t = target(lab, switch, topo)
        return call(sai.tables, t, PLATFORM, switch)

    @r.get("/sai/{switch}/log")
    def log(switch: str, tail: int = Query(50, ge=1, le=500), topo: str | None = None):
        _, t = target(lab, switch, topo)
        return call(sai.log, t, PLATFORM, switch, tail)

    @r.get("/vppfib/{switch}")
    def vppfib(switch: str, prefix: str = Query(max_length=MAX_PREFIX), topo: str | None = None):
        net = _prefix(prefix)
        _, t = target(lab, switch, topo)
        argv = ["vppctl", "show", "ip" if net.version == 4 else "ip6", "fib", str(net)]
        out = call(console.run, t, PLATFORM, switch, argv)
        return {"prefix": str(net), "argv": argv, "rc": out["rc"], "text": out["stdout"],
                "stderr": out["stderr"], "buckets": parse_fib(out["stdout"])}

    return r
