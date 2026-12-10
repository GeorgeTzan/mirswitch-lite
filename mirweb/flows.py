"""The Oracle: does the emulated leaf put a flow where the hardware model says? (E5 live)

POST /api/flows {n: 1..20, seed: int, [sport, dport]} starts a job (10 per minute per user,
one at a time, none while a deploy/reset/experiment or a cable cut runs) and answers 202 {job}. The flows are E5's
generator with the user's seed (mirswitch.exp.e5_paths.flows), or the one flow sport/dport
names (n must be 1). The job compares up to two fabrics, each only when deployed:
  mir: fabric-mir (topology `fab`) on mir
  vs:  fabric-b (`fbb`) on vs, else fabric (`fab`) on vs
For each deployed fabric it first reads leaf1's next hops for h2's subnet from the switch
(`show ip route <prefix> json`) and picks the hash platform the prediction uses (E5's
hash_platform: leaf1's own hardware on mir, production-ref's leaf1 on vs). Each flow then
gets the model's choice (ecmp.select) before anything is sent, so the UI can draw it as a
ghost, and, per fabric in parallel, E5's measurement: leaf1's uplink TX_OK from `portstat -j`,
PKTS packets of the flow from h1 (flowgen), SETTLE_S, the counters again, attribute().
A flow is scored (`<col>_match` true/false) only when one uplink took it; otherwise the
match is null and the path says why (unattributed: none/several reached the threshold).
A fabric that is not deployed is the string "not deployed" in every row; one that failed to
prepare is "error" (with the reason under `fabrics`). GET /api/flows/{job} returns the run
as it fills in.
"""
from __future__ import annotations

import collections
import ipaddress
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from mirswitch.exp import e5_paths
from mirswitch.hwmodel import ecmp
from mirweb import jobs
from mirweb.auth import current_user
from mirweb.limits import Bucket, Lock
from mlab import cli
from mlab.exp import common
from mlab.runtime import uses_hardware
from mlab.runtime.base import docker

COLUMNS = {"mir": [("fabric-mir", "mir")], "vs": [("fabric-b", "vs"), ("fabric", "vs")]}
RATE = (10, 60)  # flows jobs per user per minute
MAX_N = 20
KEEP = 30
LEAF = e5_paths.LEAF


class FlowsBody(BaseModel):
    n: int = Field(ge=1, le=MAX_N, strict=True)
    seed: int = Field(ge=0, le=2**31 - 1, strict=True)
    sport: int | None = Field(None, ge=1, le=65535, strict=True)
    dport: int | None = Field(None, ge=1, le=65535, strict=True)

    @model_validator(mode="after")
    def _one_flow(self):
        if (self.sport is None) != (self.dport is None):
            raise ValueError("give both sport and dport, or neither")
        if self.sport is not None and self.n != 1:
            raise ValueError("sport/dport name one flow: n must be 1")
        return self


def spine_of(topo, leaf: str = LEAF) -> dict[str, str]:
    """{next-hop IP: switch} for leaf's links to other switches (a link's a end holds the
    subnet's first address, b the second, as configgen assigns them)."""
    switches = {s.name for s in topo.switches}
    out = {}
    for l in topo.links:
        net = ipaddress.ip_network(l.subnet, strict=False)
        for me, other, addr in ((l.a.node, l.b.node, net[1]), (l.b.node, l.a.node, net[0])):
            if me == leaf and other in switches:
                out[str(addr)] = other
    return out


def prepare(topo, platform: str) -> dict:
    """What one fabric's measurement needs, read from its switches (E5's steps)."""
    leaf = cli.cname(topo, platform, LEAF)
    h2 = next(h for h in topo.hosts if h.name == "h2")
    prefix = str(ipaddress.ip_interface(h2.ip).network)
    raw = json.loads(docker("exec", leaf, "vtysh", "-c", f"show ip route {prefix} json"))
    members = e5_paths.route_members(raw, prefix)
    if len(members) != 2:
        raise RuntimeError(f"{LEAF} has {len(members)} active next hops for {prefix} "
                           f"({', '.join(members) or 'none'}); the fabric is not converged")
    hp, hp_src = e5_paths.hash_platform(topo, platform)
    loaded = None
    if uses_hardware(platform):
        loaded, _ = e5_paths.hash_log(leaf, hp)
    ifaces = [members[nh] for nh in ecmp.sort_members(list(members))]
    e5_paths._wait_counters(leaf, ifaces)  # counters polled (the lab deploy turns them on)
    return {"leaf": leaf, "h1": cli.cname(topo, platform, "h1"), "members": members,
            "ifaces": ifaces, "hash_platform": hp, "hash_platform_source": hp_src,
            "prefix": prefix, "spine_of": spine_of(topo), "hash_loaded": loaded,
            "src": common.host_ip(topo, "h1"), "dst": common.host_ip(topo, "h2"),
            "platform": platform}


