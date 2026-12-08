import pytest

from mirswitch.exp import e7_util as e7
from mirswitch.hwmodel import ecmp
from mlab import exp
from mlab.topo import load_topology

ALPHA = "x86_64-mirlab_alpha32-r0"
H1, H2 = "192.168.11.10", "192.168.12.10"
MEMBERS = {"leaf1": {"10.0.0.0": "spine1", "10.0.0.4": "spine2"},
           "leaf2": {"10.0.0.2": "spine1", "10.0.0.6": "spine2"}}
PSETS = {"leaf1": ALPHA, "leaf2": ALPHA}
LINKS = ["leaf1-spine1", "leaf1-spine2", "leaf2-spine1", "leaf2-spine2"]


def _fab(name="fabric.yml"):
    return load_topology(str(e7.common.REPO_ROOT / "lab" / "topo" / name))


def test_deviation_zero_when_equal():
    p = {"a": 25.0, "b": 25.0, "c": 30.0, "d": 20.0}
    assert e7.deviation(p, dict(p)) == 0.0


def test_deviation_known():
    assert e7.deviation({"a": 50, "b": 50}, {"a": 60, "b": 40}) == pytest.approx(10.0)


def test_deviation_needs_same_links():
    with pytest.raises(ValueError):
        e7.deviation({"a": 50, "b": 50}, {"a": 100})


