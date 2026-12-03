"""E2: packet-forwarding rate (paper Fig. 8a/8b).

E2a: fabric.yml (fabric-mir.yml on mir), h1 -> h2 UDP, unlimited sender rate,
packet sizes 64..1400 B, 3 trials x 20 s.
E2b: star(n) for n in 1,2,4,8, all s_k -> r_k at once, 128 B UDP, 20 s (ports = 2n).

rx_pps is receiver-side: (packets - lost_packets) / seconds from iperf3's JSON. Sending is
unlimited (-b 0), so this is the sender-limited maximum; whole-VM CPU busy % (from /proc/stat
deltas) is recorded next to every trial so the write-up can say when the load generator,
not the switch, was the bottleneck.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from mlab import cli, topogen
from mlab.exp import common
from mlab.exp.common import parse_udp  # noqa: F401 - E2's parser, re-exported
from mlab.runtime import uses_hardware
from mlab.runtime.base import docker
from mlab.topo import load_topology

TOPO = str(common.REPO_ROOT / "lab" / "topo" / "fabric.yml")
LENGTHS = (64, 128, 256, 512, 1024, 1400)
TRIALS = 3
SECONDS = 20
PORT_PAIRS = (1, 2, 4, 8)
E2B_LENGTH = 128
SETTLE_S = 30
QUICK_SETTLE_S = 5


def parse_proc_stat(text: str) -> list[int]:
    """Aggregate "cpu" jiffies line of /proc/stat."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            return [int(x) for x in line.split()[1:]]
    raise ValueError("no aggregate cpu line in /proc/stat")


def cpu_busy_pct(a: list[int], b: list[int]) -> float | None:
    """Whole-VM busy % between two /proc/stat samples (user..steal; idle = idle+iowait)."""
    da = [y - x for x, y in zip(a[:8], b[:8])]
    total = sum(da)
    if total <= 0:
        return None
    return 100 * (total - da[3] - da[4]) / total


def _cpu() -> list[int]:
    with open("/proc/stat", encoding="ascii") as f:
        return parse_proc_stat(f.read())


