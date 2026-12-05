import json
from pathlib import Path

import pytest
import yaml

nx = pytest.importorskip("networkx")

from mlab.exp import e4_ged  # noqa: E402
from mlab.topo import load_topology  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "e4"
PROD = Path(__file__).resolve().parents[2] / "lab" / "topo" / "production-ref.yml"


def _g(edges, macs=None):
    g = nx.MultiGraph()
    for n in ("s1", "s2", "l1", "l2"):
        g.add_node(n, mac=(macs or {}).get(n, f"m-{n}"))
    for a, ap, b, bp in edges:
        e4_ged._add_edge(g, a, ap, b, bp, 100)
    return g


EDGES = [("s1", "Ethernet0", "l1", "Ethernet0"), ("s1", "Ethernet4", "l2", "Ethernet0"),
         ("s2", "Ethernet0", "l1", "Ethernet4"), ("s2", "Ethernet4", "l2", "Ethernet4")]


def test_identical_graphs_similarity_1():
    assert e4_ged.similarity(_g(EDGES), _g(EDGES)) == 1.0


def test_port_mismatch_lowers_similarity():
    moved = [EDGES[0], ("s1", "Ethernet8", "l2", "Ethernet0"), *EDGES[2:]]
    gp, ge = _g(EDGES), _g(moved)
    # hand-computed: one edge substitution (its a_port differs); norm = 4 nodes + 4 edges
    r = e4_ged.ged(gp, ge, timeout=30)
    assert r["ged"] == 1 and r["timeout_hit"] is False
    assert e4_ged.similarity(gp, ge) == pytest.approx(1 - 1 / 8)


def test_mac_mismatch_counts():
    ge = _g(EDGES, {"s1": "02:00:00:00:00:01", "l2": "02:00:00:00:00:02"})
    assert e4_ged.ged(_g(EDGES), ge, timeout=30)["ged"] == 2
    assert e4_ged.similarity(_g(EDGES), ge) == pytest.approx(1 - 2 / 8)
    # ignoring MACs, the graphs are equal
    assert e4_ged.ged(_g(EDGES), ge, timeout=30, match_mac=False)["ged"] == 0


def test_missing_edge_counts_and_norm_takes_larger_graph():
    gp, ge = _g(EDGES), _g(EDGES[:3])
    assert e4_ged.ged(gp, ge, timeout=30)["ged"] == 1
    assert e4_ged.norm(gp, ge) == 8
    assert e4_ged.similarity(gp, ge) == pytest.approx(7 / 8)


def test_edge_orientation_does_not_matter():
    flipped = [(b, bp, a, ap) for a, ap, b, bp in EDGES]
    assert e4_ged.similarity(_g(EDGES), _g(flipped)) == 1.0


def test_compare_reports_brief_fields():
    moved = [EDGES[0], ("s1", "Ethernet8", "l2", "Ethernet0"), *EDGES[2:]]
    r = e4_ged.compare(_g(EDGES), _g(moved), timeout=30)
    assert {k: r[k] for k in ("ged", "timeout_hit", "vp", "ep", "ve", "ee", "norm")} == \
        {"ged": 1, "timeout_hit": False, "vp": 4, "ep": 4, "ve": 4, "ee": 4, "norm": 8}
    assert r["similarity"] == pytest.approx(0.875)
    assert r["structure"]["ged"] == 0
    assert r["by_name"] == {"mac": 0, "ports": 1, "speed": 0, "all": 1}


def test_named_distance_sees_port_swap_that_ged_relabels_away():
    # both spines move leaf2's link to Ethernet8 and leaf3's to Ethernet4 (the traditional
    # variant's layout). Without MACs, GED relabels leaf2<->leaf3 and finds no difference;
    # with switches mapped by name it is 4 edge substitutions.
    gp = e4_ged.reference_graph(load_topology(str(PROD)))
    d = e4_ged.graph_json(gp)
    swap = {"Ethernet4": "Ethernet8", "Ethernet8": "Ethernet4"}
    for e in d["edges"]:
        e["b_port"] = swap.get(e["b_port"], e["b_port"])  # b is the spine (names sort l < s)
    ge = e4_ged.graph_from_json(d)
    ports = ("a_port", "b_port")
    assert e4_ged.ged(gp, ge, timeout=60, match_mac=False, edge_attrs=ports)["ged"] == 0
    assert e4_ged.named_distance(gp, ge, edge_attrs=ports) == 4
    r = e4_ged.compare(gp, ge, timeout=60)
    assert r["by_name"] == {"mac": 0, "ports": 4, "speed": 0, "all": 4}
    # with the MACs matched, relabelling the two leaves costs 2 node substitutions < 4
    assert r["ged"] == 2


