"""E5: ECMP path consistency (paper §4.2.2, Fig. 13).

Does the emulated leaf put a flow on the spine the hardware it stands for would pick?

Setup: the 2x2 fabric (fabric.yml; fabric-mir.yml on platforms whose switches have
`hardware` blocks). N = 200 UDP flows h1 -> h2 (quick: the first 10), source and destination
ports from random.Random(2026), the same flows on every platform (flows()).

Per flow:
1. read leaf1's TX_OK on its two uplinks with `portstat -j` (SONiC's `show interfaces
   counters`), the same command on every platform. Port flex counters are off in the lab's
   configs, so the run turns them on first (`counterpoll port enable`, 1 s poll) and waits
   SETTLE_S after each burst for the poll to catch up;
2. send PKTS packets of the flow from h1 (`flowgen` in mlab-host, fixed sport/dport);
3. read the counters again. The uplink whose TX delta is >= THRESHOLD is the flow's path
   (attribute()); if none (or both) reach it the flow is "unattributed". Uplink TX, not RX:
   an uplink's RX is the return direction.

Prediction: ecmp.select(hash platform, flow, members), members = leaf1's next hops for h2's
subnet from `show ip route 192.168.12.0/24 json`. The hash platform is leaf1's own
(`hardware.platform`) on a platform with hardware; on vs/vpp, which have none, it is the
platform the production leaf would have: leaf1's in lab/topo/production-ref.yml (Alpha32),
since the emulated leaf stands for that hardware.

Before the flows, idle_delta_max = the largest uplink TX delta over an IDLE_S idle window
(background: BGP keepalives, ARP), to show the threshold is far above the noise.

Summary: n, consistent (k), rate = k / attributed, unattributed (u), idle_delta_max, plus
per-spine counts. flows.json has every flow's raw counters. On a platform with hardware the
run also checks leaf1's syslog for SAI-VPP's `mirsw-hash: platform <p>` line; without it the
switch did not load its hash set and the run is status "error" (never fail silently).
"""
from __future__ import annotations

import ipaddress
import json
import random
import time
from pathlib import Path

from mirswitch.hwmodel import ecmp
from mlab import cli
from mlab.exp import common
from mlab.runtime import uses_hardware
from mlab.runtime.base import docker
from mlab.topo import load_topology

EXP = "e5_paths"
N = 200
QUICK_N = 10
SEED = 2026
PKTS = 200
THRESHOLD = 150
IDLE_S = 2.0
SETTLE_S = 2.5  # > 2 port counter polls (1 s) after the burst
LEAF = "leaf1"
PROD_REF = common.REPO_ROOT / "lab" / "topo" / "production-ref.yml"
ROUTE_TIMEOUT_S = 240
COUNTER_TIMEOUT_S = 60


def flows(n: int, src_ip: str, dst_ip: str, seed: int = SEED) -> list[ecmp.Flow]:
    """The first n of E5's UDP flows (ports from random.Random(seed), E5 uses SEED);
    deterministic. The web app's Oracle draws its flows here with the user's seed."""
    rnd = random.Random(seed)
    out = []
    for _ in range(n):
        sport = rnd.randint(20000, 60999)
        dport = rnd.randint(1024, 65535)
        out.append(ecmp.Flow(src_ip, dst_ip, 17, sport, dport))
    return out


def attribute(before: dict, after: dict, threshold: int) -> str | None:
    """The one key whose counter rose by >= threshold; None if no key or more than one did."""
    rose = [k for k in before if k in after and after[k] - before[k] >= threshold]
    return rose[0] if len(rose) == 1 else None


def _num(v) -> int | None:
    if isinstance(v, int):
        return v
    try:
        return int(str(v).replace(",", ""))
    except ValueError:
        return None  # "N/A": counters not polled yet


def parse_portstat(text: str, ifaces: list[str]) -> dict[str, int | None]:
    """{iface: TX_OK} from `portstat -j` (numbers may carry thousands commas)."""
    data = json.loads(text)
    return {i: _num(data.get(i, {}).get("TX_OK")) for i in ifaces}


def route_members(route_json: dict, prefix: str) -> dict[str, str]:
    """{next-hop IP: interface} of the selected route for prefix (active FIB next hops)."""
    for r in route_json.get(prefix, []):
        if r.get("selected"):
            return {nh["ip"]: nh["interfaceName"] for nh in r.get("nexthops", [])
                    if nh.get("active") and nh.get("fib") and "ip" in nh}
    return {}


