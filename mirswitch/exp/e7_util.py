"""E7: link-utilisation fidelity (paper §4.2.1 "Network performance", Fig. 14).

Does each spine-leaf link carry the share of the traffic that the hardware the emulated
leaves stand for would put on it?

Setup: the 2x2 fabric (fabric.yml; fabric-mir.yml on platforms whose switches have
`hardware` blocks). F = 40 UDP flows h1 -> h2, then F = 40 flows h2 -> h1 (quick: the first
QUICK_F of each direction), sent one after another with flowgen. Each flow has fixed ports
(random.Random(SEED)) and a size in packets drawn from a bounded Zipf law,
P(size = k) ~ k^-ZIPF_S for k in [MIN_PKTS, MAX_PKTS] (zipf_sizes, same Random); every
packet has a PAYLOAD-byte UDP payload. Same flows on every platform (replays()).

Measured: bytes on each of the 4 spine-leaf links (fabric_links), from the COUNTERS_DB port
counter SAI_PORT_STAT_IF_OUT_OCTETS (the counter behind `show interfaces counters`; portstat
does not print bytes). A link's bytes are its two TX counters summed: the leaf's uplink (the
flows the leaf hashed onto that spine) plus the spine's downlink to that leaf (return
direction: flows the other leaf hashed onto that spine). Port flex counters are off in the
lab configs, so the run turns them on (`counterpoll port enable`, 1 s) on all 4 switches
and waits SETTLE_S after the last flow of each direction.

Predicted: each flow goes to spine ecmp.select(hash platform of its source leaf, flow,
members of that leaf), members = the leaf's next hops for the other host's subnet (`show ip
route ... json`), and adds its packets to both links of that spine (source leaf's and
destination leaf's). Hash platform as in E5: the leaf's own `hardware.platform` where the
switches have hardware, else the production leaf's (lab/topo/production-ref.yml), Alpha32
for both leaves. Shares are in % of the 4 links' total; predicted shares count packets,
which equals bytes because every flow packet has the same size.

Result: deviation = population standard deviation over the 4 links of (measured share -
predicted share), in percentage points. Also per direction (counters snapshot between the
two directions) and an "even split" reference: the deviation a perfect 50/50 balancer that
ignores the hash would get against the same prediction.

Note (small fabric): every flow crosses exactly 2 links, both on the spine it was hashed to,
so leaf1-spineX and leaf2-spineX carry the same flows; the 4 shares come in 2 equal pairs and
the deviation measures how far the measured spine split is from the predicted one.
"""
from __future__ import annotations

import functools
import ipaddress
import itertools
import json
import random
import statistics
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from mirswitch.exp import e5_paths as e5
from mirswitch.hwmodel import ecmp
from mlab import cli, configgen
from mlab.exp import common
from mlab.runtime import uses_hardware
from mlab.runtime.base import docker
from mlab.topo import load_topology

EXP = "e7_util"
F = 40  # flows per direction
QUICK_F = 4
SEED = 2026
ZIPF_S = 1.2
MIN_PKTS, MAX_PKTS = 200, 20000
PAYLOAD = 512  # UDP payload bytes per packet
GAP_S = 0.001  # flowgen inter-packet gap (as E5)
IDLE_S = 2.0
SETTLE_S = 2.5  # > 2 port counter polls (1 s) after the last packet
COUNTER = "SAI_PORT_STAT_IF_OUT_OCTETS"
COUNTER_TIMEOUT_S = 60
DIRECTIONS = (("h1", "h2"), ("h2", "h1"))


@dataclass(frozen=True)
class Replay:
    src_host: str
    dst_host: str
    src_leaf: str
    dst_leaf: str
    flow: ecmp.Flow
    pkts: int


# ---------------------------------------------------------------- pure helpers
@functools.lru_cache(maxsize=None)
def _zipf_cum() -> tuple[list[int], list[float]]:
    ks = list(range(MIN_PKTS, MAX_PKTS + 1))
    return ks, list(itertools.accumulate(k ** -ZIPF_S for k in ks))


