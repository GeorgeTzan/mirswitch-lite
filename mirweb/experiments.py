"""The experiments (Lab room cards): the registry, their committed runs, figures, raw data, and
running one as a job.

GET  /api/exp                         every mlab.exp.REGISTRY name with its title, the paper
                                      figure or table it corresponds to, the platforms it runs
                                      on and its figures; plus the running experiment, if any
GET  /api/exp/{name}/runs             completed runs (summary.json with "complete": true),
                                      quick and failed ones included and marked, oldest first
GET  /api/exp/{name}/runs/{run_id}/figure.png[?fig=i&platform=p]
                                      the experiment's chart function (mlab.exp.charts or the
                                      experiment's own fig_*) drawn from that one run, on
                                      demand, then cached by summary.json's mtime
GET  /api/exp/{name}/runs/{run_id}/raw.tar.gz[?platform=p]
                                      the run directory as a gzip tar (regular files only;
                                      one at a time per user, 2 in all, 6 a minute per user)
POST /api/exp/{name} {platform, quick}  a job: `python -m mlab.exp <name> --platform <p>
                                      [--quick]` as a fixed argv list, its output the job log.

run_id must match RUN_ID, platform must be a known platform, otherwise 404: nothing from the
request is used to build a path but those two checked values and the registry's own directory
name. An experiment deploys its own fabric, so:
  - it takes the lab lock (no deploy/reset/clear, cable cut, volley or hw change meanwhile) and
    refuses while a cable cut or a volley runs; one experiment at a time globally follows;
  - it refuses while any mlab container exists (the experiment itself would: require_clean_lab);
    the Lab room's "Clear the lab" (POST /api/lab/clear) removes them;
  - 3 runs per hour per user (refused requests do not count).
"""
from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from mirweb import jobs
from mirweb.auth import current_user
from mirweb.limits import Bucket, Lock, Slots
from mlab import cli
from mlab.exp import REGISTRY, common

RUN_ID = re.compile(r"\d{8}T\d{6}Z")
RATE = (3, 3600)  # experiment runs per user per hour
TIMEOUT_S = 8 * 3600  # a full E3 sweep takes hours; past this the process group is killed
MAX_RAW = 512 * 1024 * 1024  # a run directory bigger than this is not packed
RAW_RATE = (6, 60)  # raw.tar.gz downloads per user per minute
RAW_TOTAL = 2  # raw.tar.gz packed at once, all users
ALL = ["vs", "vpp", "mir"]