def test_zipf_sizes_bounded_deterministic_heavy_tailed():
    import random
    a = e7.zipf_sizes(2000, random.Random(1))
    assert a == e7.zipf_sizes(2000, random.Random(1))
    assert min(a) >= e7.MIN_PKTS and max(a) <= e7.MAX_PKTS
    # P(x) ~ x^-1.2 on [200, 20000]: analytic median ~1196 packets, long tail to 20000
    assert 1050 < sorted(a)[len(a) // 2] < 1350 and max(a) > 10000


def test_replays_deterministic_quick_is_prefix():
    topo = _fab()
    full, quick = e7.replays(topo, e7.F), e7.replays(topo, e7.QUICK_F)
    assert full == e7.replays(topo, e7.F) and len(full) == 80 and len(quick) == 8
    fwd = [r for r in full if r.src_host == "h1"]
    back = [r for r in full if r.src_host == "h2"]
    assert len(fwd) == len(back) == 40
    assert quick == fwd[:4] + back[:4]
    assert all(r.src_leaf == "leaf1" and r.dst_leaf == "leaf2" and r.flow.src_ip == H1
               and r.flow.dst_ip == H2 and r.flow.proto == 17 for r in fwd)
    assert all(r.src_leaf == "leaf2" and r.dst_leaf == "leaf1" and r.flow.src_ip == H2
               for r in back)
    assert all(e7.MIN_PKTS <= r.pkts <= e7.MAX_PKTS for r in full)
    assert len({(r.flow.src_port, r.flow.dst_port) for r in full}) == 80


def test_predicted_shares_follow_the_hash():
    f = ecmp.Flow(H1, H2, 17, 40000, 5000)
    g = ecmp.Flow(H2, H1, 17, 40001, 5001)
    rs = [e7.Replay("h1", "h2", "leaf1", "leaf2", f, 300),
          e7.Replay("h2", "h1", "leaf2", "leaf1", g, 100)]
    sp_f = MEMBERS["leaf1"][ecmp.select(ALPHA, f, list(MEMBERS["leaf1"]))]
    sp_g = MEMBERS["leaf2"][ecmp.select(ALPHA, g, list(MEMBERS["leaf2"]))]
    want = dict.fromkeys(LINKS, 0.0)
    for sp, n in ((sp_f, 300), (sp_g, 100)):  # a flow crosses both links of its spine
        want[f"leaf1-{sp}"] += n
        want[f"leaf2-{sp}"] += n
    tot = sum(want.values())
    want = {k: 100 * v / tot for k, v in want.items()}
    got = e7.predicted_shares(rs, PSETS, MEMBERS)
    assert sorted(got) == LINKS
    assert got == pytest.approx(want)
    assert sum(got.values()) == pytest.approx(100.0)


def test_measured_shares_sum_counter_deltas_per_link():
    before = {"a": {"leaf1:Ethernet0": 100, "spine1:Ethernet0": 50},
              "b": {"leaf1:Ethernet4": 10, "spine2:Ethernet0": 0}}
    after = {"a": {"leaf1:Ethernet0": 400, "spine1:Ethernet0": 350},
             "b": {"leaf1:Ethernet4": 110, "spine2:Ethernet0": 300}}
    assert e7.measured_shares(before, after) == pytest.approx({"a": 60.0, "b": 40.0})
    with pytest.raises(ValueError):
        e7.measured_shares(before, before)  # no traffic


def test_fabric_links_names_ports_per_platform():
    vs = e7.fabric_links(_fab(), "vs")
    assert sorted(vs) == LINKS
    assert vs["leaf1-spine2"] == {"leaf": ("leaf1", "Ethernet4"), "spine": ("spine2", "Ethernet0")}
    assert vs["leaf2-spine1"] == {"leaf": ("leaf2", "Ethernet0"), "spine": ("spine1", "Ethernet4")}
    vpp = e7.fabric_links(_fab(), "vpp")
    assert vpp["leaf1-spine2"] == {"leaf": ("leaf1", "Ethernet1"), "spine": ("spine2", "Ethernet0")}
    mir = e7.fabric_links(_fab("fabric-mir.yml"), "mir")
    assert sorted(mir) == LINKS


def test_spine_members():
    links = e7.fabric_links(_fab(), "vs")
    assert e7.spine_members({"10.0.0.0": "Ethernet0", "10.0.0.4": "Ethernet4"}, "leaf1",
                            links) == {"10.0.0.0": "spine1", "10.0.0.4": "spine2"}
    with pytest.raises(KeyError):
        e7.spine_members({"10.0.0.9": "Ethernet8"}, "leaf1", links)


def test_parse_octets():
    text = "Ethernet0 1234\nEthernet4 \nEthernet8 99\n"
    assert e7.parse_octets(text) == {"Ethernet0": 1234, "Ethernet4": None, "Ethernet8": 99}


def test_by_link():
    links = e7.fabric_links(_fab(), "vs")
    raw = {"leaf1": {"Ethernet0": 1, "Ethernet4": 2}, "leaf2": {"Ethernet0": 3, "Ethernet4": 4},
           "spine1": {"Ethernet0": 5, "Ethernet4": 6}, "spine2": {"Ethernet0": 7, "Ethernet4": 8}}
    got = e7.by_link(raw, links)
    assert got["leaf1-spine1"] == {"leaf1:Ethernet0": 1, "spine1:Ethernet0": 5}
    assert got["leaf2-spine2"] == {"leaf2:Ethernet4": 4, "spine2:Ethernet4": 8}


def test_even_split_baseline():
    pred = {"a": 40.0, "b": 10.0, "c": 40.0, "d": 10.0}
    assert e7.even_split_baseline(pred) == pytest.approx(15.0)


def test_registered():
    assert exp.REGISTRY["e7"] is e7


def test_fig_e7_colours_order_and_baseline():
    def run(p, sd):
        return {"platform": p, "std_dev_pp": sd, "even_split_baseline_pp": 12.5,
                "links": {k: {"pred": 25.0, "meas": 25.0 + (sd if i % 2 else -sd)}
                          for i, k in enumerate(LINKS)},
                "_path": f"docs/results/e7_util/{p}/x/summary.json"}
    fig = e7.fig_e7([run("mir", 0.3), run("vs", 20.0), run("vpp", 9.0)])
    ax = fig.axes[0]
    assert [t.get_text() for t in ax.get_xticklabels()] == ["vs", "vpp", "mir"]
    from matplotlib.colors import to_hex
    assert [to_hex(b.get_facecolor()) for b in ax.patches] == [
        e7.COLORS["vs"], e7.COLORS["vpp"], e7.COLORS["mir"]]
    assert [round(b.get_height(), 1) for b in ax.patches] == [20.0, 9.0, 0.3]
    assert [round(l.get_ydata()[0], 1) for l in ax.lines] == [12.5]
    assert "even split" in ax.get_legend().get_texts()[0].get_text()


@pytest.mark.parametrize("mod", ["mirswitch.exp.e5_paths", "mirswitch.exp.e7_util",
                                 "mlab.exp"])
def test_imports_in_any_order(mod):
    import subprocess
    import sys
    subprocess.run([sys.executable, "-c", f"import {mod}"], check=True,
                   cwd=e7.common.REPO_ROOT)


def test_colours_match_e5():
    from mirswitch.exp import e5_paths
    assert e7.COLORS == e5_paths.COLORS and e7.PLATFORM_ORDER == e5_paths.PLATFORM_ORDER


def test_random_hash_reference():
    f = ecmp.Flow(H1, H2, 17, 40000, 5000)
    rs = [e7.Replay("h1", "h2", "leaf1", "leaf2", f, 100)] * 2
    pred = {"leaf1-spine1": 25.0, "leaf1-spine2": 25.0, "leaf2-spine1": 25.0,
            "leaf2-spine2": 25.0}
    ref = e7.random_hash_reference(rs, MEMBERS, pred, trials=400, seed=1)
    assert ref == e7.random_hash_reference(rs, MEMBERS, pred, trials=400, seed=1)
    # 2 equal flows: same spine (dev 25 pp) or split (dev 0), each about half the time
    assert ref["p10"] == 0.0 and ref["p90"] == pytest.approx(25.0)
    one = {"leaf1": {"10.0.0.0": "spine1"}, "leaf2": {"10.0.0.2": "spine1"}}
    p1 = {"leaf1-spine1": 50.0, "leaf2-spine1": 50.0}
    assert e7.random_hash_reference(rs, one, p1, trials=10)["median"] == 0.0


def test_load_replays_roundtrip(tmp_path):
    import json
    from dataclasses import asdict
    rs = e7.replays(_fab(), 2)
    (tmp_path / "flows.json").write_text(json.dumps([asdict(r) for r in rs]))
    assert e7.load_replays(tmp_path / "flows.json") == rs


def test_fig_e7_random_band():
    run = {"platform": "vpp", "std_dev_pp": 3.0, "even_split_baseline_pp": 4.4,
           "links": {k: {"pred": 25.0, "meas": 25.0} for k in LINKS},
           "_path": "docs/results/e7_util/vpp/x/summary.json"}
    ax = e7.fig_e7([run], {"median": 6.0, "p10": 2.0, "p90": 12.0}).axes[0]
    texts = [t.get_text() for t in ax.get_legend().get_texts()]
    assert any("random per-flow hash, simulated" in t for t in texts)
