"""E6: BFD stability and failure detection (paper §2.2.1).

fabric.yml with BFD {interval_ms: 100, multiplier: 3} on every BGP session (FRR bfdd, enabled by
mlab through an FRR fragment: bgpcfgd has no BFD path, see configgen.frr_bfd_conf). Phases:

(a) idle IDLE_S: BFD state changes on every switch, `show bfd peers json` polled every ~1 s.
(b) LOAD_S under E2's maximum-rate UDP load h1 -> h2 (iperf3 -b 0, E2b's 128 B): same count.
(c) TRIALS x: take down the leaf1 uplink h1 -> h2 traffic uses (`ip link set ethX down` inside
    leaf1). detection_ms = link down until leaf1's BFD shows that peer not up; reroute_gap_ms =
    the gap in a `ping -D -i 0.01` h1 -> h2 stream that contains the link-down (last reply at or
    before it to the first reply after it; reroute_status "not_recovered" and no gap if traffic
    never resumed in the window). Then the link comes
    back and the next trial waits for BFD Up and BGP Established everywhere.

Polling runs as one long `docker exec` per switch with a shell loop inside the container that
stamps each sample (date +%s.%N, taken right after the vtysh call returned). One vtysh call
costs ~24 ms, so phase (c) polls back to back (no sleep): the achieved sample period is
recorded per trial (poll_period_ms) and detection_ms is an upper bound within one period.
Phases (a)/(b) also record bfdd's own per-session up/down event counters before and after,
which catch flaps shorter than the 1 s poll.

Quick mode: QUICK_IDLE_S idle, no load phase, 1 trial.
"""
from __future__ import annotations

import dataclasses
import ipaddress
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mlab import cli
from mlab.exp import common
from mlab.exp.common import expected_neighbors, median, parse_udp
from mlab.exp.e2_pps import E2B_LENGTH
from mlab.runtime.base import docker
from mlab.topo import Bfd, Topology, load_topology

TOPO = str(common.REPO_ROOT / "lab" / "topo" / "fabric.yml")
BFD = Bfd(interval_ms=100, multiplier=3)
BFD_PATH = "frr_fragment"  # not bgpcfgd: its BGP_NEIGHBOR template has no bfd field
IDLE_S = 300
LOAD_S = 300
TRIALS = 10
QUICK_IDLE_S = 30
STABLE_POLL_S = 1
LEAF = "leaf1"
LOAD_LENGTH = E2B_LENGTH
PING_S = 8          # ping -w per trial
DOWN_AT_S = 2       # link goes down this long after the ping and poller start
FAIL_POLL_S = 6     # in-container back-to-back poll per trial
BFD_UP_TIMEOUT_S = 120
SETTLE_S = 30
QUICK_SETTLE_S = 5
RECOVER_SETTLE_S = 5

_PING_LINE = re.compile(r"^\[(\d+\.\d+)\] \d+ bytes from .*?(?: time=([\d.]+) ms)?$")


# --- pure parsers ---

def parse_bfd_peers(text: str) -> dict[str, str]:
    """{peer: status} from vtysh `show bfd peers json`. ValueError on anything else."""
    data = json.loads(text)  # ValueError (JSONDecodeError) on empty / non-JSON output
    if not isinstance(data, list):
        raise ValueError("show bfd peers json: not a list")
    try:
        return {p["peer"]: p["status"] for p in data}
    except (TypeError, KeyError):
        raise ValueError("show bfd peers json: entry without peer/status") from None


def parse_bfd_counters(text: str) -> dict[str, dict]:
    """{peer: {"up": session-up events, "down": session-down events}} from vtysh
    `show bfd peers counters json`."""
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("show bfd peers counters json: not a list")
    try:
        return {p["peer"]: {"up": p["session-up"], "down": p["session-down"]} for p in data}
    except (TypeError, KeyError):
        raise ValueError("show bfd peers counters json: missing peer/session-up/session-down") from None


def counter_events(before: dict, after: dict) -> int | None:
    """Up + down events between two parse_bfd_counters snapshots; None if a peer is missing."""
    try:
        return sum(after[p]["up"] - before[p]["up"] + after[p]["down"] - before[p]["down"]
                   for p in set(before) | set(after))
    except KeyError:
        return None


