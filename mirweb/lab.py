"""Lab API: the topology allowlist, lab status, per-link state and rates, deploy/reset jobs.

Topologies are the lab/topo/*.yml files found at startup, named by file stem (`fabric`,
`fabric-mir`, ...), never by path. A file whose switches carry `hardware` blocks runs on
mir only; the others on vs and vpp. Everything reaches the lab through the mlab Python API
(mlab.cli) or fixed argv lists.

Link rates: each refresh reads `portstat -j` once per switch (cached 2 s, so viewers do
not multiply the load). rx_pps/tx_pps are RX_OK/TX_OK deltas between two successive reads
(None until there are two, or when the counters are N/A: port counters not polled).
rx_bps/tx_bps are portstat's own RX_BPS/TX_BPS (SONiC's rate from its counter polls), in
bits/s, None when portstat says N/A. Nothing is ever filled with a placeholder number.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mirweb import jobs
from mirweb.auth import current_user
from mirweb.limits import Lock
from mlab import _sh, cli
from mlab.runtime import runtime_class
from mlab.topo import Topology, TopologyError, expand_ports, load_topology

CACHE_S = 2.0
STATUS_CACHE_S = 2.0  # status_cached(): the hw/sai/flows rooms' view of what runs
RATE_MAX_AGE_S = 60.0  # an older previous read gives no rate
PORTSTAT_TIMEOUT_S = 15
VS_VPP, MIR = ["vs", "vpp"], ["mir"]


def now() -> float:
    """The link cache's clock (tests patch it)."""
    return time.monotonic()


def _portstat(container: str) -> str:
    return _sh.run(_sh.priv(["docker", "exec", container, "portstat", "-j"]),
                   timeout=PORTSTAT_TIMEOUT_S)


def _counterpoll(container: str) -> None:
    """Turn on SONiC's port counter polling (the lab configs leave it off; E5/E7 do the same)."""
    _sh.run(_sh.priv(["docker", "exec", container, "counterpoll", "port", "enable"]),
            timeout=PORTSTAT_TIMEOUT_S)


def enable_counters(topo: Topology, platform: str, log) -> None:
    """counterpoll port enable on every switch, in parallel; a failure is logged, not fatal
    (the links then say "counters not polled")."""
    def one(sw):
        try:
            _counterpoll(cli.cname(topo, platform, sw.name))
            return None
        except (_sh.ShellError, OSError) as e:
            return f"{sw.name}: port counters not enabled: {' '.join(str(e).split())[:200]}"
    with ThreadPoolExecutor(max_workers=max(1, len(topo.switches))) as ex:
        errors = [e for e in ex.map(one, topo.switches) if e]
    for e in errors:
        log(e)
    log(f"counterpoll port enable on {len(topo.switches) - len(errors)} of "
        f"{len(topo.switches)} switches")


def _count(text) -> int | None:
    try:
        return int(str(text).replace(",", ""))
    except ValueError:
        return None


_BRATE = re.compile(r"([0-9.]+) (B|KB|MB|GB)/s")
_UNIT = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9}  # portstat's format_brate is decimal


def _bits(text) -> float | None:
    m = _BRATE.fullmatch(str(text).strip())
    return float(m.group(1)) * _UNIT[m.group(2)] * 8 if m else None


def parse_portstat(text: str) -> dict:
    """{iface: {up, rx_ok, tx_ok, rx_bps, tx_bps}} from `portstat -j`."""
    data = json.loads(text)
    return {i: {"up": v.get("STATE") == "U", "rx_ok": _count(v.get("RX_OK")),
                "tx_ok": _count(v.get("TX_OK")), "rx_bps": _bits(v.get("RX_BPS")),
                "tx_bps": _bits(v.get("TX_BPS"))}
            for i, v in data.items() if isinstance(v, dict)}


class LabBody(BaseModel):
    topo: str = Field(max_length=64)
    platform: str = Field(max_length=16)


