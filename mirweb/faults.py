"""Cut a cable: `config interface shutdown|startup` on a switch-switch port, and the measured
detection timeline that follows.

POST /api/faults/link {topo, platform, switch, port, action: down|up} checks that the port is
one end of a switch-switch link of that topology (by the platform's own port names), then
starts a fault job and answers 202 {job, link}. The job:
  1. starts one poller per switch end of the link: a sh loop inside the switch container that
     for WINDOW_S (+ a margin) reads, back to back with a POLL_PAUSE_S pause, the port's oper
     state (APPL_DB PORT_TABLE oper_status), the BGP state of the session to the other end
     (vtysh show bgp neighbors <peer> json) and, when the topology enables BFD, that peer's
     BFD status, and prints `<epoch> o=<oper> g=<bgp> b=<bfd>` (the stamp is taken after the
     reads returned, so a change is seen at most one sample period after it happened);
  2. once each poller gave a first sample, stamps t0 (host epoch: containers share the host
     clock) and runs the command through the console runner (console.run, an argv list);
  3. for WINDOW_S after t0 turns every change of a polled value into an event
     {t_ms since t0, switch, what: port|bgp|bfd, from, to, sample_gap_ms}.
Only measured values are reported; a value the switch did not answer is left out, not guessed.
The timeline streams over WS /ws/faults/{job} and is readable at GET /api/faults/{job}.
One fault job at a time (409 {busy}), and none while a deploy/reset/clear/experiment holds the
lab lock (409 {busy, kind: lab}) or an Oracle volley runs (409 {busy, kind: flows}).

The poller's sh script holds only values taken from the topology file (a port name of the form
EthernetN and IP addresses from the link's subnet), never text from the request.
"""
from __future__ import annotations

import asyncio
import collections
import ipaddress
import re
import secrets
import statistics
import subprocess
import threading
import time
from typing import Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mirweb import console
from mirweb.auth import current_user, ws_user
from mirweb.limits import Lock, Slots
from mlab import _sh, cli

WINDOW_S = 15.0
POLL_PAUSE_S = 0.05     # pause between samples; vtysh itself takes ~25 ms per call
BASELINE_TIMEOUT_S = 10.0
KEEP = 20
WS_PER_USER = 4  # open timeline sockets per user
_PORT = re.compile(r"Ethernet[0-9]{1,4}")
_SAMPLE = re.compile(r"(\d+\.\d+) o=(\S*) g=(\S*) b=(\S*)")
FIELDS = ("port", "bgp", "bfd")


def clock() -> float:
    """Epoch seconds (tests patch it). The containers' `date` reads the same clock."""
    return time.time()


def poll_script(port: str, peer: str, bfd: bool, seconds: float) -> str:
    if not _PORT.fullmatch(port):
        raise ValueError(f"bad port {port!r}")
    peer = str(ipaddress.ip_address(peer))
    b = (f"b=$(vtysh -c 'show bfd peer {peer} json' 2>/dev/null | grep -o '\"status\": *\"[a-z]*\"'"
         f" | head -n1 | tr -dc 'a-z:' | cut -d: -f2); " if bfd else "b=; ")
    return (f"end=$(( $(date +%s) + {int(seconds) + 2} )); while [ $(date +%s) -lt $end ]; do "
            f"o=$(redis-cli -n 0 HGET PORT_TABLE:{port} oper_status 2>/dev/null); "
            f"g=$(vtysh -c 'show bgp neighbors {peer} json' 2>/dev/null | grep -o '\"bgpState\": *\"[A-Za-z]*\"'"
            f" | head -n1 | tr -dc 'A-Za-z:' | cut -d: -f2); "
            f"{b}"
            f'echo "$(date +%s.%N) o=$o g=$g b=$b"; sleep {POLL_PAUSE_S}; done')


def parse_sample(line: str) -> tuple[float, dict] | None:
    m = _SAMPLE.fullmatch(line.strip())
    if not m:
        return None
    return float(m[1]), {f: (v or None) for f, v in zip(FIELDS, m.groups()[1:])}