def test_named_distance_missing_and_extra():
    gp = _g(EDGES)
    ge = _g(EDGES[:3] + [("s2", "Ethernet4", "l2", "Ethernet4"), ("s2", "Ethernet8", "l2", "Ethernet8")],
            {"l1": "x"})
    ge.add_node("x9", mac="y")
    # extra node 1 + mac 1 + extra parallel edge 1
    assert e4_ged.named_distance(gp, ge, match_mac=True) == 3


def test_reference_graph_production_ref():
    g = e4_ged.reference_graph(load_topology(str(PROD)))
    assert g.number_of_nodes() == 6 and g.number_of_edges() == 8
    assert g.nodes["spine1"]["mac"] == "52:54:00:bb:00:01"
    edges = set(e4_ged.edge_rows(g))
    # spine port 0 split 2x100G: Ethernet0 (sub 0) and Ethernet4 (sub 1); port 1: 8 and 12
    assert ("leaf1", "Ethernet0", "spine1", "Ethernet0", 100) in edges
    assert ("leaf2", "Ethernet0", "spine1", "Ethernet4", 100) in edges
    assert ("leaf4", "Ethernet4", "spine2", "Ethernet12", 100) in edges


def test_graph_json_round_trip():
    g = e4_ged.reference_graph(load_topology(str(PROD)))
    assert e4_ged.similarity(g, e4_ged.graph_from_json(json.loads(json.dumps(e4_ged.graph_json(g))))) == 1.0


def test_traditional_topology_moves_subports_and_drops_hardware(tmp_path):
    raw = yaml.safe_load(PROD.read_text())
    t, macs = e4_ged.traditional_topology(raw, seed=7)
    assert t == e4_ged.traditional_topology(raw, seed=7)[0]  # seeded
    for s in t["switches"]:
        assert "hardware" not in s and "breakout" not in s
        assert s["mac"] == macs[s["name"]] and s["mac"].startswith("02:")
    links = {(l["a"], l["b"]) for l in t["links"]}
    # subport 0 keeps its port; subport 1 takes the lowest free port (2, then 3)
    assert ("spine1:0", "leaf1:0") in links and ("spine1:2", "leaf2:0") in links
    assert ("spine1:1", "leaf3:0") in links and ("spine1:3", "leaf4:0") in links
    f = tmp_path / "t.yml"
    f.write_text(yaml.safe_dump(t))
    topo = load_topology(str(f))  # a valid topology for vs/vpp
    assert all(s.hardware is None and s.mac for s in topo.switches)


# ---- fixtures/e4/<switch>/: stdout of the four switch_view commands, captured on a real mir
# deploy of production-ref.yml (git 5ece412, 2026-12-03); leaf1 after h1 pinged its gateway
def _views():
    views = {}
    for d in sorted(p for p in FIX.iterdir() if p.is_dir()):
        views[d.name] = {k: (d / f"{k}.txt").read_text() for k in
                         ("system_mac", "ip_interfaces", "arp", "port")}
    return views


def test_parse_fixtures():
    v = _views()["spine1"]
    ips = e4_ged.parse_ip_interfaces(v["ip_interfaces"])
    assert ips["Ethernet0"] == "10.1.0.0" and ips["Ethernet12"] == "10.1.0.6"
    arp = e4_ged.parse_arp(v["arp"])
    assert ("10.1.0.1", "52:54:00:bb:01:01", "Ethernet0") in arp
    assert e4_ged.parse_port_speeds(v["port"])["Ethernet4"] == 100


def test_observed_graph_from_fixtures():
    g, unmatched = e4_ged.build_observed(_views())
    ref = e4_ged.reference_graph(load_topology(str(PROD)))
    assert g.number_of_nodes() == 6 and g.number_of_edges() == 8
    assert e4_ged.edge_rows(g) == e4_ged.edge_rows(ref)
    assert all(g.nodes[n]["mac"] == ref.nodes[n]["mac"] for n in ref)
    # host neighbors are not switches
    assert [(u["switch"], u["ip"], u["why"]) for u in unmatched] == \
        [("leaf1", "192.168.21.10", "mac is no switch's system MAC")]
    assert e4_ged.similarity(ref, g) == 1.0