def _replies(ping_output: str) -> list[tuple[float, float]]:
    """[(arrival, send)] per reply line of `ping -D`, in output order. send = arrival - the
    printed RTT (time=X ms), i.e. when that probe left h1."""
    out = []
    for m in map(_PING_LINE.match, ping_output.splitlines()):
        if m:
            t = float(m[1])
            out.append((t, t - float(m[2]) / 1000 if m[2] else t))
    return out


def max_gap_ms(ping_output: str, t_down: float | None = None) -> float | None:
    """Gap between consecutive replies of a `ping -D` stream (arrival times), in ms.
    Without t_down: the longest one (None: < 2 replies). With t_down: the gap that contains the
    failure, anchored on send time: from the reply to the last probe sent at or before t_down to
    the reply to the first probe sent after it. (Anchoring on arrival is wrong when the RTT is
    not ~0: on vpp, RTT ~11 ms, the reply to a probe sent just before t_down arrives after it.)
    None if either reply is missing; no reply to a probe sent after t_down = traffic never
    resumed in the window, an outage, not a short gap."""
    r = _replies(ping_output)
    if t_down is None:
        return max(b[0] - a[0] for a, b in zip(r, r[1:])) * 1000 if len(r) > 1 else None
    before = [a for a, s in r if s <= t_down]
    after = [a for a, s in r if s > t_down]
    if not before or not after:
        return None
    return (after[0] - before[-1]) * 1000


def reroute(ping_output: str, t_down: float) -> dict:
    """{"reroute_gap_ms", "reroute_status"} for a failover trial: status "recovered" (gap is
    max_gap_ms(..., t_down)), "not_recovered" (no reply to a probe sent after t_down within the
    ping window; gap None) or "no_reply_before_down" (the stream never worked before the
    failure; gap None)."""
    if not any(s <= t_down for _, s in _replies(ping_output)):
        return {"reroute_gap_ms": None, "reroute_status": "no_reply_before_down"}
    g = max_gap_ms(ping_output, t_down)
    if g is None:
        return {"reroute_gap_ms": None, "reroute_status": "not_recovered"}
    return {"reroute_gap_ms": round(g, 1), "reroute_status": "recovered"}


def poll_script(seconds: float, interval: float) -> str:
    """sh loop for inside a switch: for `seconds`, one line per sample, `<epoch> <compact
    show bfd peers json>`, the stamp taken after vtysh returned. interval 0 = back to back."""
    pause = f"; sleep {interval}" if interval else ""
    return (f"end=$(( $(date +%s) + {int(seconds)} )); while [ $(date +%s) -lt $end ]; do "
            f"j=$(vtysh -c 'show bfd peers json' 2>/dev/null | tr -d '\\n'); "
            f'echo "$(date +%s.%N) $j"{pause}; done')


def parse_poll_log(text: str) -> list[tuple[float, dict | None]]:
    """[(epoch, {peer: status} or None for a failed sample)] from poll_script output."""
    out: list[tuple[float, dict | None]] = []
    for line in text.splitlines():
        ts, _, rest = line.strip().partition(" ")
        try:
            t = float(ts)
        except ValueError:
            continue
        try:
            st = parse_bfd_peers(rest)
        except ValueError:
            st = None
        out.append((t, st))
    return out


def count_changes(samples: list[dict | None]) -> int:
    """Per-peer status changes between consecutive good samples (None samples skipped; a
    peer appearing or disappearing counts as a change)."""
    n, prev = 0, None
    for st in samples:
        if st is None:
            continue
        if prev is not None:
            n += sum(prev.get(p) != st.get(p) for p in set(prev) | set(st))
        prev = st
    return n


def detection(samples: list[tuple[float, dict | None]], t_down: float, peer: str) -> dict | None:
    """First sample at/after t_down where `peer` is not up: {"detection_ms", "sample_gap_ms"
    (time since the sample before it = the resolution of that reading)}; None if never."""
    prev = None
    for ts, st in samples:
        if ts >= t_down and st is not None and st.get(peer) != "up":
            return {"detection_ms": round((ts - t_down) * 1000, 1),
                    "sample_gap_ms": None if prev is None else round((ts - prev) * 1000, 1)}
        prev = ts
    return None


def poll_period_ms(samples: list[tuple[float, dict | None]]) -> float | None:
    ts = [t for t, _ in samples]
    return round(median([b - a for a, b in zip(ts, ts[1:])]) * 1000, 1) if len(ts) > 1 else None