def send(prep: dict, flow: ecmp.Flow) -> dict:
    """E5's per-flow measurement: {nh, iface, delta, reason} (nh None: unattributed)."""
    before = e5_paths._wait_counters(prep["leaf"], prep["ifaces"])
    docker("exec", prep["h1"], "flowgen", "-n", str(e5_paths.PKTS), "--sport", str(flow.src_port),
           "--dport", str(flow.dst_port), flow.dst_ip)
    time.sleep(e5_paths.SETTLE_S)
    after = e5_paths._wait_counters(prep["leaf"], prep["ifaces"])
    up = e5_paths.attribute(before, after, e5_paths.THRESHOLD)
    delta = {i: after[i] - before[i] for i in prep["ifaces"]}
    nh = next((n for n, i in prep["members"].items() if i == up), None) if up else None
    return {"nh": nh, "iface": up, "delta": delta,
            "reason": None if up else e5_paths.unattributed_reason(delta, e5_paths.THRESHOLD)}


def _flow_view(f: ecmp.Flow) -> dict:
    return {"src_ip": f.src_ip, "dst_ip": f.dst_ip, "proto": f.proto,
            "src_port": f.src_port, "dst_port": f.dst_port}


class FlowRun:
    def __init__(self, job_id: str, body: FlowsBody) -> None:
        self.id, self.n, self.seed = job_id, body.n, body.seed
        self.state = "running"
        self.fabrics: dict = {}
        self.flows: list[dict] = []
        self.current: int | None = None
        self.error: str | None = None
        self._mu = threading.Lock()

    def view(self) -> dict:
        with self._mu:
            return {"id": self.id, "state": self.state, "n": self.n, "seed": self.seed,
                    "fabrics": json.loads(json.dumps(self.fabrics)),
                    "flows": json.loads(json.dumps(self.flows)), "current": self.current,
                    "error": self.error, "pkts_per_flow": e5_paths.PKTS,
                    "threshold": e5_paths.THRESHOLD, "settle_s": e5_paths.SETTLE_S}


