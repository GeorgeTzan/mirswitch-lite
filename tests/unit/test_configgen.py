from pathlib import Path

import pytest

from mlab.configgen import S6000_LANES, config_db, port_config_ini, port_entry, port_name
from mlab.topo import load_topology

FABRIC = str(Path(__file__).resolve().parents[2] / "lab" / "topo" / "fabric.yml")


def test_port_name():
    assert port_name("vs", 2) == "Ethernet8"
    assert port_name("vpp", 2) == "Ethernet2"


def test_config_db_leaf1_vs():
    c = config_db(load_topology(FABRIC), "leaf1", "vs")
    md = c["DEVICE_METADATA"]["localhost"]
    assert md["bgp_asn"] == "65001"
    assert md["mac"] == "52:54:00:aa:01:01"
    assert md["hostname"] == "leaf1"
    assert "Ethernet0|10.0.0.1/31" in c["INTERFACE"]
    assert "Ethernet0" in c["INTERFACE"]
    assert c["BGP_NEIGHBOR"]["10.0.0.0"]["asn"] == "65000"
    assert c["BGP_NEIGHBOR"]["10.0.0.4"]["asn"] == "65000"
    assert "Loopback0|10.255.1.1/32" in c["LOOPBACK_INTERFACE"]
    assert set(c["PORT"]) == {"Ethernet0", "Ethernet4", "Ethernet8"}
    assert all(p["admin_status"] == "up" for p in c["PORT"].values())


def test_config_db_spine1_neighbors():
    c = config_db(load_topology(FABRIC), "spine1", "vs")
    assert set(c["BGP_NEIGHBOR"]) == {"10.0.0.1", "10.0.0.3"}


# --- fixes found against docker-sonic-vs master.1290414-c2ba0609b ---

def test_port_lanes_match_force10_s6000_port_config():
    """Lanes are the image's port_config.ini values, not 4*i+25 (wrong from index 4)."""
    assert port_entry("vs", 0)["lanes"] == "25,26,27,28"
    assert port_entry("vs", 2)["lanes"] == "33,34,35,36"
    assert port_entry("vs", 4)["lanes"] == "45,46,47,48"
    assert port_entry("vs", 5)["lanes"] == "41,42,43,44"
    assert port_entry("vs", 31)["lanes"] == "97,98,99,100"
    assert len(S6000_LANES) == 32
    e = port_entry("vs", 3)
    assert (e["alias"], e["index"], e["speed"]) == ("fortyGigE0/12", "3", "40000")


def test_port_out_of_range():
    with pytest.raises(ValueError):
        port_entry("vs", 32)


def test_leaf_host_subnet_on_vlan_interface():
    """bgpd.main.conf.j2 advertises VLAN_INTERFACE prefixes only, not plain INTERFACE."""
    c = config_db(load_topology(FABRIC), "leaf1", "vs")
    assert c["VLAN"] == {"Vlan1002": {"vlanid": "1002"}}
    assert c["VLAN_MEMBER"] == {"Vlan1002|Ethernet8": {"tagging_mode": "untagged"}}
    assert c["VLAN_INTERFACE"] == {"Vlan1002": {}, "Vlan1002|192.168.11.1/24": {}}
    assert not any(k.startswith("Ethernet8") for k in c["INTERFACE"])
    assert "Ethernet8" in c["PORT"]


def test_spine_has_no_vlan():
    c = config_db(load_topology(FABRIC), "spine1", "vs")
    assert "VLAN" not in c and "VLAN_INTERFACE" not in c


def test_device_types_are_sonic_tiers():
    """SpineRouter makes device_info.is_chassis() true and crashes bgpcfgd on vs."""
    topo = load_topology(FABRIC)
    assert config_db(topo, "leaf1", "vs")["DEVICE_METADATA"]["localhost"]["type"] == "ToRRouter"
    assert config_db(topo, "spine1", "vs")["DEVICE_METADATA"]["localhost"]["type"] == "LeafRouter"


# --- vpp (docker-sonic-vpp ba7ae9b) ---

