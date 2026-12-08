import json

import pytest

from mirswitch.exp import e1_features as e1
from mlab import configgen, exp
from mlab.topo import load_topology

FAN = """\
  Drawer    LED    FAN    Speed    Direction    Presence    Status          Timestamp
--------  -----  -----  -------  -----------  ----------  --------  -----------------
 Drawer1  green   Fan1      75%      exhaust     Present        OK  20261207 10:44:12
 Drawer2  green   Fan2      75%      exhaust     Present  Not OK    20261207 10:44:12
"""
PSU = """\
PSU    Model    Serial    HW Rev      Voltage (V)    Current (A)    Power (W)  Status    LED
-----  -------  --------  --------  -------------  -------------  -----------  --------  -----
PSU 1  N/A      N/A       N/A               12.00          15.00       180.00  OK        green
"""
PRESENCE = """\
Port       Presence
---------  ----------
Ethernet0  Present
Ethernet4  Not present
"""
CAPS = """\
Counter Type            Total
--------------------  -------
SWITCH_INGRESS_DROPS        2
PORT_INGRESS_DROPS          2

SWITCH_INGRESS_DROPS
        SIP_LINK_LOCAL
        TTL

PORT_INGRESS_DROPS
        SIP_LINK_LOCAL
        DIP_LINK_LOCAL
"""
COUNTS = """\
    IFACE    STATE    RX_ERR    RX_DROPS    TX_ERR    TX_DROPS
---------  -------  --------  ----------  --------  ----------
Ethernet0        U         0          11         0           0
Ethernet8        U         0       1,234         0           0
"""


def test_feature_rows_unique():
    names = [f.name for f in e1.FEATURES]
    assert len(names) == len(set(names)) == 12
    assert set(names) == set(e1.PAPER)
    assert {f.lab for f in e1.FEATURES} == {"fabric", "vlan", None}


def test_results_table_marks_paper_values():
    rows = {p: [{"name": f.name, "pass": True, "evidence": ""} for f in e1.FEATURES]
            for p in ("mir", "vs", "vpp")}
    md = e1.markdown_table(rows)
    head = md.splitlines()[0]
    assert "| Feature | vs | vpp | mir | paper: MirSwitch | paper: SONiC-vs | paper: SONiC-bmv2 |" in head
    cols = [c.strip() for c in head.strip("|").split("|")]
    # every column that is not ours or the label is marked as the paper's
    assert all(c.startswith("paper") for c in cols[4:])
    ecmp = next(l for l in md.splitlines() if l.startswith("| Faithful ECMP"))
    assert [c.strip() for c in ecmp.strip("|").split("|")][1:7] == ["pass"] * 3 + ["yes", "no", "no"]
    sys = next(l for l in md.splitlines() if l.startswith("| Syseeprom"))
    assert "| - | - | - | no row |" in sys


def test_table_cells_for_fail_and_not_attempted():
    md = e1.markdown_table({"vs": [{"name": "Warm reboot", "pass": None, "evidence": ""},
                                   {"name": "BGP", "pass": False, "evidence": ""}]})
    assert "| Warm reboot | not attempted |" in md and "| BGP | fail |" in md


def test_parse_table_fan_psu_presence():
    fans = e1.parse_table(FAN)
    assert [r["FAN"] for r in fans] == ["Fan1", "Fan2"]
    assert [r["Status"] for r in fans] == ["OK", "Not OK"]
    psus = e1.parse_table(PSU)
    assert psus[0]["PSU"] == "PSU 1" and psus[0]["Status"] == "OK"
    assert e1.parse_presence(PRESENCE) == {"Ethernet0": "Present", "Ethernet4": "Not present"}
    assert e1.parse_table("no table here") == []


def test_parse_capabilities_and_counts():
    caps = e1.parse_capabilities(CAPS)
    assert caps == {"SWITCH_INGRESS_DROPS": ["SIP_LINK_LOCAL", "TTL"],
                    "PORT_INGRESS_DROPS": ["SIP_LINK_LOCAL", "DIP_LINK_LOCAL"]}
    rows = {r["IFACE"]: r for r in e1.parse_table(COUNTS)}
    assert rows["Ethernet8"]["RX_DROPS"] == "1,234"