def uplinks(topo: Topology, leaf: str) -> dict[str, str]:
    """{container iface eth<k+1>: BGP peer address} for `leaf`'s switch-facing links, k = the
    link's place among all of `leaf`'s (port, subport)s (the order of cli._ifaces_for)."""
    sw = {s.name for s in topo.switches}
    order = sorted((ep.port, -1 if ep.sub is None else ep.sub)
                   for link in topo.links for ep in (link.a, link.b) if ep.node == leaf)
    out = {}
    for link in topo.links:
        for me, other in ((link.a, link.b), (link.b, link.a)):
            if me.node == leaf and other.node in sw:
                net = ipaddress.ip_network(link.subnet)
                peer = net[0] if other == link.a else net[1]
                k = order.index((me.port, -1 if me.sub is None else me.sub))
                out[f"eth{k + 1}"] = str(peer)
    return dict(sorted(out.items()))


def vpp_bfd_session_count(text: str) -> int | None:
    """Sessions in VPP's own BFD (vppctl show bfd sessions): non-zero = offloaded to the dataplane."""
    m = re.search(r"Number of configured BFD sessions: (\d+)", text)
    return int(m[1]) if m else None


def summarize_trials(trials: list[dict]) -> dict:
    """median/max over trials with a value (an unrecovered trial has reroute_gap_ms None and is
    left out of them), plus how many trials ended in each reroute_status."""
    out: dict = {}
    for key in ("detection_ms", "reroute_gap_ms"):
        v = [t[key] for t in trials if t.get(key) is not None]
        out[key] = {"n": len(v), "median": round(median(v), 1) if v else None,
                    "max": round(max(v), 1) if v else None}
    counts: dict[str, int] = {}
    for t in trials:
        if "reroute_status" in t:
            counts[t["reroute_status"]] = counts.get(t["reroute_status"], 0) + 1
    out["reroute_status_counts"] = counts
    return out


# --- lab side ---

def _peers(c: str) -> dict | None:
    try:
        return parse_bfd_peers(docker("exec", c, "vtysh", "-c", "show bfd peers json", check=False))
    except ValueError:
        return None


def _counters(c: str) -> dict | None:
    try:
        return parse_bfd_counters(docker("exec", c, "vtysh", "-c", "show bfd peers counters json",
                                         check=False))
    except ValueError:
        return None


def _wait_bfd_up(sws: dict[str, str], expected: dict[str, int],
                 timeout: float = BFD_UP_TIMEOUT_S) -> tuple[float | None, dict]:
    """(seconds until every switch has its `expected` sessions all up, {}); on timeout
    (None, {switch: last {peer: status} or None})."""
    t0 = time.monotonic()
    while True:
        last = {s: _peers(c) for s, c in sws.items()}
        bad = {s: st for s, st in last.items()
               if st is None or len(st) != expected[s] or any(v != "up" for v in st.values())}
        if not bad:
            return time.monotonic() - t0, {}
        if time.monotonic() - t0 > timeout:
            return None, bad
        time.sleep(0.5)


def _vpp_offload(c: str, out: Path) -> dict:
    """Is FRR's BFD offloaded to VPP (SwitchVppBfd.cpp via orchagent's bfdorch)? Look at VPP's
    own BFD sessions (vppctl show bfd sessions) and APP_DB BFD_SESSION_TABLE while every FRR
    session is Up."""
    show = docker("exec", c, "vppctl", "show", "bfd", "sessions", check=False)
    keys = docker("exec", c, "sonic-db-cli", "APPL_DB", "KEYS", "BFD_SESSION_TABLE*", check=False)
    (out / "vpp-bfd-offload.txt").write_text(f"$ vppctl show bfd sessions\n{show}\n"
                                             f"$ sonic-db-cli APPL_DB KEYS BFD_SESSION_TABLE*\n{keys}\n",
                                             encoding="utf-8")
    n = vpp_bfd_session_count(show)
    app = len([k for k in keys.splitlines() if k.strip()])
    return {"switch": c, "vpp_bfd_sessions": n, "appl_db_bfd_session_keys": app,
            "offloaded": None if n is None else (n > 0 or app > 0)}