def test_vpp_port_entry_matches_image_platform_json():
    """`sonic-cfggen -k Force10-S6000 -p platform.json` in docker-sonic-vpp: S6000
    lanes/alias per index, but 100G and with subport."""
    e = port_entry("vpp", 4)
    assert e["lanes"] == "45,46,47,48"   # same shuffled S6000 order as vs
    assert (e["alias"], e["index"], e["speed"], e["subport"]) == \
        ("fortyGigE0/16", "4", "100000", "0")
    assert port_entry("vpp", 1)["lanes"] == "29,30,31,32"
    assert "subport" not in port_entry("vs", 1)
    assert port_entry("vs", 1)["speed"] == "40000"


def test_unknown_platform_rejected():
    with pytest.raises(ValueError):
        port_entry("sonic-x", 0)
    with pytest.raises(ValueError):
        port_name("sonic-x", 0)  # type: ignore[arg-type]


def test_config_db_leaf1_vpp_ports_and_vlan():
    """Same fabric, vpp names; host subnet still on a VLAN SVI (verified to
    work on SONiC-VPP: saivpp programs it as a BVI in a bridge domain)."""
    c = config_db(load_topology(FABRIC), "leaf1", "vpp")
    assert set(c["PORT"]) == {"Ethernet0", "Ethernet1", "Ethernet2"}
    assert "Ethernet1|10.0.0.5/31" in c["INTERFACE"]
    assert c["VLAN_MEMBER"] == {"Vlan1002|Ethernet2": {"tagging_mode": "untagged"}}
    assert c["VLAN_INTERFACE"] == {"Vlan1002": {}, "Vlan1002|192.168.11.1/24": {}}
    assert c["PORT"]["Ethernet2"]["lanes"] == "33,34,35,36"


def test_port_config_ini_agrees_with_port_table():
    c = config_db(load_topology(FABRIC), "leaf1", "vpp")
    lines = port_config_ini(c["PORT"]).splitlines()
    assert lines[0].startswith("#")
    assert lines[1:] == [
        "Ethernet0 25,26,27,28 fortyGigE0/0 0 100000",
        "Ethernet1 29,30,31,32 fortyGigE0/4 1 100000",
        "Ethernet2 33,34,35,36 fortyGigE0/8 2 100000",
    ]


def test_port_config_ini_sorted_by_index_not_name():
    ports = {f"Ethernet{i}": port_entry("vpp", i) for i in (10, 2, 1)}
    names = [ln.split()[0] for ln in port_config_ini(ports).splitlines()[1:]]
    assert names == ["Ethernet1", "Ethernet2", "Ethernet10"]


# --- BFD (E6): FRR fragment, bgpcfgd has no BGP_NEIGHBOR bfd field ---

def test_bfd_on_bgp_neighbors():
    """Every BGP neighbor gets `bfd profile mlab`; the profile carries 100 ms / x3."""
    import dataclasses

    from mlab.configgen import frr_bfd_conf
    from mlab.topo import Bfd

    topo = dataclasses.replace(load_topology(FABRIC), bfd=Bfd(interval_ms=100, multiplier=3))
    for sw in topo.switches:
        for platform in ("vs", "vpp"):
            c = config_db(topo, sw.name, platform)
            text = frr_bfd_conf(topo, c)
            lines = [ln.strip() for ln in text.splitlines()]
            assert lines[:6] == ["bfd", "profile mlab", "transmit-interval 100",
                                 "receive-interval 100", "detect-multiplier 3", "exit"]
            assert f"router bgp {sw.asn}" in lines
            nbr = sorted(ln.split()[1] for ln in lines if ln.startswith("neighbor "))
            assert nbr == sorted(c["BGP_NEIGHBOR"]) and nbr
            assert all(ln.endswith(" bfd profile mlab") for ln in lines if ln.startswith("neighbor "))


def test_bfd_conf_needs_bfd():
    from mlab.configgen import frr_bfd_conf
    topo = load_topology(FABRIC)
    with pytest.raises(ValueError):
        frr_bfd_conf(topo, config_db(topo, "leaf1", "vs"))


# --- mir (MirLab platforms from the topology's hardware block) ---

FABRIC_MIR = FABRIC.replace("fabric.yml", "fabric-mir.yml")
BETA, ALPHA = "x86_64-mirlab_beta16-r0", "x86_64-mirlab_alpha32-r0"


