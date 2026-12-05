"""E4: topology similarity to a reference "production" topology (paper §4.2.1, Fig. 12).

The reference is `lab/topo/production-ref.yml` (2 MirLab Beta16 spines whose ports 0 and 1 are
split 2x100G, 4 MirLab Alpha32 leaves, one host per leaf). reference_graph() turns that file
into a graph: one node per switch (attr `mac` = the hardware block's base MAC), one edge per
switch-to-switch link (attrs `a_port`, `b_port` = SONiC port names as the MirLab platform names
them, `speed_g` = the port speed in Gb/s). Hosts are not nodes.

observed_graph() builds the same kind of graph **from the running switches**, not from the
topology file. Neither image has LLDP, so each switch is asked for:
- its routed interfaces and their IPs (`show ip interfaces`),
- its neighbor table (`show arp`: peer IP, peer MAC, local interface),
- its system MAC (CONFIG_DB DEVICE_METADATA.localhost.mac) and port speeds (CONFIG_DB PORT).
A neighbor whose MAC is another switch's system MAC is an edge to that switch; the peer port is
the interface on that switch that holds the neighbor's IP. Neighbors that are not switches
(hosts) are listed in the summary as `unmatched` and are not edges.

similarity() = 1 - GED / max(|Vp|+|Ep|, |Ve|+|Ee|) (the paper's definition, §4.2.1 p. 1662),
GED from networkx.graph_edit_distance with node_match on `mac` and edge_match on
(a_port, b_port, speed_g) (the ports compared as an unordered pair, edge_key), stopped after a
timeout (recorded, with whether it was hit). This "main measure" is the top-level
`similarity`/`ged`. The summary also has "structure" (GED with no attributes: the bare shape)
and "by_name" (named_distance: the cost of MAC, port and speed differences with switches
mapped by name), to show where the distance comes from.

What is deployed depends on the platform:
- platforms whose hardware comes from the topology (mir): production-ref.yml itself.
- vs, vpp (traditional emulation; neither has platform-driven breakout), two deployments of
  traditional_topology() of the same file, one after the other:
  - "recabled" (top-level keys and files): each split link on its own unsplit port; subport 0
    keeps the port, every other subport takes the lowest port the switch does not use;
  - "dropped" (`dropped` key, dropped/ dir): one link per port, as in the paper's Fig. 11;
    links on subports >= 1 are left out.
  `paper_comparable` is the structural similarity of the variant the paper's Fig. 12 compares
  (dropped on vs/vpp, the production deployment on mir).
  No hardware block. The switches get random locally administered MACs from the fixed MAC_SEED
  (recorded). We wanted no MAC in the config so that SONiC picks its own; under
  mlab's `--network none` that was run once and does not boot: there is no eth0, orchagent.sh
  falls back to it, orchagent gets an empty `-m` and goes FATAL
  (checked on vs and vpp).

Quick mode: the same deployments with a shorter GED timeout (QUICK_GED_TIMEOUT_S).
"""
from __future__ import annotations

import ipaddress
import itertools
import json
import random
import re
import time
from pathlib import Path

import networkx as nx
import yaml

from mlab import cli
from mlab.exp import common
from mlab.runtime import uses_hardware
from mlab.topo import Endpoint, Topology, load_topology

TOPO = str(common.REPO_ROOT / "lab" / "topo" / "production-ref.yml")
GED_TIMEOUT_S = 300
QUICK_GED_TIMEOUT_S = 60
BGP_TIMEOUT_S = 600
EDGE_ATTRS = ("a_port", "b_port", "speed_g")
MAC_SEED = 20261203  # fixed, so vs and vpp runs get the same traditional MACs
_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


# ---------------------------------------------------------------- graphs
def _add_edge(g: nx.MultiGraph, a: str, a_port: str, b: str, b_port: str, speed_g) -> None:
    if b < a:
        a, a_port, b, b_port = b, b_port, a, a_port
    g.add_edge(a, b, a_port=a_port, b_port=b_port, speed_g=speed_g)