def _stable_phase(sws: dict[str, str], seconds: int, load: tuple | None, out: Path, tag: str) -> dict:
    """Poll every switch every STABLE_POLL_S for `seconds`; with load = (h1, h2, h2_ip) run the
    max-rate UDP flow meanwhile."""
    before = {s: _counters(c) for s, c in sws.items()}
    if load:
        common.start_server(load[1])
    with ThreadPoolExecutor(len(sws) + 1) as ex:
        polls = {s: ex.submit(docker, "exec", c, "sh", "-c", poll_script(seconds, STABLE_POLL_S))
                 for s, c in sws.items()}
        flow = (ex.submit(common.iperf3, load[0], load[2], udp=True, length=LOAD_LENGTH,
                          seconds=seconds, bitrate="0") if load else None)
        texts = {s: f.result() for s, f in polls.items()}
        ip_res = flow.result() if flow else None
    after = {s: _counters(c) for s, c in sws.items()}
    samples = {s: parse_poll_log(t) for s, t in texts.items()}
    per = {s: count_changes([st for _, st in v]) for s, v in samples.items()}
    ev = {s: (counter_events(before[s], after[s]) if before[s] and after[s] else None) for s in sws}
    res = {"seconds": seconds, "poll_interval_s": STABLE_POLL_S, "state_changes": sum(per.values()),
           "state_changes_per_switch": per,
           "n_samples": {s: len(v) for s, v in samples.items()},
           "failed_samples": {s: sum(st is None for _, st in v) for s, v in samples.items()},
           "counter_events_per_switch": ev,
           "counter_events": None if None in ev.values() else sum(ev.values())}
    raw = {"samples": {s: [[t, st] for t, st in v] for s, v in samples.items()},
           "counters_before": before, "counters_after": after}
    if load:
        raw["iperf3"] = ip_res
        p = parse_udp(ip_res)
        res["load"] = {"from": "h1", "to": "h2", "length": LOAD_LENGTH, "bitrate": "0",
                       **({"error": p["error"]} if "error" in p else
                          {"rx_pps": round(p["rx_pps"], 1), "lost_pct": round(p["lost_pct"], 2)})}
        if "error" in p:
            docker("exec", load[1], "pkill", "iperf3", check=False)
    (out / f"phase-{tag}.json").write_text(json.dumps({**res, "raw": raw}, indent=1) + "\n",
                                           encoding="utf-8")
    return res


def _active_uplink(leaf_c: str, h1: str, ip: str, eths: list[str]) -> str:
    """The leaf uplink with the most tx packets during a 1 s ping burst h1 -> h2."""
    paths = [f"/sys/class/net/{e}/statistics/tx_packets" for e in eths]

    def tx() -> list[int]:
        return [int(x) for x in docker("exec", leaf_c, "cat", *paths).split()]

    a = tx()
    docker("exec", h1, "ping", "-q", "-c", "100", "-i", "0.01", ip, check=False)
    b = tx()
    return max(zip(eths, a, b), key=lambda r: r[2] - r[1])[0]


def _failover_trial(i: int, topo: Topology, platform: str, sws: dict[str, str], h1: str, ip: str,
                    out: Path) -> dict:
    leaf_c = sws[LEAF]
    ups = uplinks(topo, LEAF)
    eth = _active_uplink(leaf_c, h1, ip, list(ups))
    peer = ups[eth]
    try:
        with ThreadPoolExecutor(2) as ex:
            ping = ex.submit(docker, "exec", h1, "ping", "-D", "-i", "0.01", "-w", str(PING_S), ip,
                             check=False)
            poll = ex.submit(docker, "exec", leaf_c, "sh", "-c", poll_script(FAIL_POLL_S, 0))
            time.sleep(DOWN_AT_S)
            t_down = float(docker("exec", leaf_c, "sh", "-c",
                                  f"date +%s.%N; ip link set {eth} down").split()[0])
            ping_out, poll_out = ping.result(), poll.result()
        diag = docker("exec", leaf_c, "vtysh", "-c", f"show bfd peer {peer} json", check=False)
    finally:
        docker("exec", leaf_c, "ip", "link", "set", eth, "up")
    samples = parse_poll_log(poll_out)
    det = detection(samples, t_down, peer)
    try:
        diagnostic = json.loads(diag).get("diagnostic")
    except (ValueError, AttributeError):
        diagnostic = None
    rec = {"trial": i, "eth": eth, "peer": peer, "t_down": t_down,
           "detection_ms": det["detection_ms"] if det else None,
           "sample_gap_ms": det["sample_gap_ms"] if det else None,
           "poll_period_ms": poll_period_ms(samples), "n_samples": len(samples),
           "diagnostic_after": diagnostic,
           **reroute(ping_out, t_down),
           "ping_replies": sum(1 for ln in ping_out.splitlines() if _PING_LINE.match(ln))}
    up_s, bad = _wait_bfd_up(sws, expected_neighbors(topo))
    bgp_s, bgp_bad = common.wait_bgp(topo, platform)
    rec.update(bfd_up_again_s=None if up_s is None else round(up_s, 2),
               bgp_up_again_s=None if bgp_s is None else round(bgp_s, 1))
    if up_s is None:
        rec["bfd_not_up_again"] = bad
    if bgp_s is None:
        rec["bgp_not_up_again"] = bgp_bad
    (out / f"trial-{i:02d}.json").write_text(json.dumps(
        {**rec, "raw": {"samples": [[t, st] for t, st in samples], "ping": ping_out}}, indent=1) + "\n",
        encoding="utf-8")
    time.sleep(RECOVER_SETTLE_S)
    return rec


