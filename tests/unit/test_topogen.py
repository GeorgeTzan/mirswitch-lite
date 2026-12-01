from pathlib import Path

import pytest
import yaml

from mlab import net, topogen
from mlab.configgen import config_db
from mlab.topo import load_topology

FABRIC_YML = Path(__file__).resolve().parents[2] / "lab" / "topo" / "fabric.yml"


def test_fabric_2_2_equals_fabric_yml(tmp_path):
    p = topogen.write(topogen.fabric(2, 2), tmp_path / "f.yml")
    load_topology(str(p))  # passes validation
    got = yaml.safe_load(p.read_text(encoding="utf-8"))
    want = yaml.safe_load(FABRIC_YML.read_text(encoding="utf-8"))
    got.pop("name"), want.pop("name")
    assert got == want


def test_fabric_4_6_links_and_veth_names(tmp_path):
    topo = load_topology(str(topogen.write(topogen.fabric(4, 6), tmp_path / "f.yml")))
    sw_names = {s.name for s in topo.switches}
    sw_links = [l for l in topo.links if l.a.node in sw_names and l.b.node in sw_names]
    assert len(sw_links) == 24
    names = [net.veth_name(topo.name, i, side) for i in range(len(topo.links)) for side in "ab"]
    assert len(set(names)) == len(names) and all(len(n) <= 15 for n in names)
    leaves = [s.name for s in topo.switches if s.role == "leaf"]
    host_leaf = {l.a.node for l in topo.links if l.b.node.startswith("h")}
    assert host_leaf == set(leaves)
    assert len({l.subnet for l in topo.links}) == len(topo.links)


def test_star_4(tmp_path):
    d = topogen.star(4)
    topo = load_topology(str(topogen.write(d, tmp_path / "s.yml")))
    assert [h.name for h in topo.hosts] == [f"s{i}" for i in range(1, 5)] + [f"r{i}" for i in range(1, 5)]
    assert len({l.subnet for l in topo.links}) == 8
    assert [l.subnet for l in topo.links][0] == "192.168.101.0/24"
    assert topo.links[3].a.port == 3 and topo.links[3].b.node == "s4"
    assert [s.name for s in topo.switches] == ["leaf1"]


def test_star_leaf_config_has_vlan_interface_per_host(tmp_path):
    topo = load_topology(str(topogen.write(topogen.star(4), tmp_path / "s.yml")))
    cfg = config_db(topo, "leaf1", "vs")
    assert len([k for k in cfg["VLAN_INTERFACE"] if "|" not in k]) == 8
    assert len([k for k in cfg["VLAN_INTERFACE"] if "|" in k]) == 8
    assert cfg["BGP_NEIGHBOR"] == {}


def test_generator_bounds():
    import pytest
    for bad in (0, 17):
        with pytest.raises(ValueError):
            topogen.star(bad)
    topogen.star(16)
    for s, l in ((0, 2), (2, 0), (2, 33), (32, 2)):
        with pytest.raises(ValueError):
            topogen.fabric(s, l)
    topogen.fabric(31, 32)


# --- opt-in hardware blocks (mir) ---

ALPHA, BETA = "x86_64-mirlab_alpha32-r0", "x86_64-mirlab_beta16-r0"
FABRIC_MIR_YML = FABRIC_YML.with_name("fabric-mir.yml")


def _load(tmp_path, d):
    return load_topology(str(topogen.write(d, tmp_path / "t.yml")))


def test_fabric_hardware_2_2_matches_fabric_mir_yml(tmp_path):
    got, want = _load(tmp_path, topogen.fabric(2, 2, hardware=True)), load_topology(str(FABRIC_MIR_YML))
    assert (got.switches, got.hosts, got.links) == (want.switches, want.hosts, want.links)


@pytest.mark.parametrize("d", [topogen.fabric(4, 6, hardware=True), topogen.fabric(2, 17, hardware=True),
                               topogen.star(16, hardware=True)])
def test_hardware_topologies_build_mir_configs(tmp_path, d):
    topo = _load(tmp_path, d)
    for s in topo.switches:
        assert s.mac is None and s.hardware.base_mac.startswith("52:54:00:")
        config_db(topo, s.name, "mir")
    assert len({s.hardware.serial for s in topo.switches}) == len(topo.switches)


def test_spine_platform_follows_the_port_count(tmp_path):
    """Beta16 spines while the leaves fit in 16 ports, Alpha32 beyond; leaves Alpha32."""
    for leaves, spine in ((16, BETA), (17, ALPHA)):
        topo = _load(tmp_path, topogen.fabric(2, leaves, hardware=True))
        assert {s.hardware.platform for s in topo.switches if s.role == "spine"} == {spine}
        assert {s.hardware.platform for s in topo.switches if s.role == "leaf"} == {ALPHA}


def test_generators_have_no_hardware_by_default():
    assert not any("hardware" in s for d in (topogen.star(2), topogen.fabric(2, 2))
                   for s in d["switches"])