def _ref_port(sw, ep: Endpoint) -> tuple[str, int]:
    """(SONiC name, speed Gb/s) of endpoint `ep` on mir switch `sw`."""
    from mirswitch import devicegen
    from mirswitch.env.platforms import PLATFORMS
    pd = PLATFORMS[sw.hardware.platform].ports[ep.port]
    name, _lanes, speed_g = devicegen.split(pd, sw.mode(ep.port))[ep.sub or 0]
    return name, int(speed_g)


def reference_graph(topo: Topology) -> nx.MultiGraph:
    """The production graph of a topology with hardware blocks (see module doc)."""
    g = nx.MultiGraph()
    by_name = {s.name: s for s in topo.switches}
    for s in topo.switches:
        if s.hardware is None:
            raise ValueError(f"switch {s.name}: the reference topology needs a hardware block")
        g.add_node(s.name, mac=s.hardware.base_mac.lower())
    for link in topo.links:
        if link.a.node in by_name and link.b.node in by_name:
            ap, sa = _ref_port(by_name[link.a.node], link.a)
            bp, sb = _ref_port(by_name[link.b.node], link.b)
            _add_edge(g, link.a.node, ap, link.b.node, bp, sa if sa == sb else f"{sa}/{sb}")
    return g


def edge_rows(g: nx.MultiGraph) -> list[tuple]:
    """Sorted (a, a_port, b, b_port, speed_g) with a the endpoint whose name sorts first (the
    orientation a_port/b_port were stored in; networkx may yield the edge either way)."""
    return sorted(((min(u, v), d["a_port"], max(u, v), d["b_port"], d["speed_g"])
                   for u, v, d in g.edges(data=True)), key=str)


def graph_json(g: nx.MultiGraph) -> dict:
    return {"nodes": [{"name": n, "mac": d.get("mac")} for n, d in sorted(g.nodes(data=True))],
            "edges": [dict(zip(("a", "a_port", "b", "b_port", "speed_g"), r)) for r in edge_rows(g)]}


def graph_from_json(d: dict) -> nx.MultiGraph:
    g = nx.MultiGraph()
    for n in d["nodes"]:
        g.add_node(n["name"], mac=n["mac"])
    for e in d["edges"]:
        _add_edge(g, e["a"], e["a_port"], e["b"], e["b_port"], e["speed_g"])
    return g


# ---------------------------------------------------------------- parsing switch output
def parse_ip_interfaces(text: str) -> dict[str, str]:
    """{interface: IPv4 address} from SONiC `show ip interfaces` (first address per row;
    continuation rows with an empty interface column are skipped)."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^(\S+)\s+(?:\S+\s+)?(\d+\.\d+\.\d+\.\d+)/\d+\s", line + " ")
        if m and m.group(1) not in out:
            out[m.group(1)] = m.group(2)
    return out


def parse_arp(text: str) -> list[tuple[str, str, str]]:
    """[(ip, mac, iface)] from SONiC `show arp`."""
    out = []
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 3 and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", f[0]) and _MAC.match(f[1].lower()):
            out.append((f[0], f[1].lower(), f[2]))
    return out


def parse_port_speeds(text: str) -> dict[str, int]:
    """{port: speed Gb/s} from `sonic-cfggen -d --var-json PORT` (speed in Mb/s)."""
    data = json.loads(text) if text.strip() else {}
    return {p: int(v["speed"]) // 1000 for p, v in data.items()
            if isinstance(v, dict) and str(v.get("speed", "")).isdigit()}


def build_observed(views: dict[str, dict]) -> tuple[nx.MultiGraph, list[dict]]:
    """The observed graph from per-switch views {switch: {"system_mac", "ip_interfaces"
    (show ip interfaces text), "arp" (show arp text), "port" (PORT json text)}}.
    Returns (graph, unmatched neighbors)."""
    g = nx.MultiGraph()
    ips, speeds, by_mac = {}, {}, {}
    for s, v in views.items():
        mac = v["system_mac"].strip().lower()
        g.add_node(s, mac=mac)
        by_mac.setdefault(mac, s)
        ips[s] = parse_ip_interfaces(v["ip_interfaces"])
        speeds[s] = parse_port_speeds(v["port"])
    seen: dict[frozenset, tuple] = {}
    unmatched: list[dict] = []
    for s, v in views.items():
        for ip, mac, iface in parse_arp(v["arp"]):
            peer = by_mac.get(mac)
            peer_port = next((i for i, a in ips.get(peer, {}).items() if a == ip), None)
            if peer is None or peer_port is None or peer == s:
                unmatched.append({"switch": s, "iface": iface, "ip": ip, "mac": mac,
                                  "why": "mac is no switch's system MAC" if peer is None else
                                  "peer holds no such IP" if peer_port is None else "own MAC"})
                continue
            key = frozenset({(s, iface), (peer, peer_port)})
            if key not in seen:
                sa, sb = speeds[s].get(iface), speeds[peer].get(peer_port)
                seen[key] = (s, iface, peer, peer_port, sa if sa == sb else f"{sa}/{sb}")
    for s, i, p, pp, sp in seen.values():
        _add_edge(g, s, i, p, pp, sp)
    return g, unmatched


# ---------------------------------------------------------------- GED
def edge_key(d: dict, attrs) -> tuple:
    """What edge_match compares: the edge's ports as an unordered pair (a_port/b_port follow
    the switch names' sort order, which a GED node mapping can flip), plus the other attrs."""
    ports = tuple(sorted(str(d.get(k)) for k in attrs if k in ("a_port", "b_port")))
    return ports, tuple(d.get(k) for k in attrs if k not in ("a_port", "b_port"))