def test_mir_config_has_no_mac_and_names_platform():
    """The system MAC comes from the EEPROM, so mlab's config carries none; platform and
    hwsku name the switch's MirLab platform (device_info.get_hwsku() reads CONFIG_DB)."""
    topo = load_topology(FABRIC_MIR)
    spine = config_db(topo, "spine1", "mir")["DEVICE_METADATA"]["localhost"]
    leaf = config_db(topo, "leaf1", "mir")["DEVICE_METADATA"]["localhost"]
    assert "mac" not in spine and "mac" not in leaf
    assert (spine["platform"], spine["hwsku"]) == (BETA, "MirLab-Beta16")
    assert (leaf["platform"], leaf["hwsku"]) == (ALPHA, "MirLab-Alpha32")
    assert (leaf["hostname"], leaf["bgp_asn"], leaf["type"]) == ("leaf1", "65001", "ToRRouter")
    # the other platforms keep their mac and name no platform
    vs = config_db(load_topology(FABRIC), "leaf1", "vs")["DEVICE_METADATA"]["localhost"]
    assert vs["mac"] == "52:54:00:aa:01:01" and "platform" not in vs and "hwsku" not in vs


def test_mir_port_names_follow_platform():
    """Names, lanes, aliases and speeds are the platform's own (mirswitch PLATFORMS via
    devicegen): a Beta16 spine port 1 is Ethernet8 (8 lanes, 200G), an Alpha32 port 1 is
    Ethernet4 (4 lanes, 100G)."""
    from mirswitch import devicegen
    from mirswitch.env.platforms import PLATFORMS
    topo = load_topology(FABRIC_MIR)
    assert port_name("mir", 1, BETA) == "Ethernet8"
    assert port_name("mir", 1, ALPHA) == "Ethernet4"
    s = config_db(topo, "spine1", "mir")
    assert set(s["PORT"]) == {"Ethernet0", "Ethernet8"}
    assert s["PORT"]["Ethernet8"] == {"admin_status": "up", "alias": "Eth2/1", "index": "1",
                                      "lanes": "8,9,10,11,12,13,14,15", "mtu": "9100",
                                      "speed": "200000"}
    assert "Ethernet8|10.0.0.2/31" in s["INTERFACE"]
    l1 = config_db(topo, "leaf1", "mir")
    assert set(l1["PORT"]) == {"Ethernet0", "Ethernet4", "Ethernet8"}
    assert l1["PORT"]["Ethernet4"]["speed"] == "100000"
    assert l1["VLAN_MEMBER"] == {"Vlan1002|Ethernet8": {"tagging_mode": "untagged"}}
    # port_config.ini lines are exactly the image's generated ones for these ports
    for sw, plat in (("spine1", BETA), ("leaf1", ALPHA)):
        mine = port_config_ini(config_db(topo, sw, "mir")["PORT"]).splitlines()[1:]
        theirs = devicegen.port_config_ini(PLATFORMS[plat]).splitlines()[1:]
        assert mine == theirs[:len(mine)]
    with pytest.raises(ValueError):
        port_entry("mir", 16, BETA)  # Beta16 has 16 ports


def test_mir_requires_hardware_block():
    from mlab.topo import TopologyError
    with pytest.raises(TopologyError, match="spine1.*hardware"):
        config_db(load_topology(FABRIC), "spine1", "mir")
    with pytest.raises(ValueError):
        port_name("mir", 1)  # no hardware platform


def test_non_mir_needs_mac():
    from mlab.topo import TopologyError
    with pytest.raises(TopologyError, match="spine1.*mac"):
        config_db(load_topology(FABRIC_MIR), "spine1", "vpp")


VLAN_TOPO = Path(__file__).resolve().parents[2] / "lab" / "topo"


def _vlan_yaml(tmp_path, links: str) -> str:
    p = tmp_path / "t.yml"
    p.write_text(
        "name: t\n"
        "switches:\n"
        "  - {name: leaf1, role: leaf, asn: 65001, loopback: 10.255.1.1/32, mac: '52:54:00:aa:01:01'}\n"
        "  - {name: spine1, role: spine, asn: 65000, loopback: 10.255.0.1/32, mac: '52:54:00:aa:00:01'}\n"
        "hosts:\n"
        "  - {name: h1, ip: 192.168.12.10/24, gateway: 192.168.12.1}\n"
        "  - {name: h2, ip: 192.168.12.11/24, gateway: 192.168.12.1}\n"
        "  - {name: h3, ip: 192.168.13.10/24, gateway: 192.168.13.1}\n"
        "links:\n" + links)
    return str(p)