def test_time_exceeded_counts_replies():
    out = ("PING 192.168.12.10 (192.168.12.10) 56(84) bytes of data.\n"
           "From 192.168.11.1 icmp_seq=1 Time to live exceeded\n"
           "From 192.168.11.1 icmp_seq=2 Time to live exceeded\n")
    assert e1.time_exceeded(out) == 2 and e1.time_exceeded("") == 0


def test_ttl_drop_verdict():
    assert e1.ttl_drop_verdict(burst=51, idle=0, sent=50)
    assert e1.ttl_drop_verdict(burst=27, idle=2, sent=50)
    assert not e1.ttl_drop_verdict(burst=3, idle=2, sent=50)


def test_breakout_modes_compares_both_sides():
    shown = {"Ethernet0": {"breakout_modes": {"1x200G": [], "2x100G": []}}}
    pj = {"interfaces": {"Ethernet0": {"breakout_modes": {"2x100G": [], "1x200G": []}},
                         "Ethernet8": {"breakout_modes": {"1x100G": []}}}}
    assert e1.breakout_modes(shown, pj) == {"Ethernet0": (["1x200G", "2x100G"], ["1x200G", "2x100G"]),
                                           "Ethernet8": ([], ["1x100G"])}


def test_check_ecmp_reads_latest_full_e5(tmp_path):
    def put(stamp, rate, quick=False):
        d = tmp_path / "e5_paths" / "mir" / stamp
        d.mkdir(parents=True)
        (d / "summary.json").write_text(json.dumps(
            {"complete": True, "status": "ok", "quick": quick, "rate": rate, "n": 200,
             "consistent": int(rate * 200)}))
    put("20261201T000000Z", 0.5)
    put("20261202T000000Z", 1.0)
    put("20261203T000000Z", 0.1, quick=True)  # quick runs do not count
    ok, ev = e1.check_ecmp(None, "mir", root=tmp_path)
    assert ok and "rate 1.0" in ev and "20261202T000000Z" in ev
    ok, ev = e1.check_ecmp(None, "vs", root=tmp_path)
    assert ok is None and "no full E5 run" in ev  # a missing prerequisite is not a measured fail


def test_run_passes_results_root_to_check_ecmp(tmp_path, monkeypatch):
    """E1 written into a results root (run-all's docs/results/final) cites that root's E5 run."""
    seen = {}

    def fake_ecmp(topo, platform, root=None):
        seen["root"] = root
        return True, "fake"
    monkeypatch.setattr(e1, "check_ecmp", fake_ecmp)
    monkeypatch.setattr(e1, "FEATURES", [e1.Feature("Faithful ECMP", "row", fake_ecmp, lab=None)])
    monkeypatch.setattr(e1.common, "require_clean_lab", lambda: None)
    monkeypatch.setattr(e1, "_lab", lambda *a, **k: None)
    out = e1.run("mir", None, quick=True, results_root=tmp_path)
    assert seen["root"] == tmp_path
    assert out.parent.parent.parent == tmp_path


def test_warm_reboot_never_fails():
    ok, ev = e1.check_warm_reboot(None, "mir")
    assert ok is None and "not attempted" in ev


def test_registered():
    assert exp.REGISTRY["e1"] is e1


@pytest.mark.parametrize("platform", ["vs", "vpp", "mir"])
def test_e1_topologies_have_ipv6_and_bfd(platform):
    topo = load_topology(e1.e1_topo(platform))
    assert topo.bfd is not None and all(h.ip6 for h in topo.hosts)
    c = configgen.config_db(topo, "leaf1", platform)
    # one IPv4 and one IPv6 session per spine link
    assert set(c["BGP_NEIGHBOR"]) == {"10.0.0.0", "10.0.0.4", "fd00:0:0:1::", "fd00:0:0:3::"}
    assert "Vlan1002|fd00:11::1/64" in c["VLAN_INTERFACE"]