class Lab:
    def __init__(self, repo_root: str) -> None:
        self.topos: dict[str, tuple[Topology, list[str]]] = {}
        d = os.path.join(repo_root, "lab", "topo")
        for f in sorted(os.listdir(d)):
            if not f.endswith(".yml"):
                continue
            try:
                topo = load_topology(os.path.join(d, f))
            except (TopologyError, OSError, ValueError) as e:
                print(f"mirweb: skipping topology {f}: {e}")
                continue
            plats = MIR if any(s.hardware for s in topo.switches) else VS_VPP
            self.topos[f[:-4]] = (topo, plats)
        self._cache: dict = {}  # (stem, platform) -> {"at", "links", "reads": {container: (t, parsed)}}
        self._key_locks: dict = {}
        self._status: tuple | None = None  # (at, status())
        self._status_lock = threading.Lock()  # one status() refresh at a time
        self._mu = threading.Lock()

    # --- lookups -------------------------------------------------------------------------
    def topo(self, stem: str) -> Topology:
        if stem not in self.topos:
            raise HTTPException(404, f"no topology {stem!r}")
        return self.topos[stem][0]

    def checked(self, stem: str, platform: str) -> Topology:
        topo = self.topo(stem)
        if platform not in self.topos[stem][1]:
            raise HTTPException(400, f"{stem} runs on {', '.join(self.topos[stem][1])}, "
                                     f"not {platform!r}")
        return topo

    def switch_names(self, stem: str) -> list[str]:
        return [s.name for s in self.topo(stem).switches]

    def stem_for(self, name: str, platform: str) -> str | None:
        for stem, (t, plats) in self.topos.items():
            if t.name == name and platform in plats:
                return stem
        return None

    # --- views ---------------------------------------------------------------------------
    def topologies(self) -> list[dict]:
        return [{"name": s, "platforms": list(p)} for s, (_, p) in self.topos.items()]

    def port_names(self, topo: Topology, platform: str) -> dict:
        """{node: {(port, sub): name}}; a host's one port is eth0."""
        out: dict = {h.name: {(0, None): "eth0"} for h in topo.hosts}
        for sw in topo.switches:
            out[sw.name] = {(p, s): n for p, s, n in expand_ports(sw, platform)}
        return out

    def topology(self, stem: str) -> dict:
        self.topo(stem)  # 404 for an unknown stem
        topo, plats = self.topos[stem]
        names = {p: self.port_names(topo, p) for p in plats}
        nodes = [{"name": s.name, "kind": "switch", "role": s.role, "asn": s.asn,
                  "loopback": s.loopback,
                  "hw_platform": s.hardware.platform if s.hardware else None}
                 for s in topo.switches]
        nodes += [{"name": h.name, "kind": "host", "ip": h.ip, "gateway": h.gateway}
                  for h in topo.hosts]
        links = [{"a": l.a.node, "a_end": str(l.a), "b": l.b.node, "b_end": str(l.b),
                  "subnet": l.subnet, "vlan": l.vlan,
                  "ports": {p: {"a": names[p][l.a.node].get((l.a.port, l.a.sub)),
                                "b": names[p][l.b.node].get((l.b.port, l.b.sub))} for p in plats}}
                 for l in topo.links]
        return {"name": stem, "topo_name": topo.name, "platforms": list(plats),
                "nodes": nodes, "links": links}

    def status_cached(self) -> dict:
        """status(), at most STATUS_CACHE_S old (rooms that poll every 2 s share one read)."""
        with self._mu:
            hit = self._status
        if hit is not None and now() - hit[0] < STATUS_CACHE_S:
            return hit[1]
        # one refresh at a time: while it runs, others get the last value (only a first read
        # waits), so slow docker calls do not pile up one per poll
        if not self._status_lock.acquire(blocking=hit is None):
            return hit[1]
        try:
            with self._mu:
                hit = self._status
            if hit is not None and now() - hit[0] < STATUS_CACHE_S:
                return hit[1]
            st = self.status()
            with self._mu:
                self._status = (now(), st)
            return st
        finally:
            self._status_lock.release()

    def running(self, stem: str, platform: str) -> bool:
        """Whether that fabric is deployed with at least one switch up (cached status)."""
        return any(d["topo"] == stem and d["platform"] == platform and d["state"] != "down"
                   and d.get("known") is not False for d in self.status_cached()["deployed"])

    def memory(self) -> dict:
        """MemAvailable and MemTotal (MB), and what each allowed fabric needs by mlab's
        per-switch estimate (the same numbers deploy's RAM check uses)."""
        info = {}
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                k, _, v = line.partition(":")
                if k in ("MemTotal", "MemAvailable"):
                    info[k] = int(v.split()[0]) // 1024
        needs = {}
        for stem, (topo, plats) in self.topos.items():
            for p in plats:
                per = runtime_class(p).mem_estimate_mb
                needs[f"{stem}/{p}"] = {"per_switch_mb": per, "mb": per * len(topo.switches)}
        return {"available_mb": info.get("MemAvailable"), "total_mb": info.get("MemTotal"),
                "needs": needs, "source": "/proc/meminfo; needs: mlab per-switch estimates"}

    def status(self) -> dict:
        """{"state": up|partial|down, "deployed": [...], "clean": bool|None, "containers": n};
        never raises. `clean` is the experiments' own check (no mlab container at all, stopped
        switches and host-only leftovers included); None when docker is unreadable."""
        try:
            rows = cli.labelled_containers()
        except Exception as e:  # docker down, etc.: the lab is not running, say so
            return {"state": "down", "deployed": [], "clean": None, "containers": None,
                    "error": " ".join(str(e).split())}
        deployed = []
        for name, plat in sorted({(r["topo"], r["platform"]) for r in rows if r["role"] == "switch"}):
            stem = self.stem_for(name, plat)
            if stem is None:  # e.g. an experiment's generated topology (star)
                switches = {r["name"]: "up" if r["state"] == "running" else "down"
                            for r in rows if (r["topo"], r["platform"], r["role"]) == (name, plat, "switch")}
                entry = {"topo": name, "known": False}
            else:
                try:
                    st = cli.status(self.topos[stem][0], plat)["switches"]
                    switches = {k: "up" if v == "running" else "down" for k, v in st.items()}
                except Exception:
                    switches = {s: "down" for s in self.switch_names(stem)}
                entry = {"topo": stem}
            ups = sum(v == "up" for v in switches.values())
            state = "down" if ups == 0 else "up" if ups == len(switches) else "partial"
            entry.update(platform=plat, state=state, switches=switches)
            deployed.append(entry)
        live = [d["state"] for d in deployed if d["state"] != "down"]
        overall = "down" if not live else "up" if all(s == "up" for s in live) else "partial"
        return {"state": overall, "deployed": deployed, "clean": not rows, "containers": len(rows)}

    def _read_switches(self, topo: Topology, platform: str) -> dict:
        """{switch: parsed portstat | error string}, read in parallel."""
        def one(sw):
            try:
                return sw.name, parse_portstat(_portstat(cli.cname(topo, platform, sw.name)))
            except (_sh.ShellError, ValueError, AttributeError) as e:
                return sw.name, f"{sw.name} not readable: {' '.join(str(e).split())[:200]}"
        with ThreadPoolExecutor(max_workers=max(1, len(topo.switches))) as ex:
            return dict(ex.map(one, topo.switches))

    def links(self, stem: str, platform: str) -> list[dict]:
        topo = self.checked(stem, platform)
        key = (stem, platform)
        with self._mu:
            klock = self._key_locks.setdefault(key, threading.Lock())
        c = self._cache.get(key)
        if c is not None and now() - c["at"] < CACHE_S:
            return c["links"]
        # one refresh at a time per fabric; while it runs, others get the last value marked
        # stale instead of parking a worker thread (only the very first read waits)
        if not klock.acquire(blocking=c is None):
            return [{**l, "stale": True} for l in c["links"]]
        try:
            c = self._cache.get(key)
            t = now()
            if c is not None and t - c["at"] < CACHE_S:
                return c["links"]
            prev = c["reads"] if c else {}
            reads = self._read_switches(topo, platform)
            t = now()
            names = self.port_names(topo, platform)
            switches = {s.name for s in topo.switches}
            out = []
            for l in topo.links:
                a_port = names[l.a.node].get((l.a.port, l.a.sub))
                b_port = names[l.b.node].get((l.b.port, l.b.sub))
                ends = [(l.a.node, a_port), (l.b.node, b_port)]
                sw_ends = [(n, p) for n, p in ends if n in switches]
                entry = {"a": l.a.node, "a_port": a_port, "b": l.b.node, "b_port": b_port,
                         "oper": "down", "rx_bps": None, "tx_bps": None,
                         "rx_pps": None, "tx_pps": None}
                errors = [reads[n] for n, _ in sw_ends if isinstance(reads[n], str)]
                if errors:
                    entry["error"] = "; ".join(errors)
                    out.append(entry)
                    continue
                ports = [reads[n].get(p) for n, p in sw_ends]
                entry["oper"] = "up" if ports and all(p and p["up"] for p in ports) else "down"
                n0, p0 = sw_ends[0]  # rates as seen from the first switch end
                cur = reads[n0].get(p0) or {}
                entry["rx_bps"], entry["tx_bps"] = cur.get("rx_bps"), cur.get("tx_bps")
                old = prev.get(n0)
                if old and isinstance(old[1], dict) and 0 < t - old[0] <= RATE_MAX_AGE_S:
                    before = old[1].get(p0) or {}
                    for k in ("rx", "tx"):
                        a, b = before.get(f"{k}_ok"), cur.get(f"{k}_ok")
                        if a is not None and b is not None and b >= a:
                            entry[f"{k}_pps"] = (b - a) / (t - old[0])
                out.append(entry)
            self._cache[key] = {"at": t, "links": out,
                                "reads": {n: (t, r) for n, r in reads.items()}}
            return out
        finally:
            klock.release()

    def forget(self, stem: str) -> None:
        """Drop cached link reads of a topology (after a deploy or reset)."""
        with self._mu:
            self._status = None
            for key in [k for k in self._cache if k[0] == stem]:
                self._cache.pop(key, None)


