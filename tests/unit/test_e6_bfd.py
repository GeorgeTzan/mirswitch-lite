import json
from pathlib import Path

import pytest

from mlab.exp import e6_bfd
from mlab.topo import load_topology

FIX = Path(__file__).parent / "fixtures"
FABRIC = str(Path(__file__).resolve().parents[2] / "lab" / "topo" / "fabric.yml")


def test_parse_bfd_peers_real_vs_output():
    # captured on leaf1 of the vs fabric (FRR 10.7.1), both sessions Up
    text = (FIX / "bfd_peers_vs.json").read_text()
    assert e6_bfd.parse_bfd_peers(text) == {"10.0.0.4": "up", "10.0.0.0": "up"}


def test_parse_bfd_peers_down_and_compact():
    peers = json.loads((FIX / "bfd_peers_vs.json").read_text())
    peers[0]["status"] = "down"
    assert e6_bfd.parse_bfd_peers(json.dumps(peers, separators=(",", ":"))) == \
        {"10.0.0.4": "down", "10.0.0.0": "up"}


@pytest.mark.parametrize("bad", ["", "% Unknown command", "{}", '[{"status": "up"}]'])
def test_parse_bfd_peers_rejects_bad_output(bad):
    with pytest.raises(ValueError):
        e6_bfd.parse_bfd_peers(bad)


# Fixtures: replies every 10 ms from 1796264177.1006; the link goes down at T_DOWN, between
# seq 100 (178.0906) and the missing seq 101.
T_DOWN = 1796264178.1


def test_max_gap_ms_340():
    text = (FIX / "ping_D_gap340.txt").read_text()
    assert e6_bfd.max_gap_ms(text) == pytest.approx(340, abs=10)
    assert e6_bfd.max_gap_ms(text, T_DOWN) == pytest.approx(340, abs=10)


def test_max_gap_ms_steady_and_empty():
    lines = [f"[{100 + i * 0.01:.6f}] 64 bytes from 1.2.3.4: icmp_seq={i + 1} ttl=62 time=0.5 ms"
             for i in range(50)]
    assert e6_bfd.max_gap_ms("\n".join(lines)) == pytest.approx(10, abs=0.5)
    assert e6_bfd.max_gap_ms("\n".join(lines), 100.255) == pytest.approx(10, abs=0.5)
    assert e6_bfd.max_gap_ms("PING x\n") is None
    assert e6_bfd.max_gap_ms(lines[0]) is None


def test_max_gap_ms_no_recovery_is_none():
    """No reply after the link went down: not a ~10 ms "hitless" gap."""
    text = (FIX / "ping_D_norecovery.txt").read_text()
    assert e6_bfd.max_gap_ms(text, T_DOWN) is None
    assert e6_bfd.reroute(text, T_DOWN) == {"reroute_gap_ms": None, "reroute_status": "not_recovered"}


def test_max_gap_ms_ignores_larger_stall_before_link_down():
    text = (FIX / "ping_D_stall_before_down.txt").read_text()
    assert e6_bfd.max_gap_ms(text) == pytest.approx(510, abs=10)  # unanchored: the stall
    assert e6_bfd.max_gap_ms(text, T_DOWN) == pytest.approx(340, abs=10)
    assert e6_bfd.reroute(text, T_DOWN) == {"reroute_gap_ms": pytest.approx(340, abs=10),
                                            "reroute_status": "recovered"}


def test_max_gap_ms_anchors_on_send_time_not_reply_arrival():
    """vpp's RTT is ~11 ms and its replies return over the other uplink: the reply to a probe
    sent just before t_down arrives after it. Anchoring on arrival picks a normal 10 ms gap;
    anchoring on send time (reply - rtt) picks the outage, measured between the replies."""
    lines = [f"[{100 + i * 0.01 + 0.012:.6f}] 64 bytes from 1.2.3.4: icmp_seq={i + 1} ttl=62 "
             f"time=12.0 ms" for i in range(120) if not 51 <= i < 80]
    text = "\n".join(lines)
    t_down = 100.505  # after seq 51 was sent (100.50), before its reply arrives (100.512)
    assert e6_bfd.max_gap_ms(text, t_down) == pytest.approx(300, abs=1)
    assert e6_bfd.reroute(text, t_down)["reroute_status"] == "recovered"


def test_reroute_without_reply_before_link_down():
    text = (FIX / "ping_D_gap340.txt").read_text()
    assert e6_bfd.reroute(text, 1796264177.0) == {"reroute_gap_ms": None,
                                                  "reroute_status": "no_reply_before_down"}


def test_parse_poll_log():
    up = json.dumps([{"peer": "10.0.0.4", "status": "up"}])
    down = json.dumps([{"peer": "10.0.0.4", "status": "down"}])
    text = f"100.000 {up}\n100.025 \n100.050 {down}\n"
    s = e6_bfd.parse_poll_log(text)
    assert s == [(100.0, {"10.0.0.4": "up"}), (100.025, None), (100.05, {"10.0.0.4": "down"})]