@pytest.mark.parametrize("platform", ["vs", "vpp", "mir"])
def test_shared_vlan(platform):
    """Two host links naming vlan 1002 share one VLAN (two members, one gateway); a third
    link's vlan 1003 is its own. vlan-mir.yml / vlan.yml, the VLAN topology."""
    from mlab.configgen import port_name as pn
    topo = load_topology(str(VLAN_TOPO / ("vlan-mir.yml" if platform == "mir" else "vlan.yml")))
    assert [l.vlan for l in topo.links] == [1002, 1002, 1003]
    c = config_db(topo, "leaf1", platform)
    hw = topo.switches[0].hardware.platform if platform == "mir" else None
    p0, p1, p2 = (pn(platform, i, hw) for i in range(3))
    assert c["VLAN"] == {"Vlan1002": {"vlanid": "1002"}, "Vlan1003": {"vlanid": "1003"}}
    assert c["VLAN_MEMBER"] == {f"Vlan1002|{p0}": {"tagging_mode": "untagged"},
                                f"Vlan1002|{p1}": {"tagging_mode": "untagged"},
                                f"Vlan1003|{p2}": {"tagging_mode": "untagged"}}
    assert c["VLAN_INTERFACE"] == {"Vlan1002": {}, "Vlan1002|192.168.12.1/24": {},
                                   "Vlan1003": {}, "Vlan1003|192.168.13.1/24": {}}
    assert c["INTERFACE"] == {} and c["BGP_NEIGHBOR"] == {}


def test_shared_vlan_without_field_is_per_port(tmp_path):
    """No `vlan`: each host port keeps its own VLAN, as before."""
    topo = load_topology(_vlan_yaml(tmp_path,
        "  - {a: leaf1:0, b: spine1:0, subnet: 10.0.0.0/31}\n"
        "  - {a: leaf1:1, b: h1:0, subnet: 192.168.12.0/24}\n"
        "  - {a: leaf1:2, b: h3:0, subnet: 192.168.13.0/24}\n"
        "  - {a: spine1:1, b: h2:0, subnet: 192.168.12.0/24}\n"))
    assert set(config_db(topo, "leaf1", "vs")["VLAN"]) == {"Vlan1001", "Vlan1002"}


def test_shared_vlan_subnets_must_agree(tmp_path):
    from mlab.topo import TopologyError
    topo = load_topology(_vlan_yaml(tmp_path,
        "  - {a: leaf1:0, b: h1:0, subnet: 192.168.12.0/24, vlan: 1002}\n"
        "  - {a: leaf1:1, b: h3:0, subnet: 192.168.13.0/24, vlan: 1002}\n"))
    with pytest.raises(TopologyError, match="Vlan1002: links on it disagree"):
        config_db(topo, "leaf1", "vs")


def test_shared_vlan_ipv6_subnets_must_agree(tmp_path):
    """Same IPv4 subnet, different subnet6: not two IPv6 gateways on one VLAN interface."""
    from mlab.topo import TopologyError
    topo = load_topology(_vlan_yaml(tmp_path,
        "  - {a: leaf1:0, b: h1:0, subnet: 192.168.12.0/24, subnet6: 'fd00:12::/64', vlan: 1002}\n"
        "  - {a: leaf1:1, b: h2:0, subnet: 192.168.12.0/24, subnet6: 'fd00:13::/64', vlan: 1002}\n"))
    with pytest.raises(TopologyError, match="Vlan1002: links on it disagree on the IPv6 subnet"):
        config_db(topo, "leaf1", "vs")


@pytest.mark.parametrize("vlan, why", [(0, "integer in 1..4094"), (4095, "integer in 1..4094"),
                                       ("'1002'", "integer in 1..4094"), (True, "integer in 1..4094")])