def hash_platform(topo, platform: str, leaf: str = LEAF) -> tuple[str, str]:
    """(hash-set platform, where it came from) for `leaf`'s prediction (E5: leaf1)."""
    sw = next(s for s in topo.switches if s.name == leaf)
    if uses_hardware(platform) and sw.hardware is not None:
        return sw.hardware.platform, f"{topo.name}:{leaf} hardware.platform"
    ref = load_topology(str(PROD_REF))
    prod = next(s for s in ref.switches if s.name == leaf)
    return prod.hardware.platform, f"{common.rel_path(PROD_REF)}:{leaf} hardware.platform"


def summarize(records: list[dict], idle_delta_max: int | None) -> dict:
    attributed = [r for r in records if r["actual"] != "unattributed"]
    k = sum(1 for r in attributed if r["consistent"])
    return {"n": len(records), "consistent": k,
            "rate": round(k / len(attributed), 4) if attributed else None,
            "unattributed": len(records) - len(attributed),
            "idle_delta_max": idle_delta_max}


def _counters(leaf: str, ifaces: list[str]) -> dict[str, int | None]:
    return parse_portstat(docker("exec", leaf, "portstat", "-j"), ifaces)


def _wait_counters(leaf: str, ifaces: list[str]) -> dict[str, int]:
    t0 = time.monotonic()
    while True:
        c = _counters(leaf, ifaces)
        if all(v is not None for v in c.values()):
            return c  # type: ignore[return-value]
        if time.monotonic() - t0 > COUNTER_TIMEOUT_S:
            raise TimeoutError(f"{leaf}: port counters still N/A after {COUNTER_TIMEOUT_S} s: {c}")
        time.sleep(1)


def _idle(leaf: str, ifaces: list[str]) -> dict[str, int]:
    """Uplink TX deltas over an IDLE_S window with no flow sent."""
    a = _wait_counters(leaf, ifaces)
    time.sleep(IDLE_S)
    b = _wait_counters(leaf, ifaces)
    return {i: b[i] - a[i] for i in ifaces}


def unattributed_reason(delta: dict, threshold: int) -> str:
    """Why attribute() gave None: no uplink, or more than one, reached the threshold."""
    n = sum(1 for v in delta.values() if v >= threshold)
    return "none_reached_threshold" if n == 0 else "several_reached_threshold"


# Commands whose output shows how leaf1's forwarding plane hashes (raw, into
# hash-evidence.txt). Kernel lines matter where the kernel forwards (vs); the vppctl lines
# where VPP does (vpp, mir). Each is run on every platform; a failing one is recorded as such.
_EVIDENCE = (
    "sysctl net.ipv4.fib_multipath_hash_policy net.ipv4.fib_multipath_hash_fields",
    "ip route show {prefix}",
    "vppctl show ip fib {prefix}",
    "vppctl show ip fib table 0 summary",
    "vppctl show mirsw flow-hash",
)


def hash_evidence(leaf: str, fl: list, prefix: str) -> str:
    """Raw text: the _EVIDENCE commands, then the kernel's `ip route get` for each flow
    in fl (the kernel's own choice; the data plane on vs)."""
    parts = []
    cmds = [c.format(prefix=prefix) for c in _EVIDENCE]
    cmds += [f"ip route get {f.dst_ip} from {f.src_ip} iif {{iif}} ipproto udp "
             f"sport {f.src_port} dport {f.dst_port}" for f in fl]
    iif = docker("exec", leaf, "sh", "-c",
                 f"ip -o route get {fl[0].src_ip} | sed -n 's/.* dev \\([^ ]*\\).*/\\1/p'",
                 check=False).strip() if fl else ""
    for c in cmds:
        c = c.replace("{iif}", iif or "lo")
        outp = docker("exec", leaf, "sh", "-c", f"{c} 2>&1; echo rc=$?", check=False)
        parts.append(f"$ {c}\n{outp.rstrip()}\n")
    return "\n".join(parts)


def hash_log(container: str, hp: str) -> tuple[bool, list[str]]:
    """(did the switch log SAI-VPP's `mirsw-hash: platform <hp>` line, its last 3
    mirsw-hash lines) from the container's syslog."""
    log = docker("exec", container, "sh", "-c",
                 "grep -a -F 'mirsw-hash:' /var/log/syslog || true", check=False)
    lines = [ln for ln in log.splitlines() if ln.strip()]
    return any(f"mirsw-hash: platform {hp} " in ln for ln in lines), lines[-3:]


def wait_members(leaf: str, prefix: str) -> tuple[dict[str, str], dict]:
    t0 = time.monotonic()
    while True:
        raw = json.loads(docker("exec", leaf, "vtysh", "-c", f"show ip route {prefix} json"))
        m = route_members(raw, prefix)
        if len(m) == 2:
            return m, raw
        if time.monotonic() - t0 > ROUTE_TIMEOUT_S:
            raise TimeoutError(f"{leaf}: {prefix} has next hops {m} after {ROUTE_TIMEOUT_S} s")
        time.sleep(3)


