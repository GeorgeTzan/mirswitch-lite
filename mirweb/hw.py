"""The Chassis room's API: a mir switch's peripherals (mir only).

GET  /api/hw/{switch}[?topo=]            the stored hw-state, its momentary (flicker) value,
                                         the platform's front panel and the EEPROM fields
POST /api/hw/{switch} {path, value[, topo]}  mlab.hw.apply (it validates; 30/min per user)
GET  /api/hw/{switch}/reaction[?topo=&port=] the switch's own view, with fixed argv lists:
     show platform fan, show platform psustatus, show interfaces transceiver eeprom --dom
     <port>, and the last 20 syslog lines of thermalctld|psud|xcvrd|mirsw (a constant sh
     script, no request text). Cached REACTION_CACHE_S per (fabric, switch, port).
Without `topo` the deployed mir fabric is used (fabric-mir first). A vs/vpp topology is 400
("mir only"), no running mir fabric 409 ("mir only: ... not deployed").
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mirswitch.env import hwstate
from mirswitch.env.platforms import PLATFORMS
from mirweb import console
from mirweb.auth import current_user
from mirweb.limits import Bucket
from mlab import _sh
from mlab import hw as mhw
from mlab.topo import expand_ports

PLATFORM = "mir"
PREFERRED = ("fabric-mir",)
RATE = (30, 60)  # hardware changes per user per minute
REACTION_CACHE_S = 1.5
SYSLOG_SCRIPT = ("grep -a -E 'thermalctld|psud|xcvrd|mirsw' /var/log/syslog 2>/dev/null "
                 "| tail -n 20")


def target(lab, switch: str, topo: str | None = None):
    """(stem, Topology) of the mir fabric that `switch` is in; HTTPException otherwise."""
    if topo is not None:
        t = lab.topo(topo)  # 404 for an unknown stem
        if PLATFORM not in lab.topos[topo][1]:
            raise HTTPException(400, f"mir only: {topo} runs on {', '.join(lab.topos[topo][1])}, "
                                     "which have no hardware")
        if not lab.running(topo, PLATFORM):
            raise HTTPException(409, f"mir only: {topo} on mir is not deployed")
        stem = topo
    else:
        cands = [s for s, (_, plats) in lab.topos.items() if PLATFORM in plats]
        cands.sort(key=lambda s: (s not in PREFERRED, s))
        stem = next((s for s in cands if lab.running(s, PLATFORM)), None)
        if stem is None:
            raise HTTPException(409, "mir only: no mir fabric is deployed (Lab room: fabric-mir on mir)")
        t = lab.topo(stem)
    if switch not in {s.name for s in t.switches}:
        raise HTTPException(404, f"{switch!r} is not a switch of {stem}")
    return stem, t


def front_panel(topo, switch: str) -> dict:
    """The platform's ports (with their SONiC names here and the cable on each), fans,
    PSUs and thermals, from mirswitch.env.platforms."""
    sw = next(s for s in topo.switches if s.name == switch)
    pd = PLATFORMS[sw.hardware.platform]
    names: dict[int, list] = {}
    by_end = {}
    for port, sub, name in expand_ports(sw, PLATFORM):
        names.setdefault(port, []).append(name)
        by_end[(port, sub)] = name
    nodes = {s.name: s for s in topo.switches}
    links = {}
    for l in topo.links:
        for me, other in ((l.a, l.b), (l.b, l.a)):
            if me.node == switch:
                if other.node in nodes:
                    peer = {(p, s): n for p, s, n in expand_ports(nodes[other.node], PLATFORM)}
                    peer_port = peer.get((other.port, other.sub))
                else:
                    peer_port = "eth0"
                links[me.port] = {"peer": other.node, "peer_port": peer_port}
    return {"name": pd.name, "hwsku": pd.hwsku, "manufacturer": pd.manufacturer,
            "product_name": pd.product_name, "n_fans": pd.n_fans, "n_psus": pd.n_psus,
            "n_thermals": pd.n_thermals,
            "ports": [{"index": p.index, "lanes": list(p.lanes), "speed_g": p.speed_g,
                       "breakout_modes": list(p.breakout_modes), "names": names.get(p.index, []),
                       "link": links.get(p.index)} for p in pd.ports]}


class HwBody(BaseModel):
    path: str = Field(max_length=mhw.MAX_PATH)
    value: str = Field(max_length=64)
    topo: str | None = Field(None, max_length=64)


def _fail(e: Exception) -> HTTPException:
    if isinstance(e, mhw.HwError):
        return HTTPException(400, str(e))
    return HTTPException(502, f"switch not readable: {' '.join(str(e).split())[:300]}")


def router(lab, lab_lock=None, fault_lock=None, flows_lock=None) -> APIRouter:
    """With lab_lock: a change is refused (409 {busy}) while a deploy/reset/clear or an
    experiment holds it (an experiment deploys its own fab on mir); with fault_lock /
    flows_lock also while a cable-cut window is open or an Oracle volley sends packets (409
    {busy, kind: "faults"|"flows"}): an optic flicker would skew their measurement. Reads stay
    allowed."""
    r = APIRouter(prefix="/api/hw", dependencies=[Depends(current_user)])
    bucket = Bucket(*RATE)
    cache: dict = {}
    mu = threading.Lock()

    def view(stem, t, switch):
        try:
            state = mhw.get(t, PLATFORM, switch)
        except (mhw.HwError, _sh.ShellError, OSError) as e:
            raise _fail(e) from None
        sw = next(s for s in t.switches if s.name == switch)
        return {"topo": stem, "topo_name": t.name, "switch": switch, "state": state,
                "effective": hwstate.effective(state, time.time()), "at": time.time(),
                "platform": front_panel(t, switch),
                "hardware": {"platform": sw.hardware.platform, "serial": sw.hardware.serial,
                             "base_mac": sw.hardware.base_mac}}

    @r.get("/{switch}")
    def get(switch: str, topo: str | None = None):
        stem, t = target(lab, switch, topo)
        return view(stem, t, switch)

    @r.post("/{switch}")
    def set_(switch: str, body: HwBody, user: str = Depends(current_user)):
        stem, t = target(lab, switch, body.topo)
        if lab_lock is not None and lab_lock.owner is not None:
            return JSONResponse({"busy": lab_lock.owner}, status_code=409)
        held = console.holder((fault_lock, flows_lock))
        if held is not None:
            return JSONResponse({"busy": held[0], "kind": held[1]}, status_code=409)
        if not bucket.take(user):
            raise HTTPException(429, f"at most {RATE[0]} hardware changes per minute")
        try:
            mhw.apply(t, PLATFORM, switch, body.path, body.value)
        except (mhw.HwError, _sh.ShellError, OSError) as e:
            raise _fail(e) from None
        with mu:
            for k in [k for k in cache if k[:2] == (stem, switch)]:
                cache.pop(k)
        return view(stem, t, switch)

    @r.get("/{switch}/reaction")
    def reaction(switch: str, topo: str | None = None, port: str | None = None):
        stem, t = target(lab, switch, topo)
        sw = next(s for s in t.switches if s.name == switch)
        names = [n for _, _, n in expand_ports(sw, PLATFORM)]
        if port is None:
            used = {(l.a.port, l.a.sub) if l.a.node == switch else (l.b.port, l.b.sub)
                    for l in t.links if switch in (l.a.node, l.b.node)}
            port = next((n for p, s, n in expand_ports(sw, PLATFORM) if (p, s) in used), names[0])
        elif port not in names:
            raise HTTPException(400, f"{port!r} is not a port of {switch}")
        key = (stem, switch, port)
        with mu:
            hit = cache.get(key)
        if hit and time.monotonic() - hit[0] < REACTION_CACHE_S:
            return hit[1]
        cmds = {"fan": ["show", "platform", "fan"], "psu": ["show", "platform", "psustatus"],
                "dom": ["show", "interfaces", "transceiver", "eeprom", "--dom", port],
                "syslog": ["sh", "-c", SYSLOG_SCRIPT]}

        def one(item):
            k, argv = item
            try:
                out = console.run(t, PLATFORM, switch, argv, timeout=15)
            except Exception as e:  # noqa: BLE001 - shown in its box, the others still come
                out = {"rc": None, "stdout": "", "stderr": " ".join(str(e).split())[:300]}
            return k, {"argv": argv, **out}
        with ThreadPoolExecutor(max_workers=len(cmds)) as ex:
            res = dict(ex.map(one, cmds.items()))
        res.update(port=port, at=time.time(), switch=switch, topo=stem)
        with mu:
            cache[key] = (time.monotonic(), res)
        return res

    return r
