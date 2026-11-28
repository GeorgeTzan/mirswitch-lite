"""Fabric bring-up on a real platform: 2 spines, 2 leaves, 2 hosts.

Run on the lab VM (user with passwordless sudo; mlab prefixes sudo itself):
    .venv/bin/pytest -m integration --platform vs -v   (vs | vpp | mir; mir uses fabric-mir.yml)
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mlab import _sh, cli, net
from mlab.runtime import get_runtime
from mlab.runtime.base import docker
from mlab.topo import load_topology

pytestmark = pytest.mark.integration

TOPO_DIR = Path(__file__).resolve().parents[2] / "lab" / "topo"
# mir switches need a hardware block (EEPROM contents): same fabric, MirLab platforms
TOPO_FILES = {"mir": "fabric-mir.yml"}
LEAVES = ("leaf1", "leaf2")


def topo_file(platform: str) -> str:
    return str(TOPO_DIR / TOPO_FILES.get(platform, "fabric.yml"))


def mlab(platform: str, *args: str) -> subprocess.CompletedProcess:
    """`python -m mlab ARGS --topo <the platform's fabric file>`."""
    return subprocess.run([sys.executable, "-m", "mlab", *args, "--topo", topo_file(platform)],
                          capture_output=True, text=True, check=False)


def wait_for(pred, timeout: float, interval: float = 5.0, what: str = "condition"):
    """Poll pred() until it returns a truthy value; return it, or fail with the last value."""
    deadline = time.monotonic() + timeout
    last = None
    while True:
        try:
            last = pred()
        except Exception as e:  # noqa: BLE001 - keep polling, report at the end
            last = e
        if last and not isinstance(last, Exception):
            return last
        if time.monotonic() > deadline:
            pytest.fail(f"timed out after {timeout:.0f}s waiting for {what}; last: {last!r}")
        time.sleep(interval)


@pytest.fixture(scope="module")
def platform(request) -> str:
    return request.config.getoption("--platform")


@pytest.fixture(scope="module")
def topo(platform):
    return load_topology(topo_file(platform))


@pytest.fixture(scope="module")
def fabric(platform, topo):
    p = mlab(platform, "deploy", "--platform", platform)
    assert p.returncode == 0, f"deploy failed:\n{p.stdout}\n{p.stderr}"
    yield get_runtime(platform, topo.name)
    mlab(platform, "destroy", "--platform", platform)


def all_running(platform: str) -> dict | bool:
    p = mlab(platform, "status", "--platform", platform, "--json")
    if p.returncode != 0:
        return False
    st = json.loads(p.stdout)
    states = [*st["switches"].values(), *st["hosts"].values()]
    return st if states and all(s == "running" for s in states) else False


def vtysh_json(rt, topo, platform: str, node: str, cmd: str) -> dict:
    return json.loads(rt.exec(cli.cname(topo, platform, node), f'vtysh -c "{cmd}"'))


def established_peers(rt, topo, platform: str, node: str) -> list[str]:
    s = vtysh_json(rt, topo, platform, node, "show bgp summary json")
    peers = s.get("ipv4Unicast", {}).get("peers", {})
    return sorted(ip for ip, p in peers.items() if p.get("state") == "Established")


def test_all_running(fabric, platform):
    wait_for(lambda: all_running(platform), 300, what="every node running")


def test_lab_wide_status_sees_labelled_fabric(fabric, topo, platform):
    """`mlab status` without --topo finds the fabric by its docker labels."""
    p = subprocess.run([sys.executable, "-m", "mlab", "status", "--json"],
                       capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stderr
    st = json.loads(p.stdout)
    mine = {c["name"]: c for c in st["containers"] if c["topo"] == topo.name}
    want = {cli.cname(topo, platform, n.name) for n in (*topo.switches, *topo.hosts)}
    assert want <= set(mine)
    assert {mine[n]["platform"] for n in want} == {platform}
    assert {mine[cli.cname(topo, platform, s.name)]["role"] for s in topo.switches} == {"switch"}


def test_bgp_established(fabric, topo, platform):
    for leaf in LEAVES:
        peers = wait_for(lambda: (lambda e: e if len(e) == 2 else False)(
            established_peers(fabric, topo, platform, leaf)),
            180, what=f"{leaf}: 2 BGP peers Established")
        assert len(peers) == 2


def selected_route(rt, topo, platform: str) -> dict | bool:
    """leaf1's selected route for h2's subnet once it has 2 active next hops."""
    r = vtysh_json(rt, topo, platform, "leaf1", "show ip route 192.168.12.0/24 json")
    for route in r.get("192.168.12.0/24", []):
        if route.get("selected") and len(active_next_hops(route)) == 2:
            return route
    return False


def active_next_hops(route: dict) -> set[str]:
    return {nh["ip"] for nh in route.get("nexthops", []) if nh.get("active") and "ip" in nh}


def test_ecmp_two_paths(fabric, topo, platform):
    route = wait_for(lambda: selected_route(fabric, topo, platform), 120,
                     what="leaf1: 2 next hops")
    assert route["protocol"] == "bgp"
    assert active_next_hops(route) == {"10.0.0.0", "10.0.0.4"}


def test_h1_reaches_h2(fabric, topo, platform):
    h1 = cli.cname(topo, platform, "h1")
    # Data-plane programming (orchagent -> ASIC) can lag the FRR RIB slightly.
    out = wait_for(lambda: (lambda o: o if " 0% packet loss" in o else False)(
        docker("exec", h1, "ping", "-c", "3", "-W", "2", "192.168.12.10", check=False)),
        60, what="h1 -> h2 ping with 0% loss")
    assert " 0% packet loss" in out


def iperf3_run(h1: str, h2: str) -> dict | bool:
    """One 3 s iperf3 h1 -> h2. Returns the parsed -J result if TCP got through,
    False to retry (server not listening yet, connect refused or timed out)."""
    # One-shot daemon server. If an earlier attempt's server never got a client it
    # is still listening: this one then exits (address in use) and that one serves.
    docker("exec", h2, "iperf3", "-s", "-D", "-1", check=False)
    out = docker("exec", h1, "timeout", "30", "iperf3", "-c", "192.168.12.10",
                 "-t", "3", "-J", check=False)
    assert out.strip(), "iperf3 client printed nothing (not installed, or killed by timeout)"
    res = json.loads(out)
    return res if "error" not in res else False


def test_h1_tcp_to_h2(fabric, topo, platform):
    """TCP, not just ICMP: catches checksum-offload loss in the switch data path."""
    h1, h2 = cli.cname(topo, platform, "h1"), cli.cname(topo, platform, "h2")
    res = wait_for(lambda: iperf3_run(h1, h2), 120, interval=2,
                   what="h1 -> h2 TCP (iperf3 3 s) without error")
    assert res["end"]["sum_received"]["bytes"] > 0


def test_deploy_after_partial_failure(fabric, topo, platform):
    docker("rm", "-f", cli.cname(topo, platform, "spine2"))
    # Removing the container tears down its netns, which deletes its veths and their
    # peers too. A deploy that died after net.create_links leaves pairs in the host
    # netns instead; recreate one (link 2 = spine2:0 <-> leaf1:1) so that a naive
    # re-deploy would collide on `ip link add`.
    a, b = net.veth_name(topo.name, 2, "a"), net.veth_name(topo.name, 2, "b")
    _sh.run(_sh.priv(["ip", "link", "add", a, "type", "veth", "peer", "name", b]))
    assert a in _sh.run(["ip", "-o", "link", "show"])

    p = mlab(platform, "deploy", "--platform", platform)
    assert p.returncode == 0, f"re-deploy failed:\n{p.stdout}\n{p.stderr}"
    wait_for(lambda: all_running(platform), 300, what="every node running after re-deploy")
    for leaf in LEAVES:  # the rebuilt fabric works, not just runs
        wait_for(lambda: len(established_peers(fabric, topo, platform, leaf)) == 2,
                 180, what=f"{leaf}: 2 BGP peers Established after re-deploy")