def host_image_problem() -> str | None:
    """Why the existing mlab-host image cannot run E5 (no flowgen: built by an older version of this repo), else
    None. A missing image is fine: deploy builds it from lab/images/host."""
    if docker("image", "inspect", cli.HOST_IMAGE, check=False).strip() in ("", "[]"):
        return None
    out = docker("run", "--rm", "--network", "none", cli.HOST_IMAGE, "sh", "-c",
                 "flowgen --help >/dev/null 2>&1 && echo flowgen-ok", check=False)
    if "flowgen-ok" in out:
        return None
    return (f"{cli.HOST_IMAGE} has no working flowgen (built by an older version of this repo); rebuild it: "
            f"docker build -t {cli.HOST_IMAGE} lab/images/host")


def _measure(topo, platform: str, quick: bool, poll, out: Path, summary: dict) -> None:
    problem = host_image_problem()
    if problem:  # before the deploy: nothing to tear down
        summary.update(status="error", error=problem)
        return
    try:
        summary["deploy"] = common.deploy(topo, platform, poll)
        leaf = cli.cname(topo, platform, LEAF)
        h1 = cli.cname(topo, platform, "h1")
        src, dst = common.host_ip(topo, "h1"), common.host_ip(topo, "h2")
        bgp_s, bad = common.wait_bgp(topo, platform)
        summary["bgp_up_s"] = None if bgp_s is None else round(bgp_s, 1)
        if bgp_s is None:
            summary.update(status="error", error="BGP not up", bgp_unready=bad)
            return
        hp, hp_src = hash_platform(topo, platform)
        summary["hash_platform"], summary["hash_platform_source"] = hp, hp_src
        if uses_hardware(platform):
            ok, summary["switch_hash_log"] = hash_log(leaf, hp)
            if not ok:
                summary.update(status="error",
                               error=f"{LEAF} did not load the {hp} hash set (no mirsw-hash line)")
                return
        h2_if = next(h for h in topo.hosts if h.name == "h2").ip
        prefix = str(ipaddress.ip_interface(h2_if).network)  # 192.168.12.0/24
        members, route_raw = wait_members(leaf, prefix)
        (out / "route.json").write_text(json.dumps(route_raw, indent=1) + "\n", encoding="utf-8")
        summary["prefix"], summary["members"] = prefix, members
        ifaces = [members[nh] for nh in ecmp.sort_members(list(members))]
        docker("exec", leaf, "counterpoll", "port", "enable")
        summary["counters"] = {"command": "portstat -j", "field": "TX_OK",
                               "counterpoll": "port enable (1000 ms)", "settle_s": SETTLE_S}
        common.wait_ping(h1, dst)
        _wait_counters(leaf, ifaces)
        time.sleep(SETTLE_S)
        idle_before = _idle(leaf, ifaces)
        fl = flows(QUICK_N if quick else N, src, dst)
        ev = hash_evidence(leaf, fl[:QUICK_N], prefix)
        (out / "hash-evidence.txt").write_text(ev, encoding="utf-8")
        nh_of = {i: nh for nh, i in members.items()}
        records = []
        for idx, f in enumerate(fl):
            before = _wait_counters(leaf, ifaces)
            sent = docker("exec", h1, "flowgen", "-n", str(PKTS), "--sport", str(f.src_port),
                          "--dport", str(f.dst_port), f.dst_ip)
            time.sleep(SETTLE_S)
            after = _wait_counters(leaf, ifaces)
            up = attribute(before, after, THRESHOLD)
            want = ecmp.select(hp, f, list(members))
            actual = nh_of[up] if up else "unattributed"
            delta = {i: after[i] - before[i] for i in ifaces}
            rec = {"i": idx, "src_ip": f.src_ip, "dst_ip": f.dst_ip, "proto": f.proto,
                   "src_port": f.src_port, "dst_port": f.dst_port,
                   "before": before, "after": after, "delta": delta,
                   "sent": sent.strip(), "actual": actual, "actual_iface": up,
                   "predicted": want, "consistent": up is not None and actual == want}
            if up is None:
                rec["unattributed_reason"] = unattributed_reason(delta, THRESHOLD)
            records.append(rec)
        (out / "flows.json").write_text(json.dumps(records, indent=1) + "\n", encoding="utf-8")
        idle_after = _idle(leaf, ifaces)
        summary["idle"] = {"seconds": IDLE_S, "before_flows": idle_before,
                           "after_flows": idle_after}
        summary.update(summarize(records, max(*idle_before.values(), *idle_after.values())))
        summary["per_spine"] = {
            "actual": {nh: sum(1 for r in records if r["actual"] == nh) for nh in members},
            "predicted": {nh: sum(1 for r in records if r["predicted"] == nh) for nh in members}}
        u = summary["unattributed"]
        summary["status"] = "error" if u == len(records) else ("partial" if u else "ok")
    finally:
        cli.destroy(topo, platform)


