"""Platform-driven port breakout (paper Fig. 11, §4.2.2).

A switch's `breakout: {port: mode}` splits a MirLab port into subports named as SONiC's
DPB names them (Ethernet<first lane>); links name a subport as node:port/sub. Each
subport is its own veth and its own VPP af_packet port (lanemap.ini line).
"""
import json
from pathlib import Path
from unittest import mock

import pytest

from mlab import cli, net
from mlab.configgen import config_db, lanemap_ini, port_config_ini
from mlab.runtime import get_runtime
from mlab.topo import Endpoint, TopologyError, expand_ports, load_topology

REPO = Path(__file__).resolve().parents[2]
PROD = str(REPO / "lab" / "topo" / "production-ref.yml")
FABRIC = str(REPO / "lab" / "topo" / "fabric.yml")
BETA, ALPHA = "x86_64-mirlab_beta16-r0", "x86_64-mirlab_alpha32-r0"


def sw(topo, name):
    return next(s for s in topo.switches if s.name == name)


def topo_text(spine_extra="", links=None):
    links = links or ["{a: s1:0/0, b: l1:0, subnet: 10.0.0.0/31}",
                      "{a: s1:0/1, b: l2:0, subnet: 10.0.0.2/31}"]
    return f"""
name: brk
switches:
  - {{name: s1, role: spine, asn: 65000, loopback: 10.255.0.1/32, {spine_extra}
     hardware: {{platform: {BETA}, serial: S1, base_mac: "52:54:00:cc:00:01"}}}}
  - {{name: l1, role: leaf, asn: 65001, loopback: 10.255.1.1/32,
     hardware: {{platform: {ALPHA}, serial: L1, base_mac: "52:54:00:cc:01:01"}}}}
  - {{name: l2, role: leaf, asn: 65002, loopback: 10.255.1.2/32,
     hardware: {{platform: {ALPHA}, serial: L2, base_mac: "52:54:00:cc:01:02"}}}}
hosts: []
links:
""" + "".join(f"  - {l}\n" for l in links)


def load(tmp_path, text):
    p = tmp_path / "t.yml"
    p.write_text(text)
    return load_topology(str(p))


def test_breakout_names():
    """2x100G on Beta16 port p gives Ethernet{8p} and Ethernet{8p+4}, 4 lanes at 100G each
    (DPB naming); unsplit ports keep their 1x200G name."""
    topo = load_topology(PROD)
    s1 = sw(topo, "spine1")
    assert topo.links[1].a == Endpoint("spine1", 0, 1)
    assert topo.links[8].a == Endpoint("leaf1", 2)  # plain endpoints: sub None
    exp = expand_ports(s1, "mir")
    assert exp[:5] == [(0, 0, "Ethernet0"), (0, 1, "Ethernet4"), (1, 0, "Ethernet8"),
                       (1, 1, "Ethernet12"), (2, None, "Ethernet16")]
    assert len(exp) == 16 + 2  # 14 unsplit ports + 2 ports x 2 subports
    assert expand_ports(sw(topo, "leaf1"), "mir")[:2] == [(0, None, "Ethernet0"),
                                                         (1, None, "Ethernet4")]
    vs = load_topology(FABRIC)
    assert expand_ports(sw(vs, "leaf1"), "vs")[:3] == [(0, None, "Ethernet0"),
                                                      (1, None, "Ethernet4"),
                                                      (2, None, "Ethernet8")]

    c = config_db(topo, "spine1", "mir")
    assert set(c["PORT"]) == {"Ethernet0", "Ethernet4", "Ethernet8", "Ethernet12"}
    assert c["PORT"]["Ethernet4"] == {"admin_status": "up", "alias": "Eth1/2", "index": "0",
                                      "lanes": "4,5,6,7", "mtu": "9100", "speed": "100000",
                                      "subport": "2"}
    assert c["PORT"]["Ethernet8"]["subport"] == "1" and c["PORT"]["Ethernet8"]["index"] == "1"
    assert "Ethernet4|10.1.0.2/31" in c["INTERFACE"]
    assert c["BGP_NEIGHBOR"]["10.1.0.3"]["name"] == "leaf2"
    # DPB's current mode per parent port (config interface breakout reads it)
    assert c["BREAKOUT_CFG"]["Ethernet0"] == {"brkout_mode": "2x100G"}
    assert c["BREAKOUT_CFG"]["Ethernet16"] == {"brkout_mode": "1x200G"}
    assert len(c["BREAKOUT_CFG"]) == 16
    # files the switch boots with: one lanemap line per subport, same order as the veths
    assert lanemap_ini(c["PORT"]).splitlines() == [
        "eth1:0,1,2,3", "eth2:4,5,6,7", "eth3:8,9,10,11", "eth4:12,13,14,15"]
    assert port_config_ini(c["PORT"]).splitlines()[1:] == [
        "Ethernet0 0,1,2,3 Eth1/1 0 100000", "Ethernet4 4,5,6,7 Eth1/2 0 100000",
        "Ethernet8 8,9,10,11 Eth2/1 1 100000", "Ethernet12 12,13,14,15 Eth2/2 1 100000"]
    # an unsplit mir port is unchanged (no subport field)
    leaf = config_db(topo, "leaf1", "mir")
    assert "subport" not in leaf["PORT"]["Ethernet0"]
    assert leaf["BREAKOUT_CFG"]["Ethernet0"] == {"brkout_mode": "1x100G"}
    # other platforms get no BREAKOUT_CFG
    assert "BREAKOUT_CFG" not in config_db(vs, "leaf1", "vs")