def test_shared_vlan_id_checked(tmp_path, vlan, why):
    from mlab.topo import TopologyError
    with pytest.raises(TopologyError, match=why):
        load_topology(_vlan_yaml(tmp_path,
            f"  - {{a: leaf1:0, b: h1:0, subnet: 192.168.12.0/24, vlan: {vlan}}}\n"))


def test_shared_vlan_only_on_host_links(tmp_path):
    from mlab.topo import TopologyError
    with pytest.raises(TopologyError, match="host-leaf links only"):
        load_topology(_vlan_yaml(tmp_path,
            "  - {a: leaf1:0, b: spine1:0, subnet: 10.0.0.0/31, vlan: 5}\n"))


# --- IPv6 (E1's IPv4/IPv6 row): optional subnet6 / ip6 / gateway6 ---
E1 = str(Path(__file__).resolve().parents[2] / "lab" / "topo" / "e1.yml")
V6_BASE = """\
name: t6
switches:
  - {name: s1, role: spine, asn: 65000, loopback: 10.255.0.1/32, mac: "52:54:00:aa:00:01"}
  - {name: l1, role: leaf, asn: 65001, loopback: 10.255.1.1/32, mac: "52:54:00:aa:01:01"}
hosts:
  - {name: h1, ip: 192.168.11.10/24, gateway: 192.168.11.1%s}
links:
  - {a: s1:0, b: l1:0, subnet: 10.0.0.0/31%s}
  - {a: l1:1, b: h1:0, subnet: 192.168.11.0/24%s}
"""


def _v6(tmp_path, host="", sw="", hl="") -> str:
    p = tmp_path / "t6.yml"
    p.write_text(V6_BASE % (host, sw, hl), encoding="utf-8")
    return str(p)


def test_ipv6_interfaces_neighbors_and_vlan():
    topo = load_topology(E1)
    leaf = config_db(topo, "leaf1", "vs")
    assert "Ethernet0|fd00:0:0:1::1/127" in leaf["INTERFACE"]
    assert "Ethernet0|10.0.0.1/31" in leaf["INTERFACE"]
    n6 = leaf["BGP_NEIGHBOR"]["fd00:0:0:1::"]
    assert n6["local_addr"] == "fd00:0:0:1::1" and n6["asn"] == "65000" and n6["name"] == "spine1"
    assert {"Vlan1002|192.168.11.1/24", "Vlan1002|fd00:11::1/64"} <= set(leaf["VLAN_INTERFACE"])
    spine = config_db(topo, "spine1", "vs")
    assert set(spine["BGP_NEIGHBOR"]) == {"10.0.0.1", "10.0.0.3", "fd00:0:0:1::1", "fd00:0:0:2::1"}


def test_no_subnet6_no_ipv6():
    c = config_db(load_topology(FABRIC), "leaf1", "vs")
    assert not any(":" in k.split("|")[-1] for k in list(c["INTERFACE"]) + list(c["VLAN_INTERFACE"]))
    assert all(":" not in n for n in c["BGP_NEIGHBOR"])


def test_ipv6_topology_checks(tmp_path):
    from mlab.topo import TopologyError
    ok = dict(host=', ip6: "fd00:11::10/64", gateway6: "fd00:11::1"',
              sw=', subnet6: "fd00:1::/127"', hl=', subnet6: "fd00:11::/64"')
    load_topology(_v6(tmp_path, **ok))
    bad = [
        (dict(ok, sw=', subnet6: "fd00:1::/64"'), "/127"),
        (dict(ok, hl=', subnet6: "fd00:11::/127"'), "/64"),
        (dict(ok, sw=', subnet6: "10.9.0.0/31"'), "IPv6"),
        (dict(ok, host=', ip6: "fd00:99::10/64", gateway6: "fd00:11::1"'), "is not on"),
        (dict(ok, host=', ip6: "fd00:11::10/64", gateway6: "fd00:11::2"'), "gateway6"),
        (dict(ok, host=', ip6: "fd00:11::10/64"'), "go together"),
        (dict(ok, hl=""), "needs subnet6"),
    ]
    for kw, why in bad:
        with pytest.raises(TopologyError, match=why.replace("/", "/")):
            load_topology(_v6(tmp_path, **kw))
