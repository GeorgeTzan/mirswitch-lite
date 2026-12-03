"""Bench: idle CPU and throughput of one VPP fabric at one poll-sleep value.

    python -m mlab.exp.vpp_idle <unset|N> [--out DIR] [--topo FILE]

Deploys fabric.yml on vpp with VPP unix { poll-sleep-usec N } (none for "unset"),
waits until h1 can ping h2 and then 60 s, takes 3 `docker stats` samples of the four
switches, then runs a 30 s TCP and a 30 s UDP 128 B iperf3 h1 -> h2. Raw data goes to
docs/results/vpp-idle/<value>/ (see lab/bench/vpp-idle.sh). Not an `mlab exp`
experiment: it deploys with an explicit VppRuntime(poll_sleep_usec=N).
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

from mlab import cli
from mlab.exp import common
from mlab.runtime import vpp
from mlab.runtime.base import docker
from mlab.topo import load_topology

TOPO = str(common.REPO_ROOT / "lab" / "topo" / "fabric.yml")
SETTLE_S = 60
SAMPLES = 3
SAMPLE_GAP_S = 5
H2_IP = "192.168.12.10"
IPERF_S = 30
TRIALS = 3
BATCH = "trials3"


def parse_value(text: str) -> int | None:
    return None if text == "unset" else int(text)


def udp_pps(res: dict) -> float:
    """Receiver-side packets (sent minus lost) per second."""
    s = res["end"]["sum"]
    return (s["packets"] - s["lost_packets"]) / s["seconds"]


def udp_loss_pct(res: dict) -> float:
    s = res["end"]["sum"]
    return 100 * s["lost_packets"] / s["packets"]


def tcp_mbps(res: dict) -> float:
    r = res["end"]["sum_received"]
    return r["bytes"] * 8 / r["seconds"] / 1e6


def _wait_ping(h1: str, timeout: float = 300) -> float:
    t0 = time.monotonic()
    while True:
        out = docker("exec", h1, "ping", "-c", "1", "-W", "2", H2_IP, check=False)
        if " 0% packet loss" in out:
            return time.monotonic() - t0
        if time.monotonic() - t0 > timeout:
            raise TimeoutError(f"{h1} cannot ping {H2_IP} after {timeout:.0f} s")
        time.sleep(3)


def _iperf(h1: str, h2: str, **kw) -> dict:
    """iperf3 with a fresh one-shot server each try; a result with "error" is retried."""
    res: dict = {}
    for _ in range(3):
        docker("exec", h2, "iperf3", "-s", "-D", "-1", check=False)
        time.sleep(1)
        res = common.iperf3(h1, H2_IP, seconds=IPERF_S, **kw)
        if "error" not in res:
            return res
        time.sleep(3)
    return res


def run(value: str, final: Path, topo_path: str) -> dict:
    """Measure into <final>.partial and rename it to <final> only when complete, so a
    failed run leaves nothing that blocks a rerun (FileExistsError only for a finished one)."""
    if final.exists():
        raise FileExistsError(f"{final} already exists (a run is never overwritten)")
    out = final.with_name(final.name + ".partial")
    shutil.rmtree(out, ignore_errors=True)
    poll = parse_value(value)
    out.mkdir(parents=True)
    topo = load_topology(topo_path)
    cli.deploy(topo, "vpp", runtime=vpp.VppRuntime(topo.name, poll))
    sws = [cli.cname(topo, "vpp", s.name) for s in topo.switches]
    h1, h2 = cli.cname(topo, "vpp", "h1"), cli.cname(topo, "vpp", "h2")
    ping_s = _wait_ping(h1)
    time.sleep(SETTLE_S)
    # proof of what VPP actually runs with
    (out / "vpp-cmdline.txt").write_text(
        "".join(f"== {n}\n" + docker("exec", n, "sh", "-c",
                "f=$(xargs -0 -n1 echo < /proc/$(pidof vpp)/cmdline | tail -1); "
                "echo \"vpp -c $f\"; grep -n poll-sleep $f || echo 'no poll-sleep-usec line'",
                check=False)
                for n in sws), encoding="utf-8")
    samples = []
    for i in range(SAMPLES):
        if i:
            time.sleep(SAMPLE_GAP_S)
        samples.append({"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "stats": common.docker_stats(sws)})
    (out / "docker-stats.json").write_text(json.dumps(samples, indent=2) + "\n", encoding="utf-8")
    tcps, udps = [], []
    for i in range(1, TRIALS + 1):
        tcp = _iperf(h1, h2, udp=False, length=None)
        (out / f"iperf3-tcp-{i}.json").write_text(json.dumps(tcp, indent=2) + "\n", encoding="utf-8")
        tcps.append(tcp)
    for i in range(1, TRIALS + 1):
        udp = _iperf(h1, h2, udp=True, length=128, bitrate="0")
        (out / f"iperf3-udp128-{i}.json").write_text(json.dumps(udp, indent=2) + "\n", encoding="utf-8")
        udps.append(udp)
    per_sw = {n: [s["stats"][n]["cpu_pct"] for s in samples] for n in sws}
    # one idle figure per sample: mean over the four switches
    idle = [round(sum(v[i] for v in per_sw.values()) / len(per_sw), 2) for i in range(SAMPLES)]
    summary = {
        "value": value, "poll_sleep_usec": poll, "git_rev": common.git_rev(),
        "ping_ready_s": round(ping_s, 1), "settle_s": SETTLE_S,
        "cpu_pct_samples": per_sw,
        "idle_cpu_pct_per_sample": idle,
        "mem_free_mib": common.free_mib(),
        "tcp_mbps": [None if "error" in t else round(tcp_mbps(t), 1) for t in tcps],
        "udp128_pps": [None if "error" in u else round(udp_pps(u)) for u in udps],
        "udp128_loss_pct": [None if "error" in u else round(udp_loss_pct(u), 1) for u in udps],
        "errors": [r["error"] for r in (*tcps, *udps) if "error" in r],
        "complete": True,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n",
                                      encoding="utf-8")
    out.rename(final)
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mlab.exp.vpp_idle")
    ap.add_argument("value", help="unset or poll-sleep-usec")
    ap.add_argument("--topo", default=TOPO)
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    out = Path(a.out) if a.out else common.RESULTS / "vpp-idle" / BATCH / a.value
    print(json.dumps(run(a.value, out, a.topo), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