def ged(gp: nx.MultiGraph, ge: nx.MultiGraph, *, timeout: float = GED_TIMEOUT_S,
        match_mac: bool = True, edge_attrs=EDGE_ATTRS) -> dict:
    """{"ged", "timeout_s", "timeout_hit", "seconds"}: networkx graph_edit_distance with nodes
    matched on `mac` (if match_mac) and edges on `edge_attrs`. networkx stops after `timeout`
    and returns the best distance found so far; timeout_hit says whether that happened."""
    nm = (lambda a, b: a.get("mac") == b.get("mac")) if match_mac else None
    attrs = tuple(edge_attrs)
    em = (lambda a, b: edge_key(a, attrs) == edge_key(b, attrs)) if attrs else None
    t0 = time.perf_counter()
    d = nx.graph_edit_distance(gp, ge, node_match=nm, edge_match=em, timeout=timeout)
    secs = time.perf_counter() - t0
    return {"ged": None if d is None else int(d), "timeout_s": timeout,
            "timeout_hit": secs >= timeout, "seconds": round(secs, 3)}


def named_distance(gp: nx.MultiGraph, ge: nx.MultiGraph, *, match_mac: bool = False,
                   edge_attrs=EDGE_ATTRS) -> int:
    """The edit cost when switch i of one graph is switch i of the other (mapped by name, the
    identity the lab knows), not the minimum over all mappings as in GED: one per node only in
    one graph or (match_mac) with a different mac; per switch pair, one per edge that cannot be
    paired with an equal edge (max(|P|, |E|) - equal pairs)."""
    cost = len(set(gp) ^ set(ge))
    if match_mac:
        cost += sum(gp.nodes[n].get("mac") != ge.nodes[n].get("mac") for n in set(gp) & set(ge))
    attrs = tuple(edge_attrs)

    def by_pair(g):
        out: dict[tuple, list] = {}
        for a, ap, b, bp, sp in edge_rows(g):
            row = {"a_port": ap, "b_port": bp, "speed_g": sp}
            out.setdefault((a, b), []).append(tuple(row[k] for k in attrs))
        return out
    p, e = by_pair(gp), by_pair(ge)
    for pair in set(p) | set(e):
        lp, le = p.get(pair, []), list(e.get(pair, []))
        same = 0
        for x in lp:
            if x in le:
                le.remove(x)
                same += 1
        cost += max(len(lp), len(e.get(pair, []))) - same
    return cost