def _trial(pairs: list[tuple[str, str, str]], length: int, seconds: int, out: Path, tag: str):
    """Run one UDP trial for every (client, server, server_ip) at once. Returns
    (entries, cpu_busy_pct). A one-shot server per pair is up before any client starts."""
    for _, server, _ in pairs:
        common.start_server(server)
    results: list[dict] = [{"error": "trial did not run"} for _ in pairs]

    def one(i: int) -> None:
        c, _, ip = pairs[i]
        try:
            results[i] = common.iperf3(c, ip, udp=True, length=length, seconds=seconds,
                                       bitrate="0")
        except Exception as e:  # noqa: BLE001 - a crashed trial is an error entry, not an abort
            results[i] = {"error": f"iperf3 trial crashed: {type(e).__name__}: {e}"}

    c0 = _cpu()
    threads = [threading.Thread(target=one, args=(i,), daemon=True) for i in range(len(pairs))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    busy = cpu_busy_pct(c0, _cpu())
    entries = []
    for i, res in enumerate(results):
        common.save_iperf3(out, f"{tag}-pair{i + 1}" if len(pairs) > 1 else tag, res)
        p = parse_udp(res)
        entries.append({"error": p["error"]} if "error" in p
                       else {"rx_pps": round(p["rx_pps"], 1), "lost_pct": round(p["lost_pct"], 2)})
    if any("error" in e for e in entries):  # stale one-shot servers must not leak into the next trial
        for _, server, _ in pairs:
            docker("exec", server, "pkill", "iperf3", check=False)
    return entries, (None if busy is None else round(busy, 1))


def _e2a(platform, topo_path, quick, poll, out: Path) -> dict:
    topo = load_topology(topo_path)
    lengths, trials, secs = ((128,), 1, 5) if quick else (LENGTHS, TRIALS, SECONDS)
    try:
        timings = common.deploy(topo, platform, poll)
        h1, h2 = (cli.cname(topo, platform, h) for h in ("h1", "h2"))
        ip = common.host_ip(topo, "h2")
        common.wait_ping(h1, ip)
        time.sleep(QUICK_SETTLE_S if quick else SETTLE_S)
        rows = []
        for length in lengths:
            tr = []
            for t in range(1, trials + 1):
                (res,), busy = _trial([(h1, h2, ip)], length, secs, out, f"e2a-{length}-{t}")
                tr.append({**res, "cpu_busy_pct": busy})
            rows.append({"length": length, "trials": tr})
        return {"deploy": timings, "rows": rows}
    finally:
        cli.destroy(topo, platform)


def _e2b_one(platform, n, quick, poll, out: Path) -> dict:
    d = topogen.star(n, hardware=uses_hardware(platform))
    topo = load_topology(str(topogen.write(d, out / f"star{n}.yml")))
    secs = 5 if quick else SECONDS
    try:
        timings = common.deploy(topo, platform, poll)
        c = lambda h: cli.cname(topo, platform, h)  # noqa: E731
        pairs = [(c(f"s{k}"), c(f"r{k}"), common.host_ip(topo, f"r{k}")) for k in range(1, n + 1)]
        for s, _, ip in pairs:  # every flow path must work before the load starts
            common.wait_ping(s, ip)
        time.sleep(QUICK_SETTLE_S if quick else SETTLE_S)
        entries, busy = _trial(pairs, E2B_LENGTH, secs, out, f"e2b-{n}")
        good = [e["rx_pps"] for e in entries if "error" not in e]
        n_ok = len(good)
        # a total over fewer pairs than were run would understate it: None unless all succeeded
        return {"ports": 2 * n, "pairs": n, "n_ok": n_ok, "length": E2B_LENGTH, "seconds": secs,
                "rx_pps_total": round(sum(good), 1) if n_ok == n else None,
                "per_pair": entries, "cpu_busy_pct": busy, "deploy": timings}
    finally:
        cli.destroy(topo, platform)


def _failed(e: BaseException) -> str:
    return str(e) if isinstance(e, SystemExit) else f"{type(e).__name__}: {e}"


def summary_status(e2a_rows: list[dict], e2b: list[dict]) -> str:
    """"partial" when any E2a trial, E2b pair or E2b size failed, else "ok"."""
    bad = (any("error" in t for r in e2a_rows for t in r["trials"])
           or any("error" in b or b.get("rx_pps_total") is None for b in e2b))
    return "partial" if bad else "ok"


def run(platform: str, topo_path: str | None, quick: bool,
        poll_sleep_usec=common.DEFAULT_POLL, results_root: Path | None = None) -> Path:
    """Run E2a + E2b into docs/results/e2_pps/<platform>/<stamp>/. summary.json is written
    last (every deploy is torn down in `finally`, so an interrupted run has none). A failed
    E2a ends the run with status "error"; a failed E2b size is recorded as {"error"} for that
    size and the run goes on ("partial", like any failed trial or pair)."""
    common.require_clean_lab()
    poll = common.poll_sleep_for(platform, poll_sleep_usec)
    out = common.new_run_dir("e2_pps", platform, root=results_root)
    summary: dict = {"seconds": 5 if quick else SECONDS, **common.platform_fields(platform, poll)}
    try:
        e2a = _e2a(platform, topo_path or common.fabric_topo(platform), quick, poll, out)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - recorded (incl. a RAM refusal); Ctrl-C aborts
        summary.update(e2a=[], e2b=[], error=f"e2a: {_failed(e)}")
        common.write_summary(out, summary, status="error", quick=quick)
        return out
    e2b = []
    for n in (PORT_PAIRS[:1] if quick else PORT_PAIRS):
        try:
            e2b.append(_e2b_one(platform, n, quick, poll, out))
        except (Exception, SystemExit) as e:  # noqa: BLE001 - the finished E2a rows are kept
            e2b.append({"ports": 2 * n, "pairs": n, "n_ok": 0, "rx_pps_total": None,
                        "error": _failed(e)})
    summary.update(e2a_deploy=e2a["deploy"], e2a=e2a["rows"], e2b=e2b)
    common.write_summary(out, summary, status=summary_status(e2a["rows"], e2b), quick=quick)
    return out
