import json

from mirswitch.exp import e5_paths as e5
from mirswitch.hwmodel import ecmp
from mlab import exp
from mlab.topo import load_topology

H1, H2 = "192.168.11.10", "192.168.12.10"


def test_attribution_ignores_small_deltas():
    assert e5.attribute({"e0": 100, "e1": 50}, {"e0": 103, "e1": 52}, 150) is None
    assert e5.attribute({"e0": 100, "e1": 50}, {"e0": 301, "e1": 54}, 150) == "e0"


def test_attribution_both_or_neither_is_none():
    assert e5.attribute({"e0": 0, "e1": 0}, {"e0": 200, "e1": 200}, 150) is None
    assert e5.attribute({"e0": 0, "e1": 0}, {"e0": 149, "e1": 0}, 150) is None
    assert e5.attribute({"e0": 0, "e1": 0}, {"e0": 0, "e1": 150}, 150) == "e1"


def test_flows_deterministic():
    a, b = e5.flows(200, H1, H2), e5.flows(200, H1, H2)
    assert a == b and len(a) == 200
    assert e5.flows(10, H1, H2) == a[:10]  # quick = the first 10 of the full run
    assert all(f.proto == 17 and f.src_ip == H1 and f.dst_ip == H2 for f in a)
    assert len({(f.src_port, f.dst_port) for f in a}) == 200


def test_parse_portstat_commas_and_na():
    text = json.dumps({"Ethernet0": {"TX_OK": "16,202"}, "Ethernet4": {"TX_OK": "N/A"}})
    assert e5.parse_portstat(text, ["Ethernet0", "Ethernet4", "Ethernet8"]) == {
        "Ethernet0": 16202, "Ethernet4": None, "Ethernet8": None}


def test_route_members():
    raw = {"192.168.12.0/24": [{"selected": True, "nexthops": [
        {"ip": "10.0.0.0", "interfaceName": "Ethernet0", "active": True, "fib": True},
        {"ip": "10.0.0.4", "interfaceName": "Ethernet1", "active": True, "fib": True},
        {"ip": "10.0.0.6", "interfaceName": "Ethernet2", "active": False, "fib": False}]}]}
    assert e5.route_members(raw, "192.168.12.0/24") == {"10.0.0.0": "Ethernet0",
                                                        "10.0.0.4": "Ethernet1"}
    assert e5.route_members({}, "192.168.12.0/24") == {}


def test_hash_platform_is_alpha32_everywhere():
    alpha = "x86_64-mirlab_alpha32-r0"
    fab = load_topology(str(e5.common.REPO_ROOT / "lab" / "topo" / "fabric.yml"))
    mir = load_topology(str(e5.common.REPO_ROOT / "lab" / "topo" / "fabric-mir.yml"))
    for plat, topo in (("vs", fab), ("vpp", fab)):
        p, src = e5.hash_platform(topo, plat)
        assert p == alpha and "production-ref.yml" in src
    p, src = e5.hash_platform(mir, "mir")
    assert p == alpha and "production-ref" not in src and src.endswith("leaf1 hardware.platform")
    assert p in ecmp.load_sets()


def test_summarize_rate_over_attributed():
    recs = [{"actual": "10.0.0.0", "consistent": True},
            {"actual": "10.0.0.4", "consistent": False},
            {"actual": "unattributed", "consistent": False},
            {"actual": "10.0.0.4", "consistent": True}]
    assert e5.summarize(recs, 4) == {"n": 4, "consistent": 2, "rate": 0.6667,
                                     "unattributed": 1, "idle_delta_max": 4}
    assert e5.summarize([], None)["rate"] is None


def test_registered():
    assert exp.REGISTRY["e5"] is e5


def test_fig_e5_colours_and_order():
    runs = [{"platform": p, "rate": r, "consistent": k, "n": 200, "unattributed": 0,
             "_path": f"docs/results/e5_paths/{p}/x/summary.json"}
            for p, r, k in (("mir", 1.0, 200), ("vs", 0.5, 100), ("vpp", 0.25, 50))]
    fig = e5.fig_e5(runs)
    ax = fig.axes[0]
    assert [t.get_text() for t in ax.get_xticklabels()] == ["vs", "vpp", "mir"]
    from matplotlib.colors import to_hex
    assert [to_hex(b.get_facecolor()) for b in ax.patches] == [
        e5.COLORS["vs"], e5.COLORS["vpp"], e5.COLORS["mir"]]
    assert [round(b.get_height(), 1) for b in ax.patches] == [50.0, 25.0, 100.0]


def test_unattributed_reason():
    assert e5.unattributed_reason({"e0": 3, "e1": 2}, 150) == "none_reached_threshold"
    assert e5.unattributed_reason({"e0": 200, "e1": 201}, 150) == "several_reached_threshold"


def test_split_note():
    run = {"per_spine": {"actual": {"10.0.0.4": 0, "10.0.0.0": 200}}}
    assert e5.split_note(run) == "all on one spine (200/0)"
    run = {"per_spine": {"actual": {"10.0.0.4": 98, "10.0.0.0": 102}}}
    assert e5.split_note(run) == "split 102/98"
    assert e5.split_note({}) == ""


def test_host_image_problem(monkeypatch):
    calls = []

    def fake(*args, check=True):
        calls.append(args)
        if args[0] == "image":
            return state["inspect"]
        return state["run"]
    monkeypatch.setattr(e5, "docker", fake)
    state = {"inspect": "[]", "run": ""}
    assert e5.host_image_problem() is None and len(calls) == 1  # missing: deploy builds it
    state = {"inspect": '[{"Id": "x"}]', "run": "flowgen-ok\n"}
    assert e5.host_image_problem() is None
    state = {"inspect": '[{"Id": "x"}]', "run": "sh: flowgen: not found\n"}
    assert "rebuild" in e5.host_image_problem()


def test_fig_e5_chance_line_and_split():
    runs = [{"platform": "vs", "rate": 0.515, "consistent": 103, "n": 200, "unattributed": 0,
             "members": {"10.0.0.0": "Ethernet0", "10.0.0.4": "Ethernet4"},
             "per_spine": {"actual": {"10.0.0.0": 200, "10.0.0.4": 0}},
             "_path": "docs/results/e5_paths/vs/x/summary.json"}]
    ax = e5.fig_e5(runs).axes[0]
    assert [round(l.get_ydata()[0]) for l in ax.lines] == [50]
    texts = " ".join(t.get_text() for t in ax.texts)
    assert "all on one spine (200/0)" in texts
    assert "chance" in ax.get_legend().get_texts()[0].get_text()