def norm(gp: nx.MultiGraph, ge: nx.MultiGraph) -> int:
    return max(gp.number_of_nodes() + gp.number_of_edges(), ge.number_of_nodes() + ge.number_of_edges())


def similarity(gp: nx.MultiGraph, ge: nx.MultiGraph, *, timeout: float = GED_TIMEOUT_S) -> float:
    """1 - GED / max(|Vp|+|Ep|, |Ve|+|Ee|), all attributes matched."""
    return 1 - ged(gp, ge, timeout=timeout)["ged"] / norm(gp, ge)


def compare(gp: nx.MultiGraph, ge: nx.MultiGraph, timeout: float = GED_TIMEOUT_S) -> dict:
    """The summary's comparison: the main similarity/GED (all attributes), the bare shape
    ("structure": GED with no attributes), and "by_name": the cost of each kind of difference
    with switches mapped by name (named_distance), which GED's free relabelling can hide."""
    n = norm(gp, ge)
    full = ged(gp, ge, timeout=timeout)
    shape = ged(gp, ge, timeout=timeout, match_mac=False, edge_attrs=())
    shape["similarity"] = None if shape["ged"] is None else round(1 - shape["ged"] / n, 4)
    named = {"mac": named_distance(gp, ge, match_mac=True, edge_attrs=()),
             "ports": named_distance(gp, ge, edge_attrs=("a_port", "b_port")),
             "speed": named_distance(gp, ge, edge_attrs=("speed_g",)),
             "all": named_distance(gp, ge, match_mac=True)}
    return {"similarity": None if full["ged"] is None else round(1 - full["ged"] / n, 4),
            "ged": full["ged"], "timeout_s": timeout, "timeout_hit": full["timeout_hit"],
            "ged_seconds": full["seconds"], "norm": n,
            "vp": gp.number_of_nodes(), "ep": gp.number_of_edges(),
            "ve": ge.number_of_nodes(), "ee": ge.number_of_edges(),
            "structure": shape, "by_name": named}


# ---------------------------------------------------------------- traditional variants
def traditional_topology(raw: dict, seed: int = MAC_SEED, *,
                         drop_subports: bool = False) -> tuple[dict, dict]:
    """(topology dict, {switch: mac}) of a traditional emulation of `raw` (a production
    topology with hardware blocks and breakout): no hardware, no breakout, and a random locally
    administered unicast MAC per switch drawn from `seed` (distinct). Split links:
    - drop_subports=False ("recabled"): each on its own unsplit port; subport 0 keeps the port,
      the others take the lowest unused port;
    - drop_subports=True ("dropped", the paper's Fig. 11 case): one link per port; subport 0
      keeps the port and links on subports >= 1 are left out. Ports are then renumbered so
      each node's stay contiguous from 0, as mlab requires."""
    rng = random.Random(seed)
    out = {k: v for k, v in raw.items() if k not in ("switches", "links")}
    macs: dict[str, str] = {}
    switches = []
    for s in raw["switches"]:
        mac = "02:" + ":".join(f"{rng.randrange(256):02x}" for _ in range(5))
        while mac in macs.values():  # a duplicate would merge two switches in build_observed
            mac = "02:" + ":".join(f"{rng.randrange(256):02x}" for _ in range(5))
        macs[s["name"]] = mac
        switches.append({**{k: v for k, v in s.items() if k not in ("hardware", "breakout")},
                         "mac": mac})
    names = {s["name"] for s in raw["switches"]}

    def parse(ep: str) -> tuple[str, int, int | None]:
        node, _, rest = ep.partition(":")
        port, _, sub = rest.partition("/")
        return node, int(port), (int(sub) if sub else None)

    def on_extra_subport(link) -> bool:
        return any((parse(link[k])[2] or 0) >= 1 for k in ("a", "b"))

    links = [l for l in raw["links"] if not (drop_subports and on_extra_subport(l))]
    eps = [parse(link[k]) for link in links for k in ("a", "b")]
    used = {n: {p for nn, p, _ in eps if nn == n} for n in names}
    moved: dict[tuple, int] = {}
    for node, port, sub in sorted(e for e in eps if e[2] not in (None, 0)):
        free = next(p for p in itertools.count() if p not in used[node])
        used[node].add(free)
        moved[(node, port, sub)] = free

    # mlab wants each node's ports contiguous from 0: after dropping, renumber the remaining
    # ports in order (a leaf left with only its host port 2 gets port 0; a no-op otherwise)
    final = {n: sorted({moved.get((nn, p, s), p) for nn, p, s in eps if nn == n})
             for n in {e[0] for e in eps}}

    def new(ep: str) -> str:
        node, port, sub = parse(ep)
        return f"{node}:{final[node].index(moved.get((node, port, sub), port))}"

    out["switches"] = switches
    out["links"] = [{**link, "a": new(link["a"]), "b": new(link["b"])} for link in links]
    return out, macs