def test_observed_graph_unknown_mac_drops_edge():
    views = _views()
    views["leaf1"]["system_mac"] = "02:00:00:00:00:99\n"
    g, unmatched = e4_ged.build_observed(views)
    # both leaf1 links are still seen from leaf1's side (its neighbors are known spines);
    # the spines' entries for leaf1 no longer match a switch
    assert g.number_of_edges() == 8
    assert sum(u["mac"] == "52:54:00:bb:01:01" for u in unmatched) == 2


def test_traditional_dropped_keeps_one_link_per_port(tmp_path):
    raw = yaml.safe_load(PROD.read_text())
    t, macs = e4_ged.traditional_topology(raw, drop_subports=True)
    links = {(l["a"], l["b"]) for l in t["links"] if not l["b"].startswith("h")}
    # subport 0 keeps the port; the links of subports 1 (leaf2, leaf4) are gone
    assert links == {("spine1:0", "leaf1:0"), ("spine1:1", "leaf3:0"),
                     ("spine2:0", "leaf1:1"), ("spine2:1", "leaf3:1")}
    assert len(t["links"]) == 8 and len(set(macs.values())) == 6
    f = tmp_path / "d.yml"
    f.write_text(yaml.safe_dump(t))
    load_topology(str(f))
    # the same MACs as the recabled variant (one seed for both)
    assert macs == e4_ged.traditional_topology(raw)[1]


def test_dropped_variant_paper_similarity():
    # what the dropped deployment should read: 4 of 8 switch links gone -> 1 - 4/14
    gp = e4_ged.reference_graph(load_topology(str(PROD)))
    d = e4_ged.graph_json(gp)
    d["edges"] = [e for e in d["edges"] if e["a"] in ("leaf1", "leaf3")]
    r = e4_ged.compare(gp, e4_ged.graph_from_json(d), timeout=60)
    assert r["structure"]["ged"] == 4 and r["structure"]["similarity"] == pytest.approx(1 - 4 / 14, abs=1e-4)
    assert e4_ged._paper(r, "x")["similarity"] == r["structure"]["similarity"]


def test_edge_match_ignores_port_orientation():
    # same MACs, but the observed names sort the other way round, so a_port/b_port swap
    gp, ge = nx.MultiGraph(), nx.MultiGraph()
    gp.add_node("a", mac="m1"); gp.add_node("b", mac="m2")
    ge.add_node("z", mac="m1"); ge.add_node("b", mac="m2")
    e4_ged._add_edge(gp, "a", "Ethernet0", "b", "Ethernet4", 100)
    e4_ged._add_edge(ge, "z", "Ethernet0", "b", "Ethernet4", 100)
    assert e4_ged.ged(gp, ge, timeout=30)["ged"] == 0


@pytest.mark.parametrize("info,cmp_over,bad", [
    ({}, {}, False),
    ({"bgp_unready": {"leaf1": {}}}, {}, True),
    ({"neighbors_missing": {"leaf1": ["10.1.0.0"]}}, {}, True),
    ({}, {"timeout_hit": True}, True),
    ({}, {"structure": {"timeout_hit": True}}, True),
])
def test_problems_flags_partial(info, cmp_over, bad):
    cmp = {"timeout_hit": False, "structure": {"timeout_hit": False}, **cmp_over}
    assert e4_ged._problems(info, cmp) is bad


def test_wait_bgp_skips_switches_without_switch_links(monkeypatch, tmp_path):
    from mlab.exp import common
    t, _ = e4_ged.traditional_topology(yaml.safe_load(PROD.read_text()), drop_subports=True)
    f = tmp_path / "t.yml"
    f.write_text(yaml.safe_dump(t))
    topo = load_topology(str(f))
    asked = []
    monkeypatch.setattr(common, "bgp_summary", lambda c: asked.append(c) or {"error": "x"})
    monkeypatch.setattr(common.time, "sleep", lambda s: None)
    secs, bad = common.wait_bgp(topo, "vs", timeout=0)
    assert set(bad) == {"spine1", "spine2", "leaf1", "leaf3"}  # leaf2/leaf4: no switch links
    assert not any("leaf2" in c or "leaf4" in c for c in asked)
