from pathlib import Path

import pytest

from mlab.topo import Endpoint, TopologyError, load_topology

FABRIC = str(Path(__file__).resolve().parents[2] / "lab" / "topo" / "fabric.yml")


def test_load_fabric():
    t = load_topology(FABRIC)
    assert t.name == "fab"
    assert len(t.switches) == 4
    assert len(t.hosts) == 2
    assert len(t.links) == 6
    assert t.links[0].a == Endpoint("spine1", 0)


BASE = """
name: x
switches:
  - {name: s1, role: spine, asn: 65000, loopback: 10.255.0.1/32, mac: "52:54:00:aa:00:01"}
  - {name: l1, role: leaf, asn: 65001, loopback: 10.255.1.1/32, mac: "52:54:00:aa:01:01"}
  - {name: l2, role: leaf, asn: 65002, loopback: 10.255.1.2/32, mac: "52:54:00:aa:01:02"}
hosts: []
links:
%s
"""


def write(tmp_path, links):
    p = tmp_path / "t.yml"
    p.write_text(BASE % links)
    return str(p)


def test_rejects_unknown_node(tmp_path):
    with pytest.raises(TopologyError):
        load_topology(write(tmp_path, "  - {a: s1:0, b: nope:0, subnet: 10.0.0.0/31}"))


def test_rejects_reused_endpoint(tmp_path):
    links = ("  - {a: s1:0, b: l1:0, subnet: 10.0.0.0/31}\n"
             "  - {a: s1:0, b: l2:0, subnet: 10.0.0.2/31}")
    with pytest.raises(TopologyError):
        load_topology(write(tmp_path, links))


def test_rejects_duplicate_leaf_asn(tmp_path):
    p = write(tmp_path, "  - {a: s1:0, b: l1:0, subnet: 10.0.0.0/31}")
    Path(p).write_text(Path(p).read_text().replace("65002", "65001"))
    with pytest.raises(TopologyError):
        load_topology(p)


def test_rejects_duplicate_names(tmp_path):
    p = write(tmp_path, "  - {a: s1:0, b: l1:0, subnet: 10.0.0.0/31}")
    Path(p).write_text(Path(p).read_text().replace("name: l2", "name: l1"))
    with pytest.raises(TopologyError):
        load_topology(p)


def test_fabric_b_is_fabric_under_another_name():
    """Side-by-side runs need distinct container/veth names (net.veth_name uses name[:3])."""
    from mlab import net
    a = load_topology(FABRIC)
    b = load_topology(FABRIC.replace("fabric.yml", "fabric-b.yml"))
    assert b.name == "fbb" and b.name[:3] != a.name[:3]
    assert (b.switches, b.hosts, b.links) == (a.switches, a.hosts, a.links)
    assert net.veth_name(b.name, 0, "a") != net.veth_name(a.name, 0, "a")


def _write_text(tmp_path, text):
    p = tmp_path / "v.yml"
    p.write_text(text)
    return str(p)


def test_rejects_empty_file(tmp_path):
    with pytest.raises(TopologyError, match="empty"):
        load_topology(_write_text(tmp_path, ""))


def test_rejects_bad_role(tmp_path):
    p = write(tmp_path, "  - {a: s1:0, b: l1:0, subnet: 10.0.0.0/31}")
    Path(p).write_text(Path(p).read_text().replace("role: spine", "role: core"))
    with pytest.raises(TopologyError, match="role"):
        load_topology(p)


def test_rejects_link_to_unknown_spine9(tmp_path):
    with pytest.raises(TopologyError, match="spine9"):
        load_topology(write(tmp_path, "  - {a: spine9:0, b: l1:0, subnet: 10.0.0.0/31}"))


HOSTED = BASE.replace(
    "hosts: []", "hosts:\n  - {name: h1, ip: 192.168.11.10/24, gateway: GW}"
).replace("%s", "LINKS")


def test_rejects_wrong_host_gateway(tmp_path):
    text = HOSTED.replace("GW", "192.168.11.254").replace("LINKS", "  - {a: l1:0, b: h1:0, subnet: 192.168.11.0/24}")
    with pytest.raises(TopologyError, match="gateway"):
        load_topology(_write_text(tmp_path, text))