def test_breakout_unsupported_refused(tmp_path):
    with pytest.raises(TopologyError) as e:
        load(tmp_path, topo_text("breakout: {0: 4x50G},").replace("s1", "spine1"))
    assert str(e.value) == ("spine1 port 0: breakout 4x50G not supported "
                            "(supported: 1x200G, 2x100G)")


def test_breakout_needs_hardware_and_a_real_port(tmp_path):
    with pytest.raises(TopologyError, match="s1 port 16: no such port"):
        load(tmp_path, topo_text("breakout: {0: 2x100G, 16: 2x100G},"))
    no_hw = topo_text("breakout: {0: 2x100G},").replace(
        f'hardware: {{platform: {BETA}, serial: S1, base_mac: "52:54:00:cc:00:01"}}',
        'mac: "52:54:00:cc:00:01"')
    with pytest.raises(TopologyError, match="s1: breakout needs a hardware block"):
        load(tmp_path, no_hw)


def test_subport_without_split_refused(tmp_path):
    ok = load(tmp_path, topo_text("breakout: {0: 2x100G},"))
    assert [l.a for l in ok.links] == [Endpoint("s1", 0, 0), Endpoint("s1", 0, 1)]
    # a subport on an unsplit port
    with pytest.raises(TopologyError, match=r"s1:0/0: port 0 is not split"):
        load(tmp_path, topo_text())
    with pytest.raises(TopologyError, match=r"l1:0/0: port 0 is not split"):
        load(tmp_path, topo_text("breakout: {0: 2x100G},", [
            "{a: s1:0/0, b: l1:0/0, subnet: 10.0.0.0/31}"]))
    # a sub index >= the split count
    with pytest.raises(TopologyError, match=r"s1:0/2: port 0 has 2 subports \(2x100G\)"):
        load(tmp_path, topo_text("breakout: {0: 2x100G},", [
            "{a: s1:0/2, b: l1:0, subnet: 10.0.0.0/31}"]))
    # a split port used without naming a subport
    with pytest.raises(TopologyError, match=r"s1:0: port 0 is split 2x100G"):
        load(tmp_path, topo_text("breakout: {0: 2x100G},", [
            "{a: s1:0, b: l1:0, subnet: 10.0.0.0/31}"]))
    # an explicit 1-subport mode is an unsplit port
    one = load(tmp_path, topo_text("breakout: {0: 1x200G},", [
        "{a: s1:0, b: l1:0, subnet: 10.0.0.0/31}"]))
    assert expand_ports(sw(one, "s1"), "mir")[0] == (0, None, "Ethernet0")
    with pytest.raises(TopologyError, match="bad endpoint"):
        load(tmp_path, topo_text(links=["{a: s1:0/x, b: l1:0, subnet: 10.0.0.0/31}"]))