def _measure(run: FlowRun, targets: dict, body: FlowsBody, log) -> None:
    """targets: {col: (stem, platform, topo) or None}."""
    preps = {}
    for col, t in targets.items():
        # every write under run._mu: view() serialises the dict under it (a poll during
        # prepare must not see it change size)
        if t is None:
            with run._mu:
                run.fabrics[col] = {"state": "not deployed",
                                    "wants": [f"{s} on {p}" for s, p in COLUMNS[col]]}
            continue
        stem, plat, topo = t
        try:
            preps[col] = prepare(topo, plat)
            p = preps[col]
            with run._mu:
                run.fabrics[col] = {"state": "ready", "topo": stem, "platform": plat,
                                    "topo_name": topo.name, "prefix": p["prefix"],
                                    "members": p["members"], "spine_of": p["spine_of"],
                                    "hash_platform": p["hash_platform"],
                                    "hash_platform_source": p["hash_platform_source"],
                                    "hash_loaded": p["hash_loaded"]}
            log(f"{col}: {stem} on {plat}, next hops {p['members']}, hash {p['hash_platform']}")
        except Exception as e:  # noqa: BLE001 - reported per fabric, the other one still runs
            why = " ".join(f"{type(e).__name__}: {e}".split())[:300]
            with run._mu:
                run.fabrics[col] = {"state": "error", "topo": stem, "platform": plat, "error": why}
            log(f"{col}: {why}")
    if not preps:
        raise RuntimeError("no fabric could be prepared: " + "; ".join(
            f"{c}: {f.get('error') or f['state']}" for c, f in run.fabrics.items()))
    first = next(iter(preps.values()))
    if body.sport is not None:
        fl = [ecmp.Flow(first["src"], first["dst"], 17, body.sport, body.dport)]
    else:
        fl = e5_paths.flows(body.n, first["src"], first["dst"], seed=body.seed)
    with ThreadPoolExecutor(max_workers=max(1, len(preps))) as ex:
        for i, f in enumerate(fl):
            models = {}
            for col, p in preps.items():
                nh = ecmp.select(p["hash_platform"], f, list(p["members"]))
                models[col] = {"nh": nh, "spine": p["spine_of"].get(nh)}
            rec = {"i": i, "flow": _flow_view(f), "model_path": next(iter(models.values()))}
            if any(m != rec["model_path"] for m in models.values()):
                rec["model_paths"] = models  # the fabrics' members differ: one model each
            with run._mu:
                states = {c: f.get("state") for c, f in run.fabrics.items()}
            for col in COLUMNS:
                fab = {"state": states.get(col)}
                rec[f"{col}_path"] = (None if col in preps else
                                      "error" if fab.get("state") == "error" else "not deployed")
                rec[f"{col}_match"] = None
            with run._mu:
                run.flows.append(rec)
                run.current = i
            futures = {col: ex.submit(send, p, f) for col, p in preps.items()}
            for col, fut in futures.items():
                try:
                    got = fut.result()
                except Exception as e:  # noqa: BLE001 - this flow on this fabric only
                    path, match = {"error": " ".join(str(e).split())[:200] or type(e).__name__}, None
                else:
                    sp = preps[col]["spine_of"].get(got["nh"]) if got["nh"] else None
                    path = {"nh": got["nh"], "spine": sp, "delta": got["delta"]}
                    if got["nh"] is None:
                        path["unattributed"] = got["reason"]
                        match = None
                    else:
                        path["iface"] = got["iface"]
                        match = got["nh"] == models[col]["nh"]
                with run._mu:
                    rec[f"{col}_path"], rec[f"{col}_match"] = path, match
            log(f"flow {i}: sport {f.src_port} dport {f.dst_port} model {rec['model_path']['spine']} "
                + " ".join(f"{c} {rec[f'{c}_match']}" for c in preps))
    with run._mu:
        run.current = None


def router(lab, runner: jobs.Runner, lab_lock: Lock, flows_lock: Lock,
           fault_lock: Lock | None = None) -> APIRouter:
    """A volley refuses while a deploy/reset/experiment (lab_lock) or a cable-cut window
    (fault_lock, 409 kind "faults") runs; a cut refuses while a volley runs."""
    r = APIRouter(prefix="/api", dependencies=[Depends(current_user)])
    bucket = Bucket(*RATE)
    runs: collections.OrderedDict[str, FlowRun] = collections.OrderedDict()

    def targets() -> dict:
        out = {}
        for col, cands in COLUMNS.items():
            out[col] = next(((s, p, lab.topo(s)) for s, p in cands
                             if s in lab.topos and lab.running(s, p)), None)
        return out

    @r.post("/flows", status_code=202)
    def start(body: FlowsBody, user: str = Depends(current_user)):
        if not bucket.take(user):
            raise HTTPException(429, f"at most {RATE[0]} flow runs per minute; wait a moment")
        t = targets()
        if all(v is None for v in t.values()):
            raise HTTPException(409, "not deployed: deploy fabric-mir on mir and/or fabric-b on vs "
                                     "(Lab room) to compare paths")
        holder: dict = {}

        def fn(log):
            run = holder["run"]
            try:
                _measure(run, t, body, log)
                run.state = "done"
            except BaseException as e:
                run.error = " ".join(str(e).split())[:300] or type(e).__name__
                run.state = "failed"
                raise
            return {"flows": len(run.flows)}
        # the run object must exist before the job can run: create it under a placeholder id
        run = FlowRun("pending", body)
        holder["run"] = run
        try:
            job = runner.submit("flows", fn, flows_lock, also_free=(lab_lock, fault_lock))
        except jobs.Busy as e:
            return JSONResponse({"busy": e.job_id, **({"kind": e.kind} if e.kind else {})},
                                status_code=409)
        run.id = job
        runs[job] = run
        while len(runs) > KEEP:
            runs.popitem(last=False)
        return JSONResponse({"job": job}, status_code=202)

    @r.get("/flows/{job_id}")
    def view(job_id: str):
        run = runs.get(job_id)
        if run is None:
            raise HTTPException(404, "no such flows job")
        return run.view()

    return r
