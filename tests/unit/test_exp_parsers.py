import json
from pathlib import Path

import pytest

from mlab import cli
from mlab.exp import e2_pps

FIX = Path(__file__).parent / "fixtures"


def test_parse_udp_real_iperf3_312():
    # captured on the lab (iperf 3.12): sum_received is the receiver view, seconds is its own
    res = json.loads((FIX / "iperf3_udp_real.json").read_text())
    r = res["end"]["sum_received"]
    out = e2_pps.parse_udp(res)
    assert out["rx_pps"] == pytest.approx((r["packets"] - r["lost_packets"]) / r["seconds"])
    assert out["lost_pct"] == pytest.approx(100 * r["lost_packets"] / r["packets"])
    assert out["rx_pps"] < res["end"]["sum_sent"]["packets"] / res["end"]["sum_sent"]["seconds"]


def test_parse_udp_sum_only_fallback():
    res = json.loads((FIX / "iperf3_udp_sum_only.json").read_text())
    out = e2_pps.parse_udp(res)
    assert out["rx_pps"] == pytest.approx(900 / 10.0001)
    assert out["lost_pct"] == pytest.approx(10.0)


@pytest.mark.parametrize("bad", [{}, {"end": {}}, {"end": {"sum": {"packets": 5}}},
                                 {"end": {"sum": {"packets": 5, "lost_packets": 0, "seconds": 0}}}])
def test_parse_udp_malformed(bad):
    assert e2_pps.parse_udp(bad) == {"error": "malformed iperf3 result"}


def test_parse_udp_error():
    err = {"error": "unable to connect", "stderr": "x"}
    assert e2_pps.parse_udp(err) is err


def test_cpu_busy_pct():
    a = [100, 0, 100, 800, 0, 0, 0, 0]   # total 1000, idle 800
    b = [200, 0, 200, 1500, 0, 0, 0, 0]  # total 1900 (+900), idle +700 (idle=field 3)
    assert e2_pps.cpu_busy_pct(a, b) == pytest.approx(100 * 200 / 900)
    assert e2_pps.cpu_busy_pct(a, a) is None


def test_parse_proc_stat():
    line = "cpu  10 1 20 300 4 0 5 0 0 0\ncpu0 1 1 1 1 1 1 1 1 1 1\n"
    assert e2_pps.parse_proc_stat(line) == [10, 1, 20, 300, 4, 0, 5, 0, 0, 0]


def test_vpp_poll_sleep_arg():
    assert cli.parse_poll_sleep("unset") is None
    assert cli.parse_poll_sleep("100") == 100
    with pytest.raises(Exception):
        cli.parse_poll_sleep("abc")


def test_sweep_stops_at_ram_refusal():
    from mlab.exp import e3_scale
    sizes = [(2, 2), (2, 3), (2, 4), (3, 4)]

    def step(size):
        if size == (2, 4):
            return {"size": list(size), "status": "refused_ram", "need_mb": 9, "have_mb": 1}
        return {"size": list(size), "status": "ok"}

    out = e3_scale.sweep(sizes, step)
    assert len(out) == 3 and out[-1]["status"] == "refused_ram"
    assert [e["size"] for e in out] == [[2, 2], [2, 3], [2, 4]]


def test_bgp_all_established():
    from mlab.exp import e3_scale
    up = {"ipv4Unicast": {"peers": {"10.0.0.1": {"state": "Established"},
                                    "10.0.0.3": {"state": "Established"}}}}
    assert e3_scale.bgp_all_up(up, 2)
    assert not e3_scale.bgp_all_up(up, 3)  # a configured neighbor is missing
    down = {"ipv4Unicast": {"peers": {"10.0.0.1": {"state": "Established"},
                                      "10.0.0.3": {"state": "Active"}}}}
    assert not e3_scale.bgp_all_up(down, 2)
    assert not e3_scale.bgp_all_up({}, 2)
    assert not e3_scale.bgp_all_up({"error": "x"}, 1)


def test_expected_neighbors_and_means():
    from mlab import topogen
    from mlab.exp import e3_scale
    from mlab.topo import load_topology
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        topo = load_topology(str(topogen.write(topogen.fabric(2, 3), Path(d) / "f.yml")))
    exp = e3_scale.expected_neighbors(topo)
    assert exp["spine1"] == 3 and exp["leaf1"] == 2
    m = e3_scale.mean_stats([{"a": {"cpu_pct": 2.0, "mem_mib": 10.0}, "b": {"cpu_pct": 4.0, "mem_mib": 20.0}},
                             {"a": {"cpu_pct": 4.0, "mem_mib": 10.0}, "b": {"cpu_pct": 6.0, "mem_mib": 20.0}}])
    assert m == {"cpu_pct": 4.0, "mem_mib": 15.0}


