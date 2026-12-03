"""E3 + E8: per-switch CPU / RAM / packet loss and construction time as the fabric grows
(paper Fig. 9a/9b/9c and Fig. 10).

For each (spines, leaves) size: deploy (E8 timings), wait for every BGP session, idle, sample
docker stats 3x, run one fixed UDP flow (first leaf's host -> last leaf's host, 128 B,
20 Mbit/s, 30 s) with a stats sample mid-load, destroy. E8's construction time is
links_s + nodes_s (= total_s); ready_s is cumulative from t0 and must never be added to nodes_s.

docker stats undercounts some platforms' host memory (vpp), so host-level memory and swap
(/proc/meminfo) are recorded next to every stats sample. The sweep stops after the first size
that mlab refuses for RAM, or whose swap use grew by more than SWAP_LIMIT_MIB over its value
before that deploy ("swap_pressure"; that size's measurements are kept). A size that fails
(status "error") records the host memory sampled up to and at the failure, and the same swap
guard stops the sweep after it ("swap_pressure": true on the error record).
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Callable

from mlab import cli, topogen
from mlab.exp import common
from mlab.runtime import uses_hardware
from mlab.exp.common import (bgp_all_up, bgp_problems, expected_neighbors,  # noqa: F401 - re-exported
                              median, parse_udp)
from mlab.runtime.base import docker
from mlab.topo import load_topology

SIZES = [(2, 2), (2, 3), (2, 4), (3, 4), (4, 4), (4, 6), (4, 8)]
BGP_TIMEOUT_S = 300
IDLE_S = 60
LOAD_S = 30
STATS_AT_S = 15
LENGTH = 128
BITRATE = "20M"
QUICK_PHASE_S = 10
SWAP_LIMIT_MIB = 512
STOP_STATUSES = ("refused_ram", "swap_pressure")


def sweep(sizes, step: Callable[[tuple], dict]) -> list[dict]:
    """Run step(size) for each size in order; stop after the first "refused_ram" or
    "swap_pressure", or an "error" whose host memory tripped the swap guard."""
    out: list[dict] = []
    for size in sizes:
        res = step(size)
        out.append(res)
        if res.get("status") in STOP_STATUSES or (res.get("status") == "error"
                                                   and res.get("swap_pressure")):
            break
    return out


def parse_meminfo(text: str) -> dict:
    """Host memory in MiB from /proc/meminfo text; host_used_mib = MemTotal - MemAvailable."""
    kb = {}
    for line in text.splitlines():
        k, _, v = line.partition(":")
        if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            kb[k] = int(v.split()[0])
    return {"mem_total_mib": kb["MemTotal"] // 1024,
            "mem_available_mib": kb["MemAvailable"] // 1024,
            "swap_used_mib": (kb["SwapTotal"] - kb["SwapFree"]) // 1024,
            "host_used_mib": (kb["MemTotal"] - kb["MemAvailable"]) // 1024}


def host_mem() -> dict:
    with open("/proc/meminfo", encoding="ascii") as f:
        return parse_meminfo(f.read())


def swap_growth_mib(swap_before: int, samples: list[dict]) -> int:
    """Largest swap use seen in `samples` minus `swap_before` (0 when nothing grew)."""
    return max([0] + [s["swap_used_mib"] - swap_before for s in samples])


def swap_pressure(swap_before: int, samples: list[dict]) -> bool:
    return swap_growth_mib(swap_before, samples) > SWAP_LIMIT_MIB


def path_stats(stats: dict, first_leaf: str, last_leaf: str, spines: list[str]) -> dict | None:
    """Mean CPU/mem over the switches on the flow's path: first leaf, one spine, last leaf.
    Which spine carried the flow is not observed, so the busiest spine by CPU is taken
    (recorded as spine_basis)."""
    sp = [s for s in spines if s in stats]
    if first_leaf not in stats or last_leaf not in stats or not sp:
        return None
    spine = max(sp, key=lambda s: stats[s]["cpu_pct"])
    path = [first_leaf, spine, last_leaf]
    return {"switches": path, "spine_basis": "busiest_spine_cpu",
            "cpu_pct": round(sum(stats[s]["cpu_pct"] for s in path) / 3, 2),
            "mem_mib": round(sum(stats[s]["mem_mib"] for s in path) / 3, 1)}


# The semantic adaptor (mir only) must not be churning while E3 samples: a refused route is
# retried by orchagent about twice a second (TableFull lines), and its logs live under /var/run,
# which counts against RAM when that is tmpfs.
SEMANTIC_DIR = "/var/run/mirswitch/semantic"
SEMANTIC_SCRIPT = (
    f"d={SEMANTIC_DIR}; [ -f $d/tables.json ] || {{ echo NOADAPTOR; exit 0; }}; "
    "echo VARRUN_FS $(stat -f -L -c %T $d); "
    "echo TABLEFULL $(cat $d/sai2vpp.jsonl.1 $d/sai2vpp.jsonl 2>/dev/null "
    "| grep -c '\"status\": *\"TableFull\"'); "
    "echo LOG_BYTES $(cat $d/sai2vpp.jsonl.1 $d/sai2vpp.jsonl 2>/dev/null | wc -c); "
    "echo MOUNT $(grep -E ' /(var/)?run ' /proc/mounts | tr '\\n' ';'); "
    "echo TABLES; cat $d/tables.json")


def parse_semantic(text: str) -> dict | None:
    """One switch's SEMANTIC_SCRIPT output -> {parked, used, capacity, tablefull_lines, log_bytes,
    var_run_fs, var_run_tmpfs, mounts}; None when the switch has no semantic adaptor."""
    if text.strip().startswith("NOADAPTOR"):
        return None
    head, _, tables = text.partition("TABLES\n")
    kv = {}
    for line in head.splitlines():
        k, _, v = line.partition(" ")
        kv[k] = v.strip()
    try:
        t = json.loads(tables)
    except ValueError:
        t = {}

    def num(v):
        return int(v) if v and v.isdigit() else None
    fs = kv.get("VARRUN_FS") or None
    return {"parked": t.get("parked"), "used": t.get("used"), "capacity": t.get("capacity"),
            "tablefull_lines": num(kv.get("TABLEFULL")), "log_bytes": num(kv.get("LOG_BYTES")),
            "var_run_fs": fs, "var_run_tmpfs": None if fs is None else fs == "tmpfs",
            "mounts": kv.get("MOUNT", "")}


def semantic_check(containers: list[str]) -> dict | None:
    """Per switch parse_semantic, plus "clean": every switch parked 0 and no TableFull line.
    None when no switch has the adaptor (stock platforms)."""
    per = {}
    for c in containers:
        try:
            r = parse_semantic(docker("exec", c, "sh", "-c", SEMANTIC_SCRIPT, check=False))
        except Exception as e:  # noqa: BLE001 - recorded, the size is still measured
            r = {"error": f"{type(e).__name__}: {e}"}
        if r is not None:
            per[c] = r
    if not per:
        return None
    clean = all(r.get("parked") == 0 and r.get("tablefull_lines") == 0 for r in per.values())
    return {"clean": clean, "switches": per}


def mean_stats(samples: list[dict]) -> dict:
    """Mean cpu_pct / mem_mib over every container in every sample."""
    rows = [v for s in samples for v in s.values()]
    if not rows:
        return {"cpu_pct": None, "mem_mib": None}
    return {"cpu_pct": round(sum(r["cpu_pct"] for r in rows) / len(rows), 2),
            "mem_mib": round(sum(r["mem_mib"] for r in rows) / len(rows), 1)}


def _size(topo_dir: Path, platform: str, size: tuple[int, int], quick: bool, poll, out: Path) -> dict:
    """One size, never raising: a deploy-time RAM refusal (SystemExit "not enough RAM") ends the
    sweep as refused_ram; any other failure is a status "error" record carrying the host memory
    seen up to the failure (error_memory), so the swap guard applies to it too."""
    mem: dict = {}
    try:
        return _measure(topo_dir, platform, size, quick, poll, out, mem)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - KeyboardInterrupt still aborts
        rec = failure_record(size, e)
        if rec["status"] == "error":
            rec.update(error_memory(mem))
        return rec


def error_memory(mem: dict) -> dict:
    """Host memory of a failed size from what _measure sampled: "before" the deploy, every
    sample taken, and "at_failure" (taken before teardown). {} if it failed before "before"."""
    before = mem.get("before")
    if before is None:
        return {}
    samples = list(mem.get("samples", [])) + ([mem["at_failure"]] if mem.get("at_failure") else [])
    return {"host_before": before, "host_at_failure": mem.get("at_failure"),
            "swap_used_mib_before": before["swap_used_mib"],
            "swap_growth_mib": swap_growth_mib(before["swap_used_mib"], samples),
            "mem_available_mib_min": min((s["mem_available_mib"] for s in samples), default=None),
            "swap_pressure": swap_pressure(before["swap_used_mib"], samples)}


def failure_record(size: tuple[int, int], e: BaseException) -> dict:
    msg = str(e) if isinstance(e, SystemExit) else f"{type(e).__name__}: {e}"
    if isinstance(e, SystemExit) and msg.startswith("not enough RAM"):
        m = re.search(r"need (\d+) MB, have (\d+) MB", msg)
        return {"size": list(size), "status": "refused_ram", "message": msg,
                "need_mb": int(m[1]) if m else None, "have_mb": int(m[2]) if m else None}
    return {"size": list(size), "status": "error", "error": msg}


def _measure(topo_dir: Path, platform: str, size: tuple[int, int], quick: bool, poll, out: Path,
             mem: dict | None = None) -> dict:
    """Measure one size. `mem` (if given) receives the host memory samples as they are taken
    ("before", "samples", and "at_failure" on an exception, sampled before the teardown)."""
    mem = {} if mem is None else mem
    spines, leaves = size
    fab = topogen.fabric(spines, leaves, hardware=uses_hardware(platform))
    topo = load_topology(str(topogen.write(fab,
                                           topo_dir / f"fab-{spines}x{leaves}.yml")))
    rt = common.runtime_for(platform, topo.name, poll)
    ok, need, have = cli.ram_check(topo, platform, rt)
    if not ok:
        return {"size": [spines, leaves], "status": "refused_ram", "need_mb": need, "have_mb": have}
    free_before = common.free_mib()
    before = mem["before"] = host_mem()
    host: dict = {}
    idle_s, load_s = (QUICK_PHASE_S, QUICK_PHASE_S) if quick else (IDLE_S, LOAD_S)
    stats_at = load_s / 2 if quick else STATS_AT_S
    res: dict = {"size": [spines, leaves], "status": "ok", "n_switches": len(topo.switches),
                 "n_hosts": len(topo.hosts), "free_mib_before": free_before,
                 "host_before": before, "ram_need_mb": need, "ram_have_mb": have}
    try:
        res["deploy"] = cli.deploy(topo, platform, runtime=rt)
        sw = [cli.cname(topo, platform, s.name) for s in topo.switches]
        host["after_deploy"] = host_mem()
        t = time.monotonic()
        up, bgp_bad = common.wait_bgp(topo, platform, BGP_TIMEOUT_S)
        host["after_bgp"] = host_mem()
        res["bgp_timeout"] = up is None
        res["bgp_up_s"] = None if up is None else round(up, 1)
        res["bgp_wait_s"] = round(time.monotonic() - t, 1)
        if up is None:
            res["bgp_unready"] = bgp_bad  # per switch: peers not Established, or the vtysh error
        first, last = topo.hosts[0], topo.hosts[-1]
        c_first, c_last = cli.cname(topo, platform, first.name), cli.cname(topo, platform, last.name)
        ip = common.host_ip(topo, last.name)
        try:  # connectivity is not part of the "BGP up" criterion; record whether it came up
            res["ping_s"] = round(common.wait_ping(c_first, ip, timeout=60), 1)
        except TimeoutError:
            res["ping_s"] = None
        time.sleep(idle_s)
        sem = semantic_check(sw)  # before sampling: no TableFull churn, parked 0 (mir only)
        if sem is not None:
            res["semantic_before_idle"] = sem
        idle, host["idle"] = [], []
        for i in range(3):
            if i:
                time.sleep(2)
            host["idle"].append(host_mem())
            idle.append(common.docker_stats(sw))
        res["idle_stats"], res["idle_mean"] = idle, mean_stats(idle)

        load: dict = {}

        def sample() -> None:
            time.sleep(stats_at)
            host["load"] = host_mem()
            try:
                load["stats"] = common.docker_stats(sw)
            except Exception as e:  # noqa: BLE001 - a lost sample must not kill the flow
                load["error"] = f"{type(e).__name__}: {e}"

        common.start_server(c_last)
        th = threading.Thread(target=sample, daemon=True)
        th.start()
        ip_res = common.iperf3(c_first, ip, udp=True, length=LENGTH, seconds=load_s, bitrate=BITRATE)
        th.join()
        sem = semantic_check(sw)
        if sem is not None:
            res["semantic_after_load"] = sem
        (out / f"iperf3-{spines}x{leaves}.json").write_text(json.dumps(ip_res, indent=2) + "\n",
                                                            encoding="utf-8")
        if "error" in ip_res:
            docker("exec", c_last, "pkill", "iperf3", check=False)
        p = parse_udp(ip_res)
        res["flow"] = {"seconds": load_s, "length": LENGTH, "bitrate": BITRATE,
                       "from": first.name, "to": last.name}
        if "error" in p:
            res["flow"]["error"] = p["error"]
        else:
            res["flow"].update(rx_pps=round(p["rx_pps"], 1), lost_pct=round(p["lost_pct"], 2))
        res["load_stats"] = load.get("stats")
        if "error" in load:
            res["load_stats_error"] = load["error"]
        res["load_mean"] = mean_stats([load["stats"]]) if "stats" in load else None
        res["stats_at_s"] = stats_at
        names = {s.name: cli.cname(topo, platform, s.name) for s in topo.switches}
        sp_c = [names[s.name] for s in topo.switches if s.role == "spine"]
        lf_c = [names[s.name] for s in topo.switches if s.role == "leaf"]
        res["load_mean_path"] = (path_stats(load["stats"], lf_c[0], lf_c[-1], sp_c)
                                 if "stats" in load else None)

        res["host"] = host
        samples = [v for k, v in host.items() if k != "idle"] + host["idle"]
        used0 = before["host_used_mib"]
        idle_used = median([h["host_used_mib"] for h in host["idle"]])
        load_used = host["load"]["host_used_mib"] if "load" in host else None
        res["host_used_mib"] = {
            "before": used0, "idle_median": idle_used, "load": load_used,
            "idle_median_delta": idle_used - used0,
            "load_delta": None if load_used is None else load_used - used0}
        res["swap_used_mib_before"] = before["swap_used_mib"]
        res["swap_growth_mib"] = swap_growth_mib(before["swap_used_mib"], samples)
        res["mem_available_mib_min"] = min(s["mem_available_mib"] for s in samples)
        if swap_pressure(before["swap_used_mib"], samples):
            res["status"] = "swap_pressure"
        return res
    except BaseException:
        mem["samples"] = [v for k, v in host.items() if k != "idle"] + host.get("idle", [])
        try:
            mem["at_failure"] = host_mem()
        except (OSError, KeyError, ValueError):
            pass
        raise
    finally:
        cli.destroy(topo, platform)


def summary_status(sizes: list[dict]) -> str:
    """"error" when no size was measured, "partial" when a size failed, else "ok" (a sweep
    that stopped at refused_ram or swap_pressure after measuring is a complete result)."""
    measured = [r for r in sizes if r.get("status") in ("ok", "swap_pressure")]
    if not measured:
        return "error"
    return "partial" if any(r.get("status") == "error" for r in sizes) else "ok"


def superseded_run(platform: str, fields: dict, root: Path | None = None) -> str | None:
    """The run a new full E3 run replaces: the newest complete, non-quick, non-error run of the
    same series (platform and poll-sleep), as "e3_scale/<platform>/<run_id>"; else None."""
    key = common.series_key({"platform": platform, **fields})
    same = [r for r in common.load_runs("e3_scale", platform, root=root)
            if common.series_key(r) == key]
    return f"e3_scale/{platform}/{same[-1]['run_id']}" if same else None


def run(platform: str, topo_path: str | None, quick: bool,
        poll_sleep_usec=common.DEFAULT_POLL, results_root: Path | None = None) -> Path:
    """Sweep into docs/results/e3_scale/<platform>/<stamp>/. Each finished size is written
    to size-<s>x<l>.json at once; summary.json (the complete marker) is written last, so an
    interrupted run has none. `topo_path` is unused: topologies are generated per size.
    A full (non-quick) run that is not an error records the run it replaces as "supersedes"
    (superseded_run); a quick run never supersedes and is never superseded."""
    common.require_clean_lab()
    poll = common.poll_sleep_for(platform, poll_sleep_usec)
    fields = common.platform_fields(platform, poll)
    prev = None if quick else superseded_run(platform, fields, results_root)
    out = common.new_run_dir("e3_scale", platform, root=results_root)
    sizes = SIZES[:1] if quick else SIZES

    def step(size: tuple[int, int]) -> dict:
        r = _size(out, platform, size, quick, poll, out)
        (out / f"size-{size[0]}x{size[1]}.json").write_text(json.dumps(r, indent=2) + "\n",
                                                            encoding="utf-8")
        return r

    results = sweep(sizes, step)
    status = summary_status(results)
    summary = {"sizes": results, **fields,
               "refused_at": next((r["size"] for r in results if r.get("status") == "refused_ram"), None),
               "swap_pressure_at": next((r["size"] for r in results
                                         if r.get("status") == "swap_pressure"), None)}
    if prev and status != "error":
        summary["supersedes"] = prev
    common.write_summary(out, summary, status=status, quick=quick)
    return out
