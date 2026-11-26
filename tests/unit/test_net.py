from mlab.net import veth_name


def test_veth_names_short_and_unique():
    names = [veth_name("fab", i, s) for i in range(100) for s in ("a", "b")]
    assert len(names) == 200
    assert all(len(n) <= 15 for n in names)
    assert len(set(names)) == 200
    assert veth_name("fab", 3, "a") != veth_name("fab", 3, "b")
    assert veth_name("fab", 0, "b") == "fab00b"


def test_create_links_maps_endpoints_to_veth_ends():
    from unittest import mock

    from mlab.net import create_links
    from mlab.topo import load_topology

    topo = load_topology("lab/topo/fabric.yml")
    with mock.patch("mlab._sh.run", return_value="") as run:
        m = create_links(topo)
    assert [m[("leaf1", p, None)] for p in range(3)] == ["fab00b", "fab02b", "fab04a"]
    assert m[("h1", 0, None)] == "fab04b"
    assert run.call_count == len(topo.links)


def test_destroy_links_deletes_matching_only():
    from unittest import mock

    from mlab.net import destroy_links
    from mlab.topo import load_topology

    topo = load_topology("lab/topo/fabric.yml")
    listing = ("1: lo: <LOOPBACK>\n2: eth0: <UP>\n"
               "5: fab00a@fab00b: <UP>\n6: fab00b@fab00a: <UP>\n7: fabric0: <UP>\n")
    calls = []

    def fake(argv, check=True):
        calls.append(argv)
        return listing if "show" in argv else ""

    with mock.patch("mlab._sh.run", side_effect=fake):
        destroy_links(topo)
    dels = [c[-1] for c in calls if "del" in c]
    assert dels == ["fab00a", "fab00b"]