def router(lab: Lab, runner: jobs.Runner, lab_lock: Lock, fault_lock: Lock | None = None,
           flows_lock: Lock | None = None) -> APIRouter:
    """fault_lock / flows_lock: while a fault window is open (faults.py) or a flows job
    sends packets (flows.py) deploy/reset answer 409 {busy, kind}."""
    r = APIRouter(prefix="/api", dependencies=[Depends(current_user)])

    @r.get("/topologies")
    def topologies():
        return lab.topologies()

    @r.get("/lab")
    def lab_status():
        # cached: every open tab polls this every 4 s, and status() runs docker per fabric
        return lab.status_cached()

    @r.get("/lab/memory")
    def lab_memory():
        try:
            return lab.memory()
        except (OSError, ValueError) as e:
            raise HTTPException(503, f"memory unreadable: {e}") from None

    @r.get("/topology/{topo}")
    def topology(topo: str):
        return lab.topology(topo)

    @r.get("/links/{topo}/{platform}")
    def links(topo: str, platform: str):
        return lab.links(topo, platform)

    def _submit(kind: str, body: LabBody, fn):
        try:
            job = runner.submit(kind, fn, lab_lock, also_free=(fault_lock, flows_lock))
        except jobs.Busy as e:  # kind "faults": a cable-cut window is open (its job id)
            return JSONResponse({"busy": e.job_id, **({"kind": e.kind} if e.kind else {})},
                                status_code=409)
        return JSONResponse({"job": job}, status_code=202)

    @r.post("/lab/deploy", status_code=202)
    def deploy(body: LabBody):
        topo = lab.checked(body.topo, body.platform)

        def run(log):
            log(f"deploy {body.topo} (topology {topo.name}) on {body.platform}")
            try:
                timings = cli.deploy(topo, body.platform)
                enable_counters(topo, body.platform, log)
            finally:
                lab.forget(body.topo)
            log(f"deployed in {timings.get('total_s', 0):.1f} s" if isinstance(timings, dict) else "deployed")
            return {"timings": timings}
        return _submit("deploy", body, run)

    @r.post("/lab/reset", status_code=202)
    def reset(body: LabBody):
        topo = lab.checked(body.topo, body.platform)

        def run(log):
            log(f"reset {body.topo} (topology {topo.name}) on {body.platform}: destroy")
            try:
                cli.destroy(topo)
                log("destroyed; deploy")
                timings = cli.deploy(topo, body.platform)
                enable_counters(topo, body.platform, log)
            finally:
                lab.forget(body.topo)
            log(f"deployed in {timings.get('total_s', 0):.1f} s" if isinstance(timings, dict) else "deployed")
            return {"timings": timings}
        return _submit("reset", body, run)

    @r.post("/lab/clear", status_code=202)
    def clear():
        """Destroy every mlab container and link (mlab destroy --all): what an experiment
        needs before it starts, and the way out of an interrupted run's leftovers."""
        def run(log):
            log("clear the lab: destroy every mlab-labelled container and leftover link")
            try:
                cli.destroy_all()
            finally:
                for stem in lab.topos:
                    lab.forget(stem)
            log("lab cleared")
            return {"cleared": True}
        try:
            job = runner.submit("clear", run, lab_lock, also_free=(fault_lock, flows_lock))
        except jobs.Busy as e:
            return JSONResponse({"busy": e.job_id, **({"kind": e.kind} if e.kind else {})},
                                status_code=409)
        return JSONResponse({"job": job}, status_code=202)

    @r.get("/jobs/{job_id}")
    def job(job_id: str):
        j = runner.get(job_id)
        if j is None:
            raise HTTPException(404, "no such job")
        return j

    return r