# ---------------------------------------------------------------- reading the switches
def switch_view(container: str) -> dict:
    """The raw outputs build_observed needs, from one running switch."""
    def sh(cmd: str) -> str:
        return common.docker("exec", container, "sh", "-c", cmd, check=False)
    return {"system_mac": sh("sonic-cfggen -d -v DEVICE_METADATA.localhost.mac"),
            "ip_interfaces": sh("show ip interfaces"),
            "arp": sh("show arp"),
            "port": sh("sonic-cfggen -d --var-json PORT")}


def observed_graph(topo: Topology, platform: str, views: dict | None = None) -> nx.MultiGraph:
    """The graph read from the running switches of `topo` on `platform` (see module doc).
    `views`, if given, receives the raw per-switch outputs."""
    v = {s.name: switch_view(cli.cname(topo, platform, s.name)) for s in topo.switches}
    if views is not None:
        views.update(v)
    return build_observed(v)[0]


def wait_neighbors(topo: Topology, platform: str, timeout: float = 120) -> tuple[float | None, dict]:
    """Seconds until every switch's ARP table holds a resolved entry for every peer address of
    its switch-to-switch links ({} problems), or (None, {switch: missing IPs}) on timeout."""
    sw = {s.name for s in topo.switches}
    want: dict[str, set[str]] = {s: set() for s in sw}
    for link in topo.links:
        if link.a.node in sw and link.b.node in sw:
            net = ipaddress.ip_network(link.subnet)  # /31: a gets net[0], b net[1] (configgen)
            a_ip, b_ip = str(net[0]), str(net[1])
            want[link.a.node].add(b_ip)
            want[link.b.node].add(a_ip)
    t0 = time.monotonic()
    while True:
        missing = {}
        for s, ips in want.items():
            text = common.docker("exec", cli.cname(topo, platform, s), "sh", "-c", "show arp",
                                 check=False)
            got = {ip for ip, _, _ in parse_arp(text)}
            if ips - got:
                missing[s] = sorted(ips - got)
        if not missing:
            return time.monotonic() - t0, {}
        if time.monotonic() - t0 > timeout:
            return None, missing
        time.sleep(3)


# ---------------------------------------------------------------- run
def _write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _observe(raw_topo: dict, platform: str, poll, out: Path) -> tuple[nx.MultiGraph, dict]:
    """Deploy `raw_topo` (saved as out/topology.yml), wait for BGP and ARP, read the observed
    graph (out/switch-views.json, out/graph-observed.json), destroy. Returns (graph, info)."""
    out.mkdir(exist_ok=True)
    tfile = out / "topology.yml"
    tfile.write_text(yaml.safe_dump(raw_topo, sort_keys=False), encoding="utf-8")
    topo = load_topology(str(tfile))
    info: dict = {}
    try:
        info["deploy"] = common.deploy(topo, platform, poll)
        bgp_s, bgp_bad = common.wait_bgp(topo, platform, timeout=BGP_TIMEOUT_S)
        info["bgp_up_s"] = None if bgp_s is None else round(bgp_s, 1)
        if bgp_bad:
            info["bgp_unready"] = bgp_bad
        nb_s, nb_bad = wait_neighbors(topo, platform)
        info["neighbors_s"] = None if nb_s is None else round(nb_s, 1)
        if nb_bad:
            info["neighbors_missing"] = nb_bad
        views: dict = {}
        ge = observed_graph(topo, platform, views)
        _write_json(out / "switch-views.json", views)
        info["unmatched"] = build_observed(views)[1]
    finally:
        cli.destroy(topo, platform)
    _write_json(out / "graph-observed.json", graph_json(ge))
    return ge, info