def test_veth_per_subport():
    """production-ref: 8 spine-leaf veth pairs + 4 host pairs, names <= 15 chars, unique,
    and every subport its own veth end."""
    topo = load_topology(PROD)
    with mock.patch("mlab._sh.run", return_value="") as run:
        m = net.create_links(topo)
    adds = [c.args[0] for c in run.call_args_list]
    adds = [a[a.index("add") + 1:] for a in adds]
    assert len(adds) == 12
    names = [n for a in adds for n in (a[0], a[a.index("name") + 1])]
    assert len(names) == 24 and len(set(names)) == 24 and all(len(n) <= 15 for n in names)
    assert m[("spine1", 0, 0)] != m[("spine1", 0, 1)]
    assert m[("h1", 0, None)] == names[2 * 8 + 1]
    # the switch gets its veths in (port, sub) order: eth1..4 = Ethernet0, 4, 8, 12
    assert cli._ifaces_for(m, "spine1") == [m[("spine1", 0, 0)], m[("spine1", 0, 1)],
                                            m[("spine1", 1, 0)], m[("spine1", 1, 1)]]


@pytest.fixture
def rec_files():
    calls, files = [], {}

    def fake(argv, check=True):
        if argv and argv[0] == "sudo":
            argv = argv[1:]
        calls.append(list(argv))
        if argv[:2] == ["docker", "cp"]:
            files[argv[-1]] = Path(argv[-2]).read_bytes()
        if argv[:2] == ["docker", "inspect"] and "{{.State.Pid}}" in argv:
            return "4242\n"
        if "sonic-db-cli" in argv:
            return "1\n"
        return ""

    with mock.patch("mlab._sh.run", side_effect=fake), \
            mock.patch("mlab.runtime.base.time.sleep"):
        yield calls, files


def test_mir_stages_split_port_files(rec_files):
    """The image's hwsku files list default-mode ports only, so a split spine gets its own
    hwsku.json, lanemap.ini and port_config.ini.orig before the gate opens."""
    from mlab.runtime import mir, vpp
    calls, files = rec_files
    topo = load_topology(PROD)
    rt = get_runtime("mir", topo.name)
    rt.start_switch(sw(topo, "spine1"), ["a", "b", "c", "d"], config_db(topo, "spine1", "mir"))
    c = "production-ref-mir-spine1"
    d = f"/usr/share/sonic/device/{BETA}/MirLab-Beta16"
    gate = calls.index(["docker", "exec", c, "touch", vpp.GATE])
    cps = {x[-1]: i for i, x in enumerate(calls) if x[:2] == ["docker", "cp"]}
    for f in ("lanemap.ini", "hwsku.json", "port_config.ini.orig"):
        assert cps[f"{c}:{d}/{f}"] < gate
    assert files[f"{c}:{d}/lanemap.ini"].decode().splitlines() == [
        "eth1:0,1,2,3", "eth2:4,5,6,7", "eth3:8,9,10,11", "eth4:12,13,14,15"]
    hw = json.loads(files[f"{c}:{d}/hwsku.json"])["interfaces"]
    assert hw["Ethernet0"] == {"default_brkout_mode": "2x100G"}
    assert hw["Ethernet8"] == {"default_brkout_mode": "2x100G"}
    assert hw["Ethernet16"] == {"default_brkout_mode": "1x200G"} and len(hw) == 16
    assert len(files[f"{c}:{d}/port_config.ini.orig"].decode().splitlines()) == 5
    # hw-state covers the physical ports in use, not one entry per subport
    state = json.loads(files[f"{c}:{mir.HW_STATE_PATH}"])
    assert sorted(state["sfps"]) == ["0", "1"]
    # the veths are eth1..4 in order
    moves = [x for x in calls if "netns" in x and "name" in x]
    assert [x[x.index("name") + 1] for x in moves] == ["eth1", "eth2", "eth3", "eth4"]


def test_devicegen_hwsku_json_takes_modes():
    from mirswitch import devicegen
    from mirswitch.env.platforms import PLATFORMS
    p = PLATFORMS[BETA]
    assert devicegen.hwsku_json(p) == devicegen.hwsku_json(p, {})
    hw = devicegen.hwsku_json(p, {1: "2x100G"})["interfaces"]
    assert hw["Ethernet8"]["default_brkout_mode"] == "2x100G"
    assert hw["Ethernet0"]["default_brkout_mode"] == "1x200G"
    assert devicegen.aliases(p.ports[0], "2x100G") == ["Eth1/1", "Eth1/2"]
    with pytest.raises(ValueError, match="4x50G"):
        devicegen.hwsku_json(p, {0: "4x50G"})