# name (REGISTRY key) -> what the card shows. dir: the results directory the experiment writes
# (docs/results/<dir>/<platform>/<run_id>). figures: (label, "module:function") drawn from a
# list of runs; none: the card shows the run's numbers instead. highlights: summary keys shown.
CATALOG: dict[str, dict] = {
    "e1": {"title": "Feature checklist", "paper": "Table 2", "dir": "e1_features",
           "platforms": ALL, "figures": [],
           "highlights": ["passed", "failed", "not_attempted"],
           "about": "Each SONiC feature row checked live: BGP, BFD, IPv4/IPv6, platform commands, "
                    "syseeprom, SFP, fan/PSU, breakout, drop counters, VLANIF."},
    "e2_pps": {"title": "Packet-forwarding rate", "paper": "Fig. 8a/8b", "dir": "e2_pps",
               "platforms": ALL,
               "figures": [("Fig. 8a", "mlab.exp.charts:fig_e2a"), ("Fig. 8b", "mlab.exp.charts:fig_e2b")],
               "highlights": ["seconds"],
               "about": "iperf3 UDP through one switch: rate vs packet size, then vs ports in use."},
    "e3_scale": {"title": "Scale: CPU, RAM, loss, build time", "paper": "Fig. 9a-c, Fig. 10",
                 "dir": "e3_scale", "platforms": ALL,
                 "figures": [("Fig. 9a-c", "mlab.exp.charts:fig_e3"), ("Fig. 10", "mlab.exp.charts:fig_e8")],
                 "highlights": [],
                 "about": "Growing spine-leaf fabrics until RAM or swap says stop."},
    "e4_ged": {"title": "Topology similarity", "paper": "Fig. 12", "dir": "e4_ged",
               "platforms": ALL, "figures": [],
               "highlights": ["similarity", "ged", "variant", "timeout_hit"],
               "about": "Graph edit distance between the emulated and a reference production topology."},
    "e5": {"title": "ECMP path consistency", "paper": "Fig. 13", "dir": "e5_paths",
           "platforms": ALL, "figures": [("Fig. 13", "mirswitch.exp.e5_paths:fig_e5")],
           "highlights": ["rate", "consistent", "n", "unattributed", "hash_platform"],
           "about": "Does each flow take the spine the hardware hash model predicts? (the Oracle, in bulk)"},
    "e6_bfd": {"title": "BFD stability and failover", "paper": "§2.2.1 (claim, no figure)",
               "dir": "e6_bfd", "platforms": ALL,
               "figures": [("BFD", "mlab.exp.charts:fig_e6")], "highlights": ["bfd_up_s", "bgp_up_s"],
               "about": "BFD 100 ms x 3: state changes idle and under load, and link-down failover."},
    "e7": {"title": "Link-utilisation deviation", "paper": "Fig. 14", "dir": "e7_util",
           "platforms": ALL, "figures": [("Fig. 14", "mirswitch.exp.e7_util:fig_e7")],
           "highlights": ["std_dev_pp", "even_split_baseline_pp", "pkts_total"],
           "about": "Zipf flows across the fabric: measured link shares vs the hash model's."},
    "pmon_load": {"title": "pmon poll cost", "paper": "none (our own check)", "dir": "pmon_load",
                  "platforms": ["mir", "vpp"], "figures": [], "highlights": ["window_s"],
                  "about": "CPU and syslog cost of mir's shortened xcvrd/thermalctld polls."},
    "vpp_txoff": {"title": "Host veth tx-offload", "paper": "none (our own check)", "dir": "vpp-txoff",
                  "platforms": ["vs", "vpp"],
                  "figures": [("TCP", "mlab.exp.charts:fig_vpp_txoff")], "highlights": ["host_tx_offload"],
                  "about": "Does TCP cross the fabric with TX checksum offload left on the host veths?"},
}


class ExpBody(BaseModel):
    platform: str = Field(max_length=16)
    quick: bool = Field(strict=True)


def _run_process(argv: list[str], cwd: str, log, timeout: float) -> int:
    """Run argv (no shell), every output line to log; the exit code. Past `timeout` the
    process group is killed (rc -9). Tests patch this."""
    p = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1,
                         start_new_session=True)
    killer = threading.Timer(timeout, lambda: _kill(p))
    killer.daemon = True
    killer.start()
    try:
        assert p.stdout is not None
        for line in p.stdout:
            log(line.rstrip("\n")[:500])
        return p.wait()
    finally:
        killer.cancel()
        if p.poll() is None:
            _kill(p)
            p.wait()


def _kill(p) -> None:
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _duration(summary: dict) -> int | None:
    try:
        a, b = (datetime.strptime(summary[k], "%Y-%m-%dT%H:%M:%SZ") for k in ("started", "finished"))
    except (KeyError, TypeError, ValueError):
        return None
    return int((b - a).total_seconds())


def _linked(d: Path, p: Path) -> bool:
    """Whether p, or a directory between the run directory d and p, is a symlink (checked on
    the real paths under d; p not under d counts as linked)."""
    q = p
    while q != d:
        if q.is_symlink() or q.parent == q:
            return True
        q = q.parent
    return False


def _scalar(v) -> bool:
    return isinstance(v, (str, int, float, bool)) or v is None