def _problems(info: dict, cmp: dict) -> bool:
    """True when a measurement is incomplete: a GED stopped at its timeout, BGP never came up
    everywhere, or neighbors stayed unresolved (the observed graph may then lack edges)."""
    return bool(cmp["timeout_hit"] or cmp["structure"]["timeout_hit"]
                or info.get("bgp_unready") or info.get("neighbors_missing"))


def _paper(cmp: dict, variant: str) -> dict:
    s = cmp["structure"]
    return {"variant": variant, "measure": "structure (GED with no attributes)",
            "similarity": s["similarity"], "ged": s["ged"], "timeout_hit": s["timeout_hit"],
            "vp": cmp["vp"], "ep": cmp["ep"], "ve": cmp["ve"], "ee": cmp["ee"]}


def _measure(raw: dict, ref: Topology, platform: str, quick: bool, poll, out: Path,
             summary: dict) -> None:
    timeout = QUICK_GED_TIMEOUT_S if quick else GED_TIMEOUT_S
    gp = reference_graph(ref)
    _write_json(out / "graph-reference.json", graph_json(gp))
    summary["graphs"] = {"reference": "graph-reference.json", "observed": "graph-observed.json"}
    if uses_hardware(platform):
        summary["variant"] = "production"
        ge, info = _observe(raw, platform, poll, out)
        summary.update(info)
        summary.update(compare(gp, ge, timeout))
        summary["paper_comparable"] = _paper(summary, "production")
        bad = _problems(info, summary)
    else:
        recabled, macs = traditional_topology(raw, MAC_SEED)
        summary.update(variant="traditional (recabled)", mac_seed=MAC_SEED, random_macs=macs)
        ge, info = _observe(recabled, platform, poll, out)
        summary.update(info)
        summary.update(compare(gp, ge, timeout))
        dropped, _ = traditional_topology(raw, MAC_SEED, drop_subports=True)
        gd, dinfo = _observe(dropped, platform, poll, out / "dropped")
        dcmp = compare(gp, gd, timeout)
        summary["dropped"] = {"dir": "dropped", **dinfo, **dcmp,
                              "graphs": {"observed": "dropped/graph-observed.json"}}
        summary["paper_comparable"] = _paper(dcmp, "traditional (dropped)")
        bad = _problems(info, summary) or _problems(dinfo, dcmp)
    summary["status"] = "partial" if bad else "ok"


def run(platform: str, topo_path: str | None, quick: bool,
        poll_sleep_usec=common.DEFAULT_POLL, results_root: Path | None = None) -> Path:
    """Run E4 into docs/results/e4_ged/<platform>/<stamp>/: the deployed topology
    (topology.yml), raw switch outputs (switch-views.json), both graphs, summary.json last.
    On vs/vpp the "dropped" deployment goes to dropped/ beside them (see module doc)."""
    common.require_clean_lab()
    poll = common.poll_sleep_for(platform, poll_sleep_usec)
    src = topo_path or TOPO
    out = common.new_run_dir("e4_ged", platform, root=results_root)
    summary: dict = {"reference": common.rel_path(Path(src)), "status": "error"}
    summary.update(common.platform_fields(platform, poll))
    try:
        ref = load_topology(src)
        summary["topo"] = ref.name
        raw = yaml.safe_load(Path(src).read_text(encoding="utf-8"))
        _measure(raw, ref, platform, quick, poll, out, summary)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - recorded (incl. a RAM refusal)
        summary["status"] = "error"
        summary["error"] = f"{type(e).__name__}: {e}"
    status = summary.pop("status")
    common.write_summary(out, summary, status=status, quick=quick)
    return out