def test_accepts_correct_host_gateway(tmp_path):
    text = HOSTED.replace("GW", "192.168.11.1").replace("LINKS", "  - {a: l1:0, b: h1:0, subnet: 192.168.11.0/24}")
    load_topology(_write_text(tmp_path, text))


def test_rejects_switch_port_used_twice(tmp_path):
    links = ("  - {a: s1:0, b: l1:0, subnet: 10.0.0.0/31}\n"
             "  - {a: s1:0, b: l2:0, subnet: 10.0.0.2/31}")
    with pytest.raises(TopologyError, match="port"):
        load_topology(write(tmp_path, links))


def test_rejects_non_contiguous_ports(tmp_path):
    links = ("  - {a: s1:0, b: l1:0, subnet: 10.0.0.0/31}\n"
             "  - {a: s1:2, b: l2:0, subnet: 10.0.0.2/31}")
    with pytest.raises(TopologyError, match="contiguous"):
        load_topology(write(tmp_path, links))


def test_bfd_absent_by_default():
    assert load_topology(FABRIC).bfd is None


def test_bfd_parsed(tmp_path):
    p = tmp_path / "t.yml"
    p.write_text(BASE % "  - {a: s1:0, b: l1:0, subnet: 10.0.0.0/31}" + "bfd: {interval_ms: 100, multiplier: 3}\n")
    t = load_topology(str(p))
    assert (t.bfd.interval_ms, t.bfd.multiplier) == (100, 3)


@pytest.mark.parametrize("bfd", ["{interval_ms: 5, multiplier: 3}", "{interval_ms: 100, multiplier: 1}",
                                 "{interval_ms: '100', multiplier: 3}", "{interval_ms: 100}", "[100, 3]"])
def test_bfd_rejects_bad_values(tmp_path, bfd):
    p = tmp_path / "t.yml"
    p.write_text(BASE % "  - {a: s1:0, b: l1:0, subnet: 10.0.0.0/31}" + f"bfd: {bfd}\n")
    with pytest.raises(TopologyError):
        load_topology(str(p))


# --- per-switch `hardware` block (the mir platform) ---

FABRIC_MIR = FABRIC.replace("fabric.yml", "fabric-mir.yml")
BETA, ALPHA = "x86_64-mirlab_beta16-r0", "x86_64-mirlab_alpha32-r0"


def test_fabric_mir_is_fabric_with_hardware():
    """Same name, nodes and links as fabric.yml; spines Beta16, leaves Alpha32, base MACs
    are fabric.yml's MACs, and no separate `mac` (the EEPROM is the only source)."""
    a, m = load_topology(FABRIC), load_topology(FABRIC_MIR)
    assert m.name == a.name == "fab"
    assert (m.hosts, m.links) == (a.hosts, a.links)
    for sa, sm in zip(a.switches, m.switches):
        assert (sm.name, sm.role, sm.asn, sm.loopback) == (sa.name, sa.role, sa.asn, sa.loopback)
        assert sm.mac is None
        assert sm.hardware.base_mac == sa.mac
        assert sm.hardware.platform == (BETA if sm.role == "spine" else ALPHA)
    assert len({s.hardware.serial for s in m.switches}) == 4


def test_hardware_absent_by_default():
    assert all(s.hardware is None for s in load_topology(FABRIC).switches)


HW_SW = ('  - {name: s1, role: spine, asn: 65000, loopback: 10.255.0.1/32%s}\n')


def _hw_topo(tmp_path, extra):
    return _write_text(tmp_path, "name: x\nswitches:\n" + HW_SW % extra + "hosts: []\nlinks: []\n")


def test_hardware_parsed(tmp_path):
    t = load_topology(_hw_topo(tmp_path, ', hardware: {platform: %s, serial: S1, '
                                         'base_mac: "52:54:00:AA:00:01"}' % BETA))
    hw = t.switches[0].hardware
    assert (hw.platform, hw.serial, hw.base_mac) == (BETA, "S1", "52:54:00:aa:00:01")