def zipf_sizes(n: int, rnd: random.Random) -> list[int]:
    """n sizes from P(k) ~ k^-ZIPF_S on the integers MIN_PKTS..MAX_PKTS."""
    ks, cum = _zipf_cum()
    return [rnd.choices(ks, cum_weights=cum)[0] for _ in range(n)]


def _host_leaf(topo, host: str) -> str:
    sw = {s.name for s in topo.switches}
    for ln in topo.links:
        for x, y in ((ln.a, ln.b), (ln.b, ln.a)):
            if x.node == host and y.node in sw:
                return y.node
    raise KeyError(f"{host} has no leaf link")


def replays(topo, f: int) -> list[Replay]:
    """The first f flows of each direction (h1->h2 first, then h2->h1). The full set
    (F per direction) is always drawn, so a quick run's flows are the full run's first ones."""
    rnd = random.Random(SEED)
    out = []
    for src, dst in DIRECTIONS:
        s_ip, d_ip = common.host_ip(topo, src), common.host_ip(topo, dst)
        s_leaf, d_leaf = _host_leaf(topo, src), _host_leaf(topo, dst)
        for i in range(F):
            sport = rnd.randint(20000, 60999)
            dport = rnd.randint(1024, 65535)
            (pkts,) = zipf_sizes(1, rnd)
            if i < f:
                out.append(Replay(src, dst, s_leaf, d_leaf,
                                  ecmp.Flow(s_ip, d_ip, 17, sport, dport), pkts))
    return out


def link_name(leaf: str, spine: str) -> str:
    return f"{leaf}-{spine}"


def _pct(vals: dict[str, float]) -> dict[str, float]:
    tot = sum(vals.values())
    if tot <= 0:
        raise ValueError(f"no traffic: {vals}")
    return {k: 100.0 * v / tot for k, v in vals.items()}


def predicted_spine(r: Replay, platform_sets: dict, members: dict) -> str:
    m = members[r.src_leaf]
    return m[ecmp.select(platform_sets[r.src_leaf], r.flow, list(m))]


def predicted_shares(flows: list[Replay], platform_sets: dict[str, str],
                     members: dict[str, dict[str, str]]) -> dict[str, float]:
    """{link: % of packets} if every leaf hashed with its platform's set.
    platform_sets: {leaf: hash platform}; members: {leaf: {next-hop IP: spine}}."""
    links = {link_name(leaf, sp): 0.0 for leaf, m in members.items() for sp in m.values()}
    for r in flows:
        sp = predicted_spine(r, platform_sets, members)
        links[link_name(r.src_leaf, sp)] += r.pkts
        links[link_name(r.dst_leaf, sp)] += r.pkts
    return _pct(links)


def measured_shares(counters_before: dict[str, dict[str, int]],
                    counters_after: dict[str, dict[str, int]]) -> dict[str, float]:
    """{link: % of bytes}; each link's bytes are the summed deltas of its counters."""
    return _pct({ln: sum(counters_after[ln][c] - v for c, v in cs.items())
                 for ln, cs in counters_before.items()})


def deviation(pred: dict[str, float], meas: dict[str, float]) -> float:
    """Population standard deviation over links of meas - pred, in percentage points."""
    if set(pred) != set(meas):
        raise ValueError(f"different links: {sorted(pred)} vs {sorted(meas)}")
    return statistics.pstdev([meas[k] - pred[k] for k in sorted(pred)])


def even_split_baseline(pred: dict[str, float]) -> float:
    """deviation() of an even split (every link 100/len %) against pred."""
    return deviation(pred, {k: 100.0 / len(pred) for k in pred})