class Experiments:
    def __init__(self, results_root: str, cache_dir: str, repo_root: str) -> None:
        self.root = Path(results_root).resolve()
        self.cache = Path(cache_dir)
        self.repo = repo_root
        self._render = threading.Lock()  # one figure drawn at a time (CPU, matplotlib state)

    # --- lookups (404 for anything not exactly known) --------------------------------------
    def entry(self, name: str) -> dict:
        if name not in CATALOG or name not in REGISTRY:
            raise HTTPException(404, f"no experiment {name!r}")
        return CATALOG[name]

    def runs(self, name: str) -> list[dict]:
        e = self.entry(name)
        out = []
        for r in common.load_runs(e["dir"], root=self.root, include_quick=True, include_errors=True):
            out.append({"run_id": r["run_id"], "platform": r["platform"],
                        "status": common.run_status(r), "quick": bool(r.get("quick")),
                        "started": r.get("started"), "finished": r.get("finished"),
                        "duration_s": _duration(r), "git_rev": r.get("git_rev"),
                        "error": r.get("error") if _scalar(r.get("error")) else str(r.get("error")),
                        "highlights": {k: r[k] for k in e["highlights"] if k in r and _scalar(r[k])}})
        return out

    def run_dir(self, name: str, run_id: str, platform: str | None) -> tuple[Path, str]:
        """(the run directory, its platform); 404 unless it exists with a summary."""
        e = self.entry(name)
        if not RUN_ID.fullmatch(run_id):
            raise HTTPException(404, "no such run")
        if platform is not None and platform not in ALL:
            raise HTTPException(404, "no such run")
        base = self.root / e["dir"]
        found = [(base / p / run_id, p) for p in ([platform] if platform else ALL)
                 if (base / p / run_id / "summary.json").is_file()]
        if not found:
            raise HTTPException(404, "no such run")
        if len(found) > 1:
            raise HTTPException(409, "several platforms have this run id: add ?platform=")
        d, p = found[0]
        if self.root not in d.resolve().parents:  # a link out of the results tree
            raise HTTPException(404, "no such run")
        return d, p

    # --- figures ---------------------------------------------------------------------------
    def figure(self, name: str, run_id: str, fig: int, platform: str | None) -> Path:
        e = self.entry(name)
        d, plat = self.run_dir(name, run_id, platform)
        if not e["figures"]:
            raise HTTPException(404, f"no figure for {name}: its card shows the run's numbers")
        if not 0 <= fig < len(e["figures"]):
            raise HTTPException(404, "no such figure")
        run = next((r for r in common.load_runs(e["dir"], plat, root=self.root, include_quick=True,
                                                include_errors=True) if r["run_id"] == run_id), None)
        if run is None:
            raise HTTPException(404, "no such run")
        if common.run_status(run) == "error":
            raise HTTPException(404, f"run failed, nothing to draw: {run.get('error') or 'status error'}")
        mtime = (d / "summary.json").stat().st_mtime_ns
        out = self.cache / e["dir"] / plat / f"{run_id}.{fig}.{mtime}.png"
        if out.is_file():
            return out
        mod, fn = e["figures"][fig][1].split(":")
        with self._render:
            if out.is_file():
                return out
            try:
                f = getattr(importlib.import_module(mod), fn)([run])
            except Exception as ex:  # noqa: BLE001 - the run lacks what the chart needs
                raise HTTPException(422, f"figure not drawn: {type(ex).__name__}: "
                                         f"{' '.join(str(ex).split())[:200]}") from None
            out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, tmp = tempfile.mkstemp(dir=out.parent, suffix=".png.tmp")
            try:
                with os.fdopen(fd, "wb") as fh:
                    f.savefig(fh, format="png", dpi=110, facecolor="white")
                os.replace(tmp, out)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        return out

    # --- raw data --------------------------------------------------------------------------
    def raw(self, name: str, run_id: str, platform: str | None):
        d, plat = self.run_dir(name, run_id, platform)
        arc = f"{self.entry(name)['dir']}-{plat}-{run_id}"
        files, total = [], 0
        for p in sorted(d.rglob("*")):
            if _linked(d, p) or not (p.is_file() or p.is_dir()):
                continue
            if p.is_file():
                total += p.stat().st_size
            files.append(p)
        if total > MAX_RAW:
            raise HTTPException(413, f"run directory is {total >> 20} MiB; fetch it from the VM")
        tmp = tempfile.TemporaryFile()
        with tarfile.open(fileobj=tmp, mode="w:gz") as t:
            t.add(d, arcname=arc, recursive=False)
            for p in files:
                t.add(p, arcname=f"{arc}/{p.relative_to(d).as_posix()}", recursive=False)
        tmp.seek(0)

        def chunks():
            while True:
                b = tmp.read(65536)
                if not b:
                    return
                yield b
        return StreamingResponse(chunks(), media_type="application/gzip",
                                 headers={"content-disposition": f'attachment; filename="{arc}.tar.gz"'},
                                 background=BackgroundTask(tmp.close))