def _measure(topo: Topology, platform: str, quick: bool, poll, out: Path, summary: dict) -> None:
    try:
        summary["deploy"] = common.deploy(topo, platform, poll)
        sws = {s.name: cli.cname(topo, platform, s.name) for s in topo.switches}
        h1, h2 = (cli.cname(topo, platform, h) for h in ("h1", "h2"))
        ip = common.host_ip(topo, "h2")
        bgp_s, bgp_bad = common.wait_bgp(topo, platform)
        summary["bgp_up_s"] = None if bgp_s is None else round(bgp_s, 1)
        up_s, bad = _wait_bfd_up(sws, expected_neighbors(topo))
        summary["bfd_up_s"] = None if up_s is None else round(up_s, 2)
        if up_s is None:
            summary["status"] = "error"
            summary["error"] = f"bfd_not_up: BFD sessions not Up after {BFD_UP_TIMEOUT_S} s"
            summary["bfd_not_up"] = bad
            summary["bgp_unready"] = bgp_bad or None
            return
        if common.is_vpp_based(platform):
            summary["bfd_offload"] = _vpp_offload(sws[LEAF], out)
        common.wait_ping(h1, ip)
        time.sleep(QUICK_SETTLE_S if quick else SETTLE_S)
        phases = {"idle": _stable_phase(sws, QUICK_IDLE_S if quick else IDLE_S, None, out, "a-idle")}
        phases["load"] = (None if quick else
                          _stable_phase(sws, LOAD_S, (h1, h2, ip), out, "b-load"))
        summary["phases"] = phases
        trials = [_failover_trial(i, topo, platform, sws, h1, ip, out)
                  for i in range(1, (1 if quick else TRIALS) + 1)]
        periods = [t["poll_period_ms"] for t in trials if t["poll_period_ms"] is not None]
        summary["failover"] = {"leaf": LEAF, "trials": trials, **summarize_trials(trials),
                               "poll_period_ms_median": round(median(periods), 1) if periods else None}
        again = any("bfd_not_up_again" in t or "bgp_not_up_again" in t for t in trials)
        summary["status"] = "partial" if again else "ok"
    finally:
        cli.destroy(topo, platform)


def run(platform: str, topo_path: str | None, quick: bool,
        poll_sleep_usec=common.DEFAULT_POLL, results_root: Path | None = None) -> Path:
    """Run E6 into docs/results/e6_bfd/<platform>/<stamp>/: phase-a-idle.json, phase-b-load.json,
    trial-NN.json (raw samples + ping), summary.json last. A failure after the run dir exists
    is recorded as status "error" in summary.json (the fabric is destroyed in `finally`)."""
    common.require_clean_lab()
    poll = common.poll_sleep_for(platform, poll_sleep_usec)
    topo = load_topology(topo_path or common.fabric_topo(platform))
    if topo.bfd is None:
        topo = dataclasses.replace(topo, bfd=BFD)
    out = common.new_run_dir("e6_bfd", platform, root=results_root)
    summary: dict = {"topo": topo.name, "status": "error",
                     "bfd": {"interval_ms": topo.bfd.interval_ms, "multiplier": topo.bfd.multiplier,
                             "path": BFD_PATH},
                     "poll": {"stable_interval_s": STABLE_POLL_S,
                              "failover": "back-to-back vtysh in one in-container sh loop"}}
    summary.update(common.platform_fields(platform, poll))
    try:
        _measure(topo, platform, quick, poll, out, summary)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - recorded (incl. a RAM refusal); Ctrl-C aborts
        summary["status"] = "error"
        summary["error"] = f"{type(e).__name__}: {e}"
    status = summary.pop("status")
    common.write_summary(out, summary, status=status, quick=quick)
    return out