def random_hash_reference(flows: list[Replay], members: dict[str, dict[str, str]],
                          pred: dict[str, float], trials: int = 2000,
                          seed: int = SEED) -> dict:
    """Simulated, not measured: the deviation against pred if each flow went to a spine
    picked uniformly at random from its source leaf's members (a hash unrelated to the
    hardware's). {"median", "p10", "p90"} in pp over `trials` draws (seeded)."""
    rnd = random.Random(seed)
    devs = []
    for _ in range(trials):
        links = dict.fromkeys(pred, 0.0)
        for r in flows:
            sp = rnd.choice(sorted(set(members[r.src_leaf].values())))
            links[link_name(r.src_leaf, sp)] += r.pkts
            links[link_name(r.dst_leaf, sp)] += r.pkts
        devs.append(deviation(pred, _pct(links)))
    devs.sort()
    q = lambda f: devs[min(len(devs) - 1, int(f * len(devs)))]  # noqa: E731
    return {"median": q(0.5), "p10": q(0.1), "p90": q(0.9), "trials": trials, "seed": seed}


def load_replays(flows_json: Path) -> list[Replay]:
    """The Replays a run sent, back from its flows.json."""
    recs = json.loads(Path(flows_json).read_text(encoding="utf-8"))
    return [Replay(r["src_host"], r["dst_host"], r["src_leaf"], r["dst_leaf"],
                   ecmp.Flow(**r["flow"]), r["pkts"]) for r in recs]


def fabric_links(topo, platform: str) -> dict[str, dict[str, tuple[str, str]]]:
    """{leaf-spine: {"leaf": (leaf, iface), "spine": (spine, iface)}} for every
    spine-leaf link; interface names from configgen.port_name (the names configgen writes)."""
    sws = {s.name: s for s in topo.switches}
    out = {}
    for ln in topo.links:
        ends = {sws[e.node].role: e for e in (ln.a, ln.b) if e.node in sws}
        if set(ends) != {"leaf", "spine"}:
            continue
        side = {}
        for role, e in ends.items():
            if e.sub is not None:
                raise ValueError(f"E7 expects unsplit fabric ports, got {e}")
            hw = sws[e.node].hardware.platform if sws[e.node].hardware else None
            side[role] = (e.node, configgen.port_name(platform, e.port, hw))
        out[link_name(side["leaf"][0], side["spine"][0])] = side
    return out


def spine_members(members: dict[str, str], leaf: str, links: dict) -> dict[str, str]:
    """{next-hop IP: spine} from a leaf's {next-hop IP: interface}."""
    by_if = {v["leaf"][1]: v["spine"][0] for v in links.values() if v["leaf"][0] == leaf}
    return {nh: by_if[i] for nh, i in members.items()}


def parse_octets(text: str) -> dict[str, int | None]:
    """{iface: octets} from lines "<iface> <value>" (value empty: not polled yet)."""
    out: dict[str, int | None] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        out[parts[0]] = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    return out


def by_link(raw: dict[str, dict[str, int]], links: dict) -> dict[str, dict[str, int]]:
    """{link: {"switch:iface": counter}} from {switch: {iface: counter}}."""
    return {ln: {f"{sw}:{i}": raw[sw][i] for sw, i in (v["leaf"], v["spine"])}
            for ln, v in links.items()}