def test_count_changes_per_peer_skips_failed_samples():
    a = {"p1": "up", "p2": "up"}
    samples = [a, None, {"p1": "down", "p2": "up"}, {"p1": "up", "p2": "up"},
               {"p1": "up"}, a]
    # p1 up->down->up (2), p2 up->missing->up (2)
    assert e6_bfd.count_changes(samples) == 2 + 2
    assert e6_bfd.count_changes([a, a, None, a]) == 0
    assert e6_bfd.count_changes([]) == 0


def test_detection_ms_first_down_after_link_down():
    s = [(9.99, {"p": "up"}), (10.02, {"p": "up"}), (10.30, {"p": "up"}),
         (10.326, {"p": "down"}), (10.35, {"p": "down"})]
    d = e6_bfd.detection(s, t_down=10.0, peer="p")
    assert d["detection_ms"] == pytest.approx(326)
    assert d["sample_gap_ms"] == pytest.approx(26)  # since the last sample before it
    assert e6_bfd.detection(s[:3], t_down=10.0, peer="p") is None


def test_detection_ignores_samples_before_link_down():
    s = [(9.9, {"p": "down"}), (10.1, {"p": "init"})]
    assert e6_bfd.detection(s, t_down=10.0, peer="p")["detection_ms"] == pytest.approx(100)


def test_uplinks_of_leaf1():
    topo = load_topology(FABRIC)
    # leaf1 port 0 -> spine1 (10.0.0.0), port 1 -> spine2 (10.0.0.4); port 2 is h1
    assert e6_bfd.uplinks(topo, "leaf1") == {"eth1": "10.0.0.0", "eth2": "10.0.0.4"}


def test_poll_script_runs_vtysh_and_stamps_after():
    sc = e6_bfd.poll_script(30, 0)
    assert "show bfd peers json" in sc and "date +%s.%N" in sc and "sleep" not in sc
    assert "sleep 1" in e6_bfd.poll_script(30, 1)


def test_summarize_trials():
    tr = [{"detection_ms": 300.0, "reroute_gap_ms": 350.0},
          {"detection_ms": 280.0, "reroute_gap_ms": None},
          {"detection_ms": None, "reroute_gap_ms": 400.0}]
    s = e6_bfd.summarize_trials(tr)
    assert s["detection_ms"] == {"n": 2, "median": 290.0, "max": 300.0}
    assert s["reroute_gap_ms"] == {"n": 2, "median": 375.0, "max": 400.0}
    assert e6_bfd.summarize_trials([])["detection_ms"] == {"n": 0, "median": None, "max": None}


def test_summarize_trials_counts_unrecovered_and_keeps_them_out():
    tr = [{"detection_ms": 300.0, "reroute_gap_ms": 350.0, "reroute_status": "recovered"},
          {"detection_ms": 280.0, "reroute_gap_ms": None, "reroute_status": "not_recovered"}]
    s = e6_bfd.summarize_trials(tr)
    assert s["reroute_gap_ms"] == {"n": 1, "median": 350.0, "max": 350.0}
    assert s["reroute_status_counts"] == {"recovered": 1, "not_recovered": 1}


def test_vpp_bfd_session_count():
    # `vppctl show bfd sessions` on a vpp leaf with both FRR sessions Up (lab, 2026-12-03);
    # plain `vppctl show bfd` prints nothing
    real = ("   Index               Property                  Local value         Remote value    \n"
            "Number of configured BFD sessions: 0\n")
    assert e6_bfd.vpp_bfd_session_count(real) == 0
    assert e6_bfd.vpp_bfd_session_count("Number of configured BFD sessions: 2\n") == 2
    assert e6_bfd.vpp_bfd_session_count("") is None


def test_parse_bfd_counters_real_output_and_events():
    # `show bfd peers counters json` captured on a vs leaf (FRR 10.7.1)
    c = e6_bfd.parse_bfd_counters((FIX / "bfd_counters_vs.json").read_text())
    assert set(c) == {"10.0.0.0", "10.0.0.4"}
    assert all(set(v) == {"up", "down"} for v in c.values())
    after = {p: {"up": v["up"] + 1, "down": v["down"] + 1} for p, v in c.items()}
    assert e6_bfd.counter_events(c, c) == 0
    assert e6_bfd.counter_events(c, after) == 4
    assert e6_bfd.counter_events(c, {"10.0.0.0": c["10.0.0.0"]}) is None
    with pytest.raises(ValueError):
        e6_bfd.parse_bfd_counters("[{}]")


def test_uplinks_on_split_ports_count_veths_not_ports():
    """eth<k+1> is the k-th (port, subport), as cli._ifaces_for hands them out."""
    topo = load_topology(str(Path(FABRIC).with_name("production-ref.yml")))
    assert e6_bfd.uplinks(topo, "spine1") == {
        "eth1": "10.1.0.1", "eth2": "10.1.0.3", "eth3": "10.1.0.5", "eth4": "10.1.0.7"}