def router(lab, runner: jobs.Runner, lab_lock: Lock, fault_lock: Lock, flows_lock: Lock,
           results_root: str, cache_dir: str, repo_root: str) -> APIRouter:
    r = APIRouter(prefix="/api/exp", dependencies=[Depends(current_user)])
    ex = Experiments(results_root, cache_dir, repo_root)
    bucket = Bucket(*RATE)
    raw_bucket, raw_slots, raw_all = Bucket(*RAW_RATE), Slots(1), Slots(RAW_TOTAL)
    current: dict = {}  # the running experiment: {"job", "name", "platform", "quick"}

    @r.get("")
    def catalog():
        job = current.get("job")
        if job and (runner.get(job) or {}).get("state") != "running":
            current.clear()
        return {"experiments": [{"name": n, "title": e["title"], "paper": e["paper"],
                                 "platforms": list(e["platforms"]), "about": e["about"],
                                 "figures": [f[0] for f in e["figures"]]}
                                for n, e in CATALOG.items() if n in REGISTRY],
                "running": dict(current) or None}

    @r.get("/{name}/runs")
    def runs(name: str):
        return ex.runs(name)

    @r.get("/{name}/runs/{run_id}/figure.png")
    def figure(name: str, run_id: str, fig: int = 0, platform: str | None = None):
        return FileResponse(ex.figure(name, run_id, fig, platform), media_type="image/png")

    @r.get("/{name}/runs/{run_id}/raw.tar.gz")
    def raw(name: str, run_id: str, platform: str | None = None, user: str = Depends(current_user)):
        # packing gzips up to MAX_RAW into a temp file: one at a time per user, RAW_TOTAL in
        # all, RAW_RATE per user (refused requests do not count)
        if not raw_slots.acquire(user):
            raise HTTPException(429, "one raw download at a time; wait for the one running")
        try:
            if not raw_all.acquire("*"):
                raise HTTPException(429, "the server is packing other downloads; try again shortly")
            try:
                if not raw_bucket.take(user):
                    raise HTTPException(429, f"at most {RAW_RATE[0]} raw downloads per minute")
                return ex.raw(name, run_id, platform)
            finally:
                raw_all.release("*")
        finally:
            raw_slots.release(user)

    @r.post("/{name}", status_code=202)
    def start(name: str, body: ExpBody, user: str = Depends(current_user)):
        e = ex.entry(name)
        if body.platform not in e["platforms"]:
            raise HTTPException(400, f"{name} runs on {', '.join(e['platforms'])}, not {body.platform!r}")
        if not bucket.peek(user):
            raise HTTPException(429, f"at most {RATE[0]} experiment runs per hour per user")
        argv = [sys.executable, "-m", "mlab.exp", name, "--platform", body.platform]
        if body.quick:
            argv.append("--quick")
        shown = " ".join(["python", *argv[1:]])

        def fn(log):
            log(f"{shown}  (results under docs/results/{e['dir']}/{body.platform}/)")
            try:
                rc = _run_process(argv, repo_root, log, TIMEOUT_S)
            finally:
                for stem in lab.topos:
                    lab.forget(stem)
            if rc != 0:
                raise RuntimeError(f"experiment process ended with exit code {rc}")
            return {"rc": rc}
        # lab lock first (deploy/reset/clear, cuts and volleys check it), then the others
        try:
            job = runner.submit(f"exp {name}", fn, lab_lock, also_free=(fault_lock, flows_lock),
                                before_start=_clean_lab)
        except jobs.Busy as b:
            return JSONResponse({"busy": b.job_id, **({"kind": b.kind} if b.kind else {})},
                                status_code=409)
        except LabNotClean as nc:
            raise HTTPException(409, str(nc)) from None
        bucket.take(user)
        current.clear()
        current.update(job=job, name=name, platform=body.platform, quick=body.quick)
        return JSONResponse({"job": job}, status_code=202)

    return r


class LabNotClean(RuntimeError):
    pass


def _clean_lab() -> None:
    """Checked with the lab lock held: an experiment deploys its own fabric and refuses to
    start next to anything else (common.require_clean_lab), so say so before it starts."""
    try:
        found = cli.labelled_containers()
    except Exception as e:  # noqa: BLE001 - docker unreadable: the experiment could not run either
        raise LabNotClean(f"lab state unreadable: {' '.join(str(e).split())[:200]}") from None
    if found:
        topos = sorted({f"{c.get('topo')} on {c.get('platform')}" for c in found})
        raise LabNotClean(f"lab not clean: {len(found)} mlab container(s) ({', '.join(topos)}); "
                          "an experiment deploys its own fabric: Clear the lab first")