# ---------------------------------------------------------------- Fig. 13-style chart
COLORS = {"vs": "#8a8a8a", "vpp": "#257de0", "mir": "#f47230"}  # grey, blue, orange
PLATFORM_ORDER = ("vs", "vpp", "mir")


def split_note(run: dict) -> str:
    """The measured per-spine split, e.g. "split 102/98", or "all on one spine (200/0)"."""
    act = (run.get("per_spine") or {}).get("actual") or {}
    if not act:
        return ""
    counts = [act[nh] for nh in ecmp.sort_members(list(act))]
    s = "/".join(str(c) for c in counts)
    return f"all on one spine ({s})" if sum(1 for c in counts if c) == 1 else f"split {s}"


def fig_e5(runs: list[dict]):
    """Bar per platform: consistency rate (%) against the hash platform's prediction."""
    from mlab.exp import charts  # noqa: F401 - selects the Agg backend before Figure
    from matplotlib.figure import Figure
    fig = Figure(figsize=(5.2, 3.8), layout="constrained")
    ax = fig.subplots()
    runs = sorted(runs, key=lambda r: PLATFORM_ORDER.index(r["platform"])
                  if r["platform"] in PLATFORM_ORDER else 99)
    xs = range(len(runs))
    vals = [100 * (r.get("rate") or 0) for r in runs]
    ax.bar(xs, vals, color=[COLORS.get(r["platform"], "#444444") for r in runs], width=0.6)
    for x, r, v in zip(xs, runs, vals):
        ax.annotate(f"{v:.1f}%\n{r['consistent']}/{r['n'] - r['unattributed']}\n"
                    f"{split_note(r)}", (x, v),
                    xytext=(0, 3), textcoords="offset points", ha="center", fontsize=7.5)
    n_members = max((len(r.get("members") or {}) for r in runs), default=2) or 2
    chance = 100 / n_members
    ax.axhline(chance, color="#191919", linewidth=0.8, linestyle="--",
               label=f"chance agreement ({n_members} spines, {chance:.0f}%)")
    ax.legend(loc="upper left", fontsize=7.5, frameon=False)
    ax.set_xticks(list(xs), [r["platform"] for r in runs])
    ax.set_ylim(0, 125)
    ax.set_ylabel("flows on the Alpha32-predicted spine (%)")
    ax.set_title("E5: ECMP path consistency vs MirLab Alpha32 hash (Fig. 13)", fontsize=10)
    ax.grid(True, axis="y", color="#e0e0e0", linewidth=0.6)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    fig.supxlabel("\n".join(f"{r['platform']}: {r['_path']}" for r in runs),
                  fontsize=6, color="#666666", ha="left", x=0.01)
    return fig


def chart(out: Path | None = None, root: Path | None = None) -> Path:
    """docs/results/figures/e5_path_consistency.png from the newest full run per platform."""
    from mlab.exp import charts
    runs = charts.select(common.load_runs(EXP, root=root))
    p = Path(out or common.RESULTS / "figures") / "e5_path_consistency.png"
    p.parent.mkdir(parents=True, exist_ok=True)
    fig_e5(runs).savefig(p, dpi=150, facecolor="white")
    return p


def run(platform: str, topo_path: str | None, quick: bool,
        poll_sleep_usec=common.DEFAULT_POLL, results_root: Path | None = None) -> Path:
    """Run E5 into <results>/e5_paths/<platform>/<stamp>/: route.json, flows.json,
    summary.json last. Failures after the run dir exists are recorded as status "error"."""
    common.require_clean_lab()
    poll = common.poll_sleep_for(platform, poll_sleep_usec)
    topo = load_topology(topo_path or common.fabric_topo(platform))
    out = common.new_run_dir(EXP, platform, root=results_root)
    summary: dict = {"topo": topo.name, "status": "error", "pkts_per_flow": PKTS,
                     "threshold": THRESHOLD, "flow_seed": SEED}
    summary.update(common.platform_fields(platform, poll))
    try:
        _measure(topo, platform, quick, poll, out, summary)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - recorded; Ctrl-C aborts
        summary["status"] = "error"
        summary["error"] = f"{type(e).__name__}: {e}"
    status = summary.pop("status")
    common.write_summary(out, summary, status=status, quick=quick)
    return out


if __name__ == "__main__":  # python -m mirswitch.exp.e5_paths  -> the chart
    print(chart())