def test_size_survives_failures(monkeypatch, tmp_path):
    from mlab.exp import e3_scale
    def boom(*a, **k):
        raise TimeoutError("iperf3 server not listening")
    monkeypatch.setattr(e3_scale, "_measure", boom)
    r = e3_scale._size(tmp_path, "vs", (2, 3), True, None, tmp_path)
    assert r["status"] == "error" and r["size"] == [2, 3] and "TimeoutError" in r["error"]

    def ram(*a, **k):
        raise SystemExit("not enough RAM: need 1408 MB, have 900 MB available (incl. 0 MB x)")
    monkeypatch.setattr(e3_scale, "_measure", ram)
    r = e3_scale._size(tmp_path, "vs", (2, 3), True, None, tmp_path)
    assert r == {"size": [2, 3], "status": "refused_ram", "message": r["message"],
                 "need_mb": 1408, "have_mb": 900}

    def other_exit(*a, **k):
        raise SystemExit("leaf1: ports must be contiguous")
    monkeypatch.setattr(e3_scale, "_measure", other_exit)
    assert e3_scale._size(tmp_path, "vs", (2, 3), True, None, tmp_path)["status"] == "error"


def test_sweep_continues_after_error_stops_after_refusal():
    from mlab.exp import e3_scale
    seq = {(1, 1): "ok", (1, 2): "error", (1, 3): "refused_ram", (1, 4): "ok"}
    out = e3_scale.sweep(list(seq), lambda s: {"size": list(s), "status": seq[s]})
    assert [e["status"] for e in out] == ["ok", "error", "refused_ram"]


def test_parse_meminfo_host_mem():
    from mlab.exp import e3_scale
    text = ("MemTotal:       16000000 kB\nMemFree:  100 kB\nMemAvailable:    8192000 kB\n"
            "SwapTotal:      20971520 kB\nSwapFree:       20000000 kB\n")
    m = e3_scale.parse_meminfo(text)
    assert m == {"mem_total_mib": 15625, "mem_available_mib": 8000,
                 "swap_used_mib": (20971520 - 20000000) // 1024,
                 "host_used_mib": 15625 - 8000}


def test_swap_growth_and_pressure():
    from mlab.exp import e3_scale
    assert e3_scale.swap_growth_mib(40, [{"swap_used_mib": 100}, {"swap_used_mib": 700}]) == 660
    assert e3_scale.swap_pressure(40, [{"swap_used_mib": 100}, {"swap_used_mib": 552}]) is False  # +512 is ok
    assert e3_scale.swap_pressure(40, [{"swap_used_mib": 553}]) is True
    assert e3_scale.swap_growth_mib(40, []) == 0


def test_sweep_stops_at_swap_pressure():
    from mlab.exp import e3_scale
    seq = {(1, 1): "ok", (1, 2): "swap_pressure", (1, 3): "ok"}
    out = e3_scale.sweep(list(seq), lambda s: {"size": list(s), "status": seq[s]})
    assert [e["status"] for e in out] == ["ok", "swap_pressure"]


def test_bgp_problems():
    from mlab.exp import e3_scale
    up = {"ipv4Unicast": {"peers": {"a": {"state": "Established"}}}}
    assert e3_scale.bgp_problems(up, 1) == {}
    assert e3_scale.bgp_problems(up, 2) == {"peers_missing": 1}
    half = {"ipv4Unicast": {"peers": {"a": {"state": "Established"}, "b": {"state": "Active"}}}}
    assert e3_scale.bgp_problems(half, 2) == {"not_established": {"b": "Active"}}
    assert e3_scale.bgp_problems({"error": "vtysh output is not JSON"}, 2) == {
        "error": "vtysh output is not JSON"}


def test_path_stats_picks_busiest_spine():
    from mlab.exp import e3_scale
    st = {"f-s1": {"cpu_pct": 10.0, "mem_mib": 1.0}, "f-s2": {"cpu_pct": 50.0, "mem_mib": 1.0},
          "f-l1": {"cpu_pct": 30.0, "mem_mib": 1.0}, "f-l2": {"cpu_pct": 20.0, "mem_mib": 1.0},
          "f-l3": {"cpu_pct": 99.0, "mem_mib": 1.0}}
    p = e3_scale.path_stats(st, "f-l1", "f-l2", ["f-s1", "f-s2"])
    assert p["switches"] == ["f-l1", "f-s2", "f-l2"]
    assert p["cpu_pct"] == pytest.approx(100 / 3, abs=0.01)
    assert p["spine_basis"] == "busiest_spine_cpu"
    assert e3_scale.path_stats({}, "a", "b", ["s"]) is None


def test_median():
    from mlab.exp import e3_scale
    assert e3_scale.median([3, 1, 2]) == 2 and e3_scale.median([1, 2, 3, 4]) == 2.5