# ---------------------------------------------------------------- measurement
def _ports_of(links: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for v in links.values():
        for sw, i in (v["leaf"], v["spine"]):
            out.setdefault(sw, []).append(i)
    return out


def _read(container: str, ifaces: list[str]) -> dict[str, int | None]:
    script = ("for i in " + " ".join(ifaces) + "; do "
              "oid=$(sonic-db-cli COUNTERS_DB HGET COUNTERS_PORT_NAME_MAP $i); "
              f"echo \"$i $(sonic-db-cli COUNTERS_DB HGET COUNTERS:$oid {COUNTER})\"; done")
    got = parse_octets(docker("exec", container, "sh", "-c", script))
    return {i: got.get(i) for i in ifaces}


def _snapshot(names: dict[str, str], ports: dict[str, list[str]]) -> dict[str, dict[str, int]]:
    """{switch: {iface: octets}}, waiting until every counter has been polled."""
    t0 = time.monotonic()
    while True:
        raw = {sw: _read(names[sw], ifs) for sw, ifs in ports.items()}
        if all(v is not None for d in raw.values() for v in d.values()):
            return raw  # type: ignore[return-value]
        if time.monotonic() - t0 > COUNTER_TIMEOUT_S:
            raise TimeoutError(f"port counters not polled after {COUNTER_TIMEOUT_S} s: {raw}")
        time.sleep(1)


def _deltas(a: dict, b: dict) -> dict:
    return {sw: {i: b[sw][i] - a[sw][i] for i in a[sw]} for sw in a}


def _result(flows: list[Replay], psets: dict, members: dict, before: dict, after: dict,
            links: dict) -> dict:
    pred = predicted_shares(flows, psets, members)
    meas = measured_shares(by_link(before, links), by_link(after, links))
    return {"links": {k: {"pred": round(pred[k], 3), "meas": round(meas[k], 3)}
                      for k in sorted(pred)},
            "std_dev_pp": round(deviation(pred, meas), 3),
            "even_split_baseline_pp": round(even_split_baseline(pred), 3)}


def _measure(topo, platform: str, quick: bool, poll, out: Path, summary: dict) -> None:
    problem = e5.host_image_problem()
    if problem:
        summary.update(status="error", error=problem)
        return
    try:
        summary["deploy"] = common.deploy(topo, platform, poll)
        bgp_s, bad = common.wait_bgp(topo, platform)
        summary["bgp_up_s"] = None if bgp_s is None else round(bgp_s, 1)
        if bgp_s is None:
            summary.update(status="error", error="BGP not up", bgp_unready=bad)
            return
        links = fabric_links(topo, platform)
        summary["fabric_links"] = links
        flows = replays(topo, QUICK_F if quick else F)
        leaves = sorted({r.src_leaf for r in flows})
        names = {sw: cli.cname(topo, platform, sw) for sw in _ports_of(links)}
        psets, src, members, routes = {}, {}, {}, {}
        for leaf in leaves:
            psets[leaf], src[leaf] = e5.hash_platform(topo, platform, leaf)
            if uses_hardware(platform):
                ok, lines = e5.hash_log(names[leaf], psets[leaf])
                summary.setdefault("switch_hash_log", {})[leaf] = lines
                if not ok:
                    summary.update(status="error", error=f"{leaf} did not load the "
                                   f"{psets[leaf]} hash set (no mirsw-hash line)")
                    return
            dst_host = next(r.dst_host for r in flows if r.src_leaf == leaf)
            h_if = next(h for h in topo.hosts if h.name == dst_host).ip
            prefix = str(ipaddress.ip_interface(h_if).network)
            m, raw = e5.wait_members(names[leaf], prefix)
            routes[leaf] = raw
            members[leaf] = spine_members(m, leaf, links)
        (out / "route.json").write_text(json.dumps(routes, indent=1) + "\n", encoding="utf-8")
        summary.update(hash_platforms=psets, hash_platform_sources=src, members=members)
        ports = _ports_of(links)
        for sw in ports:
            docker("exec", names[sw], "counterpoll", "port", "enable")
        summary["counters"] = {"source": f"COUNTERS_DB {COUNTER}",
                               "counterpoll": "port enable (1000 ms)", "settle_s": SETTLE_S}
        for s, d in DIRECTIONS:
            common.wait_ping(cli.cname(topo, platform, s), common.host_ip(topo, d))
        _snapshot(names, ports)
        time.sleep(SETTLE_S)
        i0 = _snapshot(names, ports)
        time.sleep(IDLE_S)
        i1 = _snapshot(names, ports)
        summary["idle"] = {"seconds": IDLE_S, "octets": _deltas(i0, i1)}
        snaps = [i1]
        records = []
        for s, d in DIRECTIONS:
            for r in (r for r in flows if r.src_host == s):
                sent = docker("exec", cli.cname(topo, platform, s), "flowgen", "-n", str(r.pkts),
                              "--sport", str(r.flow.src_port), "--dport", str(r.flow.dst_port),
                              "--size", str(PAYLOAD), "--gap", str(GAP_S), r.flow.dst_ip)
                rec = asdict(r)
                rec["predicted_spine"] = predicted_spine(r, psets, members)
                rec["sent"] = sent.strip()
                records.append(rec)
            time.sleep(SETTLE_S)
            snaps.append(_snapshot(names, ports))
        (out / "flows.json").write_text(json.dumps(records, indent=1) + "\n", encoding="utf-8")
        (out / "counters.json").write_text(json.dumps(
            {"counter": COUNTER, "before": snaps[0],
             "after_" + "_".join(DIRECTIONS[0]): snaps[1],
             "after_" + "_".join(DIRECTIONS[1]): snaps[2]}, indent=1) + "\n", encoding="utf-8")
        summary.update(_result(flows, psets, members, snaps[0], snaps[2], links))
        summary["directions"] = {
            f"{s}->{d}": _result([r for r in flows if r.src_host == s], psets, members,
                                 snaps[k], snaps[k + 1], links)
            for k, (s, d) in enumerate(DIRECTIONS)}
        summary["flows_per_direction"] = QUICK_F if quick else F
        summary["pkts_total"] = sum(r.pkts for r in flows)
        summary["status"] = "ok"
    finally:
        cli.destroy(topo, platform)


# ---------------------------------------------------------------- Fig. 14-style chart
COLORS = {"vs": "#8a8a8a", "vpp": "#257de0", "mir": "#f47230"}  # as E5
PLATFORM_ORDER = ("vs", "vpp", "mir")  # not e5.X: e5 may still be importing (cycle via mlab.exp)


def fig_e7(runs: list[dict], random_ref: dict | None = None):
    """Left: deviation (pp) per platform, with the even-split line and (if given) the
    simulated random-hash band. Right: per-link measured share, predicted marked."""
    from mlab.exp import charts  # noqa: F401 - selects the Agg backend before Figure
    from matplotlib.figure import Figure
    fig = Figure(figsize=(9.0, 3.9), layout="constrained")
    ax, ax2 = fig.subplots(1, 2, width_ratios=[1, 1.6])
    runs = sorted(runs, key=lambda r: PLATFORM_ORDER.index(r["platform"])
                  if r["platform"] in PLATFORM_ORDER else 99)
    xs = list(range(len(runs)))
    vals = [r["std_dev_pp"] for r in runs]
    ax.bar(xs, vals, color=[COLORS.get(r["platform"], "#444444") for r in runs], width=0.6)
    bases = sorted({r.get("even_split_baseline_pp") for r in runs} - {None})
    tops = [random_ref["p90"]] if random_ref else []
    top = max(vals + bases + tops + [1.0]) * 1.6
    for x, v in zip(xs, vals):
        # a value label just above the bar would sit on a baseline there: put it inside
        inside = any(v <= b < v + 0.07 * top for b in bases) and v > 0.05 * top
        ax.annotate(f"{v:.2f} pp", (x, v), xytext=(0, -3 if inside else 3),
                    textcoords="offset points", ha="center", va="top" if inside else "bottom",
                    color="white" if inside else "black", fontsize=8)
    for b in bases:
        ax.axhline(b, color="#191919", linewidth=0.8, linestyle="--",
                   label=f"even split, ignoring the hash ({b:.1f} pp)" if b == bases[0] else None)
    if random_ref:
        ax.axhspan(random_ref["p10"], random_ref["p90"], color="#191919", alpha=0.08,
                   label=f"random per-flow hash, simulated:\n"
                         f"p10-p90 {random_ref['p10']:.1f}-{random_ref['p90']:.1f} pp, "
                         f"median {random_ref['median']:.1f} pp")
    if bases or random_ref:
        ax.legend(loc="upper right", fontsize=6.5, frameon=False)  # above the bars: ylim x1.6
    ax.set_xticks(xs, [r["platform"] for r in runs])
    ax.set_ylim(0, top)
    ax.set_ylabel("std. dev. of (measured - predicted)\nlink share (pp)")
    ax.set_title("E7: link-utilisation deviation (Fig. 14)", fontsize=10)
    links = sorted({k for r in runs for k in r.get("links", {})})
    w = 0.8 / max(len(runs), 1)
    for j, r in enumerate(runs):
        bx = [i - 0.4 + w * (j + 0.5) for i in range(len(links))]
        by = [r["links"][k]["meas"] for k in links]
        ax2.bar(bx, by, width=w, color=COLORS.get(r["platform"], "#444444"),
                label=f"{r['platform']} measured")
        for x, y in zip(bx, by):
            if y < 1:  # invisible bar: say its value
                ax2.annotate(f"{y:.2f}", (x, y), xytext=(0, 2), textcoords="offset points",
                             ha="center", fontsize=6, rotation=90)
    if runs:
        pred = runs[-1]["links"]
        ax2.scatter(range(len(links)), [pred[k]["pred"] for k in links], marker="_", s=900,
                    color="#191919", linewidths=1.5, label="Alpha32 prediction", zorder=3)
    ax2.set_xticks(range(len(links)), links, fontsize=8)
    ax2.set_ylabel("share of spine-leaf bytes (%)")
    ax2.set_title("per-link share (each flow crosses 2 links of one spine)", fontsize=9)
    ax2.legend(fontsize=7, frameon=False, loc="upper left", markerscale=0.3)
    ax2.set_ylim(0, 65)
    for a in (ax, ax2):
        a.grid(True, axis="y", color="#e0e0e0", linewidth=0.6)
        a.set_axisbelow(True)
        for s in ("top", "right"):
            a.spines[s].set_visible(False)
    fig.supxlabel("\n".join(f"{r['platform']}: {r['_path']}" for r in runs),
                  fontsize=6, color="#666666", ha="left", x=0.01)
    return fig


def chart(out: Path | None = None, root: Path | None = None) -> Path:
    """docs/results/figures/e7_link_util.png from the newest full run per platform."""
    from mlab.exp import charts
    runs = charts.select(common.load_runs(EXP, root=root))
    ref = None
    for r in runs:  # every full run sends the same flows; reference from the first found
        fj = common.REPO_ROOT / Path(r["_path"]).parent / "flows.json"
        if fj.is_file() and r.get("members"):
            pred = {k: v["pred"] for k, v in r["links"].items()}
            ref = random_hash_reference(load_replays(fj), r["members"], pred)
            break
    p = Path(out or common.RESULTS / "figures") / "e7_link_util.png"
    p.parent.mkdir(parents=True, exist_ok=True)
    fig_e7(runs, ref).savefig(p, dpi=150, facecolor="white")
    return p


def run(platform: str, topo_path: str | None, quick: bool,
        poll_sleep_usec=common.DEFAULT_POLL, results_root: Path | None = None) -> Path:
    """Run E7 into <results>/e7_util/<platform>/<stamp>/: route.json, flows.json,
    counters.json, summary.json last. Failures are recorded as status "error"."""
    common.require_clean_lab()
    poll = common.poll_sleep_for(platform, poll_sleep_usec)
    topo = load_topology(topo_path or common.fabric_topo(platform))
    out = common.new_run_dir(EXP, platform, root=results_root)
    summary: dict = {"topo": topo.name, "status": "error", "flow_seed": SEED, "zipf_s": ZIPF_S,
                     "pkts_range": [MIN_PKTS, MAX_PKTS], "payload_bytes": PAYLOAD,
                     "gap_s": GAP_S}
    summary.update(common.platform_fields(platform, poll))
    try:
        _measure(topo, platform, quick, poll, out, summary)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - recorded; Ctrl-C aborts
        summary["status"] = "error"
        summary["error"] = f"{type(e).__name__}: {e}"
    status = summary.pop("status")
    common.write_summary(out, summary, status=status, quick=quick)
    return out


if __name__ == "__main__":  # python -m mirswitch.exp.e7_util  -> the chart
    print(chart())