@pytest.mark.parametrize("extra, msg", [
    ("", "mac or a hardware block"),
    (', hardware: {platform: x86_64-nope-r0, serial: S1, base_mac: "52:54:00:aa:00:01"}',
     "unknown platform"),
    (', hardware: {platform: %s, serial: S1, base_mac: "52:54:00:aa:00"}' % BETA, "base_mac"),
    (', hardware: {platform: %s, serial: S1, base_mac: "01:54:00:aa:00:01"}' % BETA, "base_mac"),
    (', hardware: {platform: %s, serial: S1}' % BETA, "hardware must be"),
    (', hardware: {platform: %s, serial: S1, base_mac: "52:54:00:aa:00:01", x: 1}' % BETA,
     "hardware must be"),
    (', hardware: {platform: %s, serial: "", base_mac: "52:54:00:aa:00:01"}' % BETA, "serial"),
    (', hardware: [1, 2]', "hardware must be"),
])
def test_hardware_rejects_bad_block(tmp_path, extra, msg):
    with pytest.raises(TopologyError, match=msg):
        load_topology(_hw_topo(tmp_path, extra))


# --- port range and MAC/serial sources ---

def _two_switches(tmp_path, a, b, links=""):
    sw = "  - {name: %s, role: spine, asn: 65000, loopback: 10.255.0.%d/32, %s}\n"
    text = ("name: x\nswitches:\n" + sw % ("s1", 1, a) + sw % ("s2", 2, b)
            + "hosts: []\nlinks: [%s]\n" % links)
    return _write_text(tmp_path, text)


def _hw(serial, mac, plat=BETA):
    return 'hardware: {platform: %s, serial: %s, base_mac: "%s"}' % (plat, serial, mac)


@pytest.mark.parametrize("plat, n, end", [(BETA, 16, ""), (ALPHA, 32, ""), (BETA, 16, "/0")])
def test_port_out_of_range_for_the_platform_is_a_load_error(tmp_path, plat, n, end):
    links = ", ".join("{a: 's1:%d%s', b: 's2:%d', subnet: 10.0.%d.0/31}"
                      % (p, end if p == n else "", p, p) for p in range(n + 1))
    path = _two_switches(tmp_path, _hw("A", "52:54:00:aa:00:01", plat),
                         _hw("B", "52:54:00:aa:00:02", ALPHA if n < 32 else plat), links)
    with pytest.raises(TopologyError, match=r"s1 port %d: no such port on .*\(0-%d\)" % (n, n - 1)):
        load_topology(path)


@pytest.mark.parametrize("a, b, msg", [
    (_hw("A", "52:54:00:aa:00:01"), _hw("B", "52:54:00:AA:00:01"), "duplicate hardware.base_mac"),
    (_hw("A", "52:54:00:aa:00:01"), _hw("A", "52:54:00:aa:00:02"), "duplicate hardware.serial"),
    ('mac: "52:54:00:aa:00:01"', 'mac: "52:54:00:AA:00:01"', "duplicate mac"),
    (_hw("A", "00:00:00:00:00:00"), _hw("B", "52:54:00:aa:00:02"), "base_mac"),
])
def test_duplicate_or_zero_macs_and_serials_rejected(tmp_path, a, b, msg):
    with pytest.raises(TopologyError, match=msg):
        load_topology(_two_switches(tmp_path, a, b))


def test_mac_conflicting_with_base_mac_is_refused_on_mir_only(tmp_path):
    from mlab.configgen import config_db
    a = 'mac: "52:54:00:cc:00:01", ' + _hw("A", "52:54:00:aa:00:01")
    b = 'mac: "52:54:00:AA:00:02", ' + _hw("B", "52:54:00:aa:00:02")  # agrees: allowed
    t = load_topology(_two_switches(tmp_path, a, b))
    with pytest.raises(TopologyError, match="s1: mac .* differs from hardware.base_mac"):
        config_db(t, "s1", "mir")
    config_db(t, "s2", "mir")
    assert config_db(t, "s1", "vs")["DEVICE_METADATA"]["localhost"]["mac"] == "52:54:00:cc:00:01"