def _poll_lines(container: str, script: str) -> Iterator[str]:
    """Lines of the in-container poller as they come; the process is killed when the
    iteration stops (tests patch this)."""
    p = subprocess.Popen(_sh.priv(["docker", "exec", container, "sh", "-c", script]),
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    try:
        assert p.stdout is not None
        yield from p.stdout
    finally:
        p.kill()
        p.wait(timeout=5)


class FaultBody(BaseModel):
    topo: str = Field(max_length=64)
    platform: str = Field(max_length=16)
    switch: str = Field(max_length=64)
    port: str = Field(max_length=32)
    action: Literal["down", "up"]


class Timeline:
    def __init__(self, job_id: str, link: dict, action: str, switch: str, bfd: bool) -> None:
        self.id, self.link, self.action, self.switch, self.bfd = job_id, link, action, switch, bfd
        self.state = "running"
        self.t0: float | None = None
        self.events: list[dict] = []
        self.poll_period_ms: dict = {}
        self.errors: list[str] = []
        self._mu = threading.Lock()

    def add(self, **event) -> None:
        with self._mu:
            self.events.append(event)

    def snapshot(self) -> list[dict]:
        with self._mu:
            return list(self.events)

    def view(self) -> dict:
        return {"id": self.id, "state": self.state, "link": self.link, "action": self.action,
                "switch": self.switch, "t0": self.t0, "window_s": WINDOW_S, "bfd": self.bfd,
                "events": sorted(self.snapshot(), key=lambda e: e["t_ms"]),
                "poll_period_ms": self.poll_period_ms, "errors": list(self.errors)}


def _period_ms(ts: list[float]) -> float | None:
    d = [b - a for a, b in zip(ts, ts[1:])]
    return round(statistics.median(d) * 1000, 1) if d else None


def _measure(tl: Timeline, topo, platform: str, ends: list[dict]) -> None:
    """The fault job body: pollers, t0, the command, the change events (see module doc)."""
    samples: dict[str, list] = {e["switch"]: [] for e in ends}
    finished = {e["switch"]: threading.Event() for e in ends}
    stop = threading.Event()

    def reader(end: dict) -> None:
        sw = end["switch"]
        try:
            script = poll_script(end["port"], end["peer"], tl.bfd, WINDOW_S)
            for line in _poll_lines(cli.cname(topo, platform, sw), script):
                s = parse_sample(line)
                if s:
                    samples[sw].append(s)
                if stop.is_set():
                    break
        except Exception as e:  # the switch is gone, docker failed: say so on the timeline
            tl.errors.append(f"{sw} poller: {' '.join(str(e).split())[:200]}")
        finally:
            finished[sw].set()

    for end in ends:
        threading.Thread(target=reader, args=(end,), daemon=True, name=f"fault-poll-{end['switch']}").start()
    wait_until = time.monotonic() + BASELINE_TIMEOUT_S
    while time.monotonic() < wait_until and not all(samples[s] or finished[s].is_set() for s in samples):
        time.sleep(0.02)
    for s in samples:
        if not samples[s]:
            tl.errors.append(f"{s}: no sample before the command; its changes are not measured")

    near = ends[0]
    verb = "shutdown" if tl.action == "down" else "startup"
    argv = ["config", "interface", verb, near["port"]]
    t0 = tl.t0 = clock()
    tl.add(t_ms=0.0, what="command", switch=near["switch"], detail=" ".join(argv))
    out = console.run(topo, platform, near["switch"], argv)
    tl.add(t_ms=round((clock() - t0) * 1000, 1), what="returned", switch=near["switch"],
           rc=out["rc"], detail=(out.get("stderr") or out.get("stdout") or "").strip()[:300])

    scanned = {s: 0 for s in samples}
    known: dict[str, dict] = {s: {} for s in samples}  # last value read per field
    last_ts: dict[str, float | None] = {s: None for s in samples}

    def scan() -> None:
        for sw, lst in samples.items():
            n = len(lst)
            for ts, st in lst[scanned[sw]:n]:
                for f in FIELDS:
                    v, old = st[f], known[sw].get(f)
                    if v is None:
                        continue
                    if old is not None and v != old and ts >= t0:
                        tl.add(t_ms=round((ts - t0) * 1000, 1), what=f, switch=sw, **{"from": old},
                               to=v, sample_gap_ms=None if last_ts[sw] is None
                               else round((ts - last_ts[sw]) * 1000, 1))
                    known[sw][f] = v
                last_ts[sw] = ts
            scanned[sw] = n

    deadline = time.monotonic() + WINDOW_S
    while time.monotonic() < deadline and not all(f.is_set() for f in finished.values()):
        scan()
        time.sleep(0.05)
    stop.set()
    scan()
    tl.poll_period_ms = {s: _period_ms([t for t, _ in lst]) for s, lst in samples.items()}


def router(lab, lab_lock: Lock, fault_lock: Lock | None = None,
           flows_lock: Lock | None = None) -> APIRouter:
    """fault_lock is shared with the lab router: deploy/reset refuse while it is held. A cut
    also refuses while a flows volley runs (flows_lock; 409 kind "flows"), and the volley
    while a cut window is open: either would skew the other's measurement."""
    r = APIRouter()
    fault_lock = fault_lock or Lock("faults")
    sockets = Slots(WS_PER_USER)
    jobs: collections.OrderedDict[str, Timeline] = collections.OrderedDict()

    def ends_of(body: FaultBody):
        topo = lab.checked(body.topo, body.platform)
        switches = {s.name for s in topo.switches}
        if body.switch not in switches:
            raise HTTPException(400, f"{body.switch!r} is not a switch of {body.topo}")
        names = lab.port_names(topo, body.platform)
        for l in topo.links:
            pa = names[l.a.node].get((l.a.port, l.a.sub))
            pb = names[l.b.node].get((l.b.port, l.b.sub))
            net = ipaddress.ip_network(l.subnet, strict=False)
            a = {"switch": l.a.node, "port": pa, "addr": str(net[0])}
            b = {"switch": l.b.node, "port": pb, "addr": str(net[1])}
            for me, other in ((a, b), (b, a)):
                if me["switch"] == body.switch and me["port"] == body.port:
                    if other["switch"] not in switches:
                        raise HTTPException(400, f"{body.switch} {body.port} faces host "
                                                 f"{other['switch']}: only switch-switch links")
                    link = {"a": a["switch"], "a_port": a["port"], "b": b["switch"], "b_port": b["port"]}
                    ends = [{"switch": me["switch"], "port": me["port"], "peer": other["addr"]},
                            {"switch": other["switch"], "port": other["port"], "peer": me["addr"]}]
                    return topo, link, ends
        raise HTTPException(400, f"{body.port!r} is not a switch-switch port of {body.switch} "
                                 f"in {body.topo} on {body.platform}")

    @r.post("/api/faults/link", status_code=202, dependencies=[Depends(current_user)])
    def link_fault(body: FaultBody):
        topo, link, ends = ends_of(body)
        job_id = secrets.token_hex(8)
        if not fault_lock.acquire(job_id):
            return JSONResponse({"busy": fault_lock.owner}, status_code=409)
        # checked after taking our lock (deploy does the reverse), so the two cannot both run
        if lab_lock.owner is not None:
            owner = lab_lock.owner
            fault_lock.release()
            return JSONResponse({"busy": owner, "kind": "lab"}, status_code=409)
        if flows_lock is not None and flows_lock.owner is not None:
            owner = flows_lock.owner
            fault_lock.release()
            return JSONResponse({"busy": owner, "kind": "flows"}, status_code=409)
        tl = Timeline(job_id, link, body.action, body.switch, topo.bfd is not None)
        jobs[job_id] = tl
        while len(jobs) > KEEP:
            jobs.popitem(last=False)

        def run() -> None:
            state = "failed"
            try:
                _measure(tl, topo, body.platform, ends)
                state = "done"
            except Exception as e:
                tl.errors.append(f"error: {' '.join(str(e).split())[:300] or type(e).__name__}")
            finally:
                lab.forget(body.topo)  # the next /api/links read shows the new oper state
                fault_lock.release()  # first: a client that sees the end may cut the next cable
                tl.state = state
        threading.Thread(target=run, daemon=True, name=f"fault-{job_id}").start()
        return JSONResponse({"job": job_id, "link": link}, status_code=202)

    @r.get("/api/faults/{job_id}", dependencies=[Depends(current_user)])
    def fault(job_id: str):
        tl = jobs.get(job_id)
        if tl is None:
            raise HTTPException(404, "no such fault job")
        return tl.view()

    @r.websocket("/ws/faults/{job_id}")
    async def fault_ws(ws: WebSocket, job_id: str):
        user = ws_user(ws)
        await ws.accept()
        if user is None:
            await ws.send_json({"error": "login required", "code": 401})
            await ws.close(code=4401)
            return
        tl = jobs.get(job_id)
        if tl is None:
            await ws.send_json({"error": "no such fault job", "code": 404})
            await ws.close(code=4404)
            return
        if not sockets.acquire(user):
            await ws.send_json({"error": f"at most {WS_PER_USER} timeline sockets per user", "code": 429})
            await ws.close(code=4429)
            return
        sent = 0
        try:
            while True:
                if ws_user(ws) is None:  # logged out, expired or password changed meanwhile
                    await ws.send_json({"error": "login required", "code": 401})
                    await ws.close(code=4401)
                    return
                running = tl.state == "running"  # read before the events: none can be missed
                events = tl.snapshot()
                for e in events[sent:]:
                    await ws.send_json({"event": e})
                sent = len(events)
                if not running:
                    v = tl.view()
                    v.pop("events")
                    await ws.send_json({"done": v})
                    await ws.close()
                    return
                await asyncio.sleep(0.05)
        except WebSocketDisconnect:
            return
        finally:
            sockets.release(user)

    return r
