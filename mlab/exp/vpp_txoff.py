"""vpp_txoff: single-flow TCP throughput h1 -> h2 with host veth TX offload on or off.

Measures vpp TCP throughput. Topology is E2a's (fabric.yml). Receiver numbers
come from iperf3's `end.sum_received`. A TCP run that errors or moves no bytes is recorded as
result "tcp_not_carried" (status "ok": that is the measurement) with the error text (expected on
vs with the offload left on: SONiC-VS never completes offloaded checksums), never as a zero
throughput. A crashed trial or a failed deploy is status "error", not "tcp_not_carried".
"""
from __future__ import annotations

import statistics
import time
from pathlib import Path

from mlab import cli
from mlab.exp import common
from mlab.exp.e2_pps import QUICK_SETTLE_S, SETTLE_S
from mlab.runtime.base import docker
from mlab.topo import load_topology

SECONDS = 30
VPP_TRIALS = 3
VS_TRIALS = 1


def parse_tcp(res: dict) -> dict:
    """{"rx_mbps"} from an iperf3 TCP client result, else {"error", "stderr"?}."""
    if "error" in res:
        return {k: res[k] for k in ("error", "stderr") if k in res}
    end = res.get("end")
    s = end.get("sum_received") if isinstance(end, dict) else None
    try:
        bps = float(s["bits_per_second"])
        nbytes = s["bytes"]
    except (TypeError, KeyError, ValueError):
        return {"error": "malformed iperf3 result"}
    if nbytes <= 0 or bps <= 0:
        return {"error": "receiver got 0 bytes", "stderr": ""}
    return {"rx_mbps": bps / 1e6}


def summarize(trials: list[dict]) -> dict:
    """{"status", "result", "median_rx_mbps"}. status is the run-outcome contract (mlab.exp),
    result the measured outcome:
    - every trial has a rate: ok, "carried", median over them;
    - a trial crashed (infrastructure, not a TCP outcome): error, result None;
    - no trial has a rate: ok, "tcp_not_carried" (the measurement: TCP does not get through);
    - some do, some don't: partial, "mixed"."""
    good = [t["rx_mbps"] for t in trials if "rx_mbps" in t]
    if not trials or any(str(t.get("error", "")).startswith("trial crashed") for t in trials):
        return {"status": "error", "result": None, "median_rx_mbps": None}
    if len(good) == len(trials):
        return {"status": "ok", "result": "carried", "median_rx_mbps": round(statistics.median(good), 1)}
    if not good:
        return {"status": "ok", "result": "tcp_not_carried", "median_rx_mbps": None}
    return {"status": "partial", "result": "mixed", "median_rx_mbps": None}


def run(platform: str, topo_path: str | None, quick: bool,
        poll_sleep_usec=common.DEFAULT_POLL,
        host_tx_offload: bool = False, results_root: Path | None = None) -> Path:
    """Deploy, run TCP trials, tear down in `finally`; summary.json is written last. A failure
    outside a trial (deploy, RAM refusal) is recorded as status "error"."""
    common.require_clean_lab()
    poll = common.poll_sleep_for(platform, poll_sleep_usec)
    secs = 5 if quick else SECONDS
    n = 1 if quick else (VPP_TRIALS if common.is_vpp_based(platform) else VS_TRIALS)
    out = common.new_run_dir("vpp-txoff", platform, root=results_root)
    topo = load_topology(topo_path or common.fabric_topo(platform))
    trials: list[dict] = []
    ping_error = error = timings = None
    try:
        try:
            timings = common.deploy(topo, platform, poll, host_tx_offload=host_tx_offload)
            h1, h2 = (cli.cname(topo, platform, h) for h in ("h1", "h2"))
            ip = common.host_ip(topo, "h2")
            try:
                common.wait_ping(h1, ip, timeout=120)
            except TimeoutError as e:
                ping_error = str(e)
            time.sleep(QUICK_SETTLE_S if quick else SETTLE_S)
            for t in range(1, n + 1):
                try:
                    common.start_server(h2)
                    res = common.iperf3(h1, ip, udp=False, length=None, seconds=secs, bitrate="0")
                except Exception as e:  # noqa: BLE001 - a crashed trial is an error entry
                    res = {"error": f"trial crashed: {type(e).__name__}: {e}", "stderr": ""}
                common.save_iperf3(out, f"tcp-{t}", res)
                p = parse_tcp(res)
                trials.append({"trial": t, **({"rx_mbps": round(p["rx_mbps"], 1)} if "rx_mbps" in p else p)})
                if "rx_mbps" not in p:  # stale one-shot server must not leak into the next trial
                    docker("exec", h2, "pkill", "iperf3", check=False)
        finally:
            cli.destroy(topo, platform)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - recorded (incl. a RAM refusal); Ctrl-C aborts
        error = str(e) if isinstance(e, SystemExit) else f"{type(e).__name__}: {e}"
    outcome = summarize(trials)
    if error:
        outcome.update(status="error", result=None, error=error)
    summary = {"seconds": secs, "host_tx_offload": host_tx_offload,
               "deploy": timings, "trials": trials, "ping_error": ping_error,
               **outcome, **common.platform_fields(platform, poll)}
    status = summary.pop("status")
    common.write_summary(out, summary, status=status, quick=quick)
    return out
