"""eVPP on platform mir: VPP picks the ECMP member the hash spec says.

docs/ecmp-hash.md is the ground truth. The Python model (mirswitch/hwmodel/ecmp.py)
and the VPP patch (patches/vpp/0001-mirsw-flow-hash-algo.patch) are written from it
separately; these tests check that they agree, flow by flow, inside leaf1's VPP.

VPP's choice for a flow is read without traffic: the patch's debug CLI
`test mirsw flow-hash table <id> <src> <dst> <proto> <sport> <dport> [fragment]` builds the
packet header and runs it through the FIB lookup and the same selection functions the
ip4-lookup/ip6-lookup nodes call. The traffic tests send real UDP flows from
h1 and count, per flow, which of leaf1's two uplinks transmitted them.

SAI-VPP (patches/sairedis/0002) gives each switch its platform's hash set at
boot: leaf1 (Alpha32) starts with crc32c on table 0. The tests that set another one by CLI
put Alpha32 back afterwards (_restore_boot_hash).

Run on the lab VM after build/sonic/build-mir.sh:
    .venv/bin/pytest -m integration tests/integration/test_evpp.py -v

These tests always deploy fabric-mir.yml on platform mir, whatever --platform says, except
test_vlanif_cases, which deploys lab/topo/vlan.yml (vs, vpp) or vlan-mir.yml (mir)
on --platform, first and on its own, and test_port_down_reported, which deploys
fabric.yml (vs, vpp) or fabric-mir.yml (mir) on --platform, second and on its own. The
last test restarts leaf1's syncd, which this SONiC cannot do cleanly (see
test_semantic.test_syncd_restart_or_redeploy_keeps_tables): it must stay last in the module.
"""
from __future__ import annotations

import json
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mirswitch.hwmodel import ecmp
from mlab import _sh, cli
from mlab.runtime import base, get_runtime
from mlab.topo import load_topology

# the basic fabric checks, reused (tests/integration is on sys.path under pytest)
from test_fabric import active_next_hops, selected_route, wait_for

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
FABRIC_MIR = REPO / "lab" / "topo" / "fabric-mir.yml"
PLATFORM = "mir"
LEAF = "leaf1"
H2_SUBNET = "192.168.12.0/24"
SPINE_PEERS = ["10.0.0.0", "10.0.0.4"]  # leaf1's /31 peers: spine1:0 and spine2:0
SPINE1_PORT = "Ethernet0"  # leaf1:0 <-> spine1:0
ALPHA = "x86_64-mirlab_alpha32-r0"
BETA = "x86_64-mirlab_beta16-r0"
CLI_FILE = "/tmp/mirsw-flows.cli"
# VPP-only routes (vppctl, not SONiC) for member lists SONiC never builds
DUP_PREFIX = "10.77.0.0/24"
SORT_PREFIX = "10.78.0.0/24"
V6_PREFIX = "fd00:77::/64"
VRF_TABLE = 10  # a VPP-only ip4 table next to table 0
VRF_PREFIX = "10.79.0.0/24"
LEAF_PLATFORM = ALPHA  # leaf1's EEPROM (fabric-mir.yml): its hash set at boot
H1_IP, H2_IP = "192.168.11.10", "192.168.12.10"
PKTS = 20  # packets per flow in the traffic tests
GAMMA = "x86_64-mirlab_gamma-r0"  # no such MirLab platform, no hash set
# h1 sends PKTS UDP packets of one flow: argv sport dport count dst
UDP_SEND = ("import socket,sys\n"
            "s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)\n"
            "s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
            "s.bind(('0.0.0.0',int(sys.argv[1])))\n"
            "[s.sendto(b'mirsw-t4',(sys.argv[4],int(sys.argv[2]))) for _ in range(int(sys.argv[3]))]\n")


def _mlab(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "mlab", *args, "--topo", str(FABRIC_MIR)],
                          capture_output=True, text=True, check=False, cwd=REPO)


@pytest.fixture(scope="module")
def mir_fabric():
    topo = load_topology(str(FABRIC_MIR))
    try:
        p = _mlab("deploy", "--platform", PLATFORM)
        assert p.returncode == 0, f"deploy failed:\n{p.stdout}\n{p.stderr}"
        yield topo
    finally:
        _mlab("destroy", "--platform", PLATFORM)


def _leaf(topo) -> str:
    return cli.cname(topo, PLATFORM, LEAF)


def _vpp(topo, *args: str) -> str:
    return base.docker("exec", _leaf(topo), "vppctl", *args)


def _route_members(topo, n: int) -> list[str]:
    """leaf1's next hops for h2's subnet in FRR, once it has n of them."""
    rt = get_runtime(PLATFORM, topo.name)

    def ready():
        if n == 2:
            r = selected_route(rt, topo, PLATFORM)
            return sorted(active_next_hops(r)) if r else False
        from test_fabric import vtysh_json
        r = vtysh_json(rt, topo, PLATFORM, LEAF, f"show ip route {H2_SUBNET} json")
        for route in r.get(H2_SUBNET, []):
            if route.get("selected") and len(active_next_hops(route)) == n:
                return sorted(active_next_hops(route))
        return False

    return wait_for(ready, 240, what=f"leaf1: {n} next hop(s) for {H2_SUBNET}")


def _hash_args(platform: str | None) -> list[str]:
    """`algo ... seed ... fields ...` for `platform`'s hash set, or `algo none`."""
    if platform is None:
        return ["algo", "none"]
    hs = ecmp.load_sets()[platform]
    algo = {"crc32c": "crc32c", "crc16_ccitt": "crc16-ccitt"}[hs["algorithm"]]
    return ["algo", algo, "seed", f"0x{hs['seed']:x}", "fields", ",".join(hs["fields"])]


def _set_hash(topo, platform: str | None, table: int = 0, *protos: str) -> None:
    """Table `table` (`protos`, default ip4 and ip6) gets `platform`'s hash set, or algo none."""
    out = _vpp(topo, "set", "mirsw", "flow-hash", "table", str(table), *protos,
               *_hash_args(platform))
    assert out.strip() == "", f"set mirsw flow-hash: {out}"


def _restore_boot_hash(topo) -> None:
    """Table 0 back to what SAI-VPP gave leaf1 at boot (its platform's set)."""
    _set_hash(topo, LEAF_PLATFORM)


def _table0(topo, node: str = LEAF) -> dict[str, tuple[str, int, str]]:
    """`show mirsw flow-hash` on `node`: protocol -> (algo, seed, fields) of table 0; no
    entry for a protocol whose table 0 has algo none."""
    out = base.docker("exec", cli.cname(topo, PLATFORM, node), "vppctl", "show", "mirsw",
                      "flow-hash")
    return {p: (a, int(s, 16), f) for p, t, a, s, f in re.findall(
        r"(ip[46]) table (\d+) \(fib-index \d+\): algo (\S+) seed (0x[0-9a-f]+) fields (\S+)",
        out) if t == "0"}


def _expected_table0(platform: str, seed: int | None = None) -> dict[str, tuple[str, int, str]]:
    hs = ecmp.load_sets()[platform]
    want = (hs["algorithm"], hs["seed"] if seed is None else seed, ",".join(hs["fields"]))
    return {"ip4": want, "ip6": want}


def _syslog(topo, pattern: str, node: str = LEAF) -> list[str]:
    out = base.docker("exec", cli.cname(topo, PLATFORM, node), "sh", "-c",
                      f"grep -a -F '{pattern}' /var/log/syslog || true", check=False)
    return [l for l in out.splitlines() if l.strip()]


def _tx_packets(topo, ifs: dict[str, str]) -> dict[str, int]:
    """next hop -> tx packets of leaf1's VPP interface towards it."""
    counts = {}
    for nh, ifname in ifs.items():
        m = re.search(r"tx packets\s+(\d+)", _vpp(topo, "show", "interface", ifname))
        counts[nh] = int(m.group(1)) if m else 0
    return counts


def _traffic_flows(n: int, seed: int) -> list[ecmp.Flow]:
    rnd = random.Random(seed)
    return [ecmp.Flow(H1_IP, H2_IP, 17, rnd.randint(20000, 60999), rnd.randint(1024, 65535))
            for _ in range(n)]


def _traffic_choices(topo, flows: list[ecmp.Flow]) -> list[str]:
    """Real traffic: h1 sends PKTS packets of each flow in turn (python3 in h1's network
    namespace, so the source port is the flow's), and the flow's member is the uplink of
    leaf1 whose tx counter rose by at least PKTS while the other rose by less (background:
    BGP keepalives, LLDP). Up to 3 tries per flow."""
    ifs = _spine_paths(topo)
    pid = base.container_pid(cli.cname(topo, PLATFORM, "h1"))
    picks = []
    for f in flows:
        assert (f.src_ip, f.dst_ip, f.proto) == (H1_IP, H2_IP, 17)
        for _ in range(3):
            before = _tx_packets(topo, ifs)
            _sh.run(_sh.priv(["nsenter", "-t", pid, "-n", "python3", "-c", UDP_SEND,
                              str(f.src_port), str(f.dst_port), str(PKTS), f.dst_ip]))
            time.sleep(0.3)
            after = _tx_packets(topo, ifs)
            rose = [nh for nh in ifs if after[nh] - before[nh] >= PKTS]
            if len(rose) == 1:
                picks.append(rose[0])
                break
        else:
            pytest.fail(f"flow {f}: no single uplink carried its {PKTS} packets "
                        f"({before} -> {after})")
    return picks


def _check_traffic(topo, platform: str, flows, seed: int | None = None) -> None:
    """Every flow's packets left on the model's member (both members used)."""
    members = _route_members(topo, 2)
    picks = _traffic_choices(topo, flows)
    want = [ecmp.select(platform, f, members, seed=seed) for f in flows]
    bad = [(f, p, w) for f, p, w in zip(flows, picks, want) if p != w]
    print(f"\ntraffic, {platform} seed {seed}: {len(flows) - len(bad)}/{len(flows)} flows on "
          f"the model's spine; per spine {[(m, picks.count(m)) for m in members]}")
    assert not bad, f"{len(bad)}/{len(flows)} flows on another spine, first: {bad[:5]}"
    assert set(picks) == set(members)


def _active_tables(topo) -> int:
    out = _vpp(topo, "show", "mirsw", "flow-hash")
    m = re.search(r"(\d+) table\(s\) with an algorithm", out)
    assert m, out
    return int(m.group(1))


def _flows(seed: int = 5) -> list[ecmp.Flow]:
    """500 UDP and 50 ICMP flows to h2's subnet, plus 50 TCP and 50 non-first
    UDP fragments (spec 2.2: ports 0). ICMP and fragments carry nonzero ports in the
    request: the switch must ignore them."""
    rnd = random.Random(seed)

    def ip(net: str) -> str:
        return f"{net}.{rnd.randint(1, 254)}"

    def src() -> str:
        return ip("192.168.11") if rnd.random() < 0.5 else f"10.{rnd.randint(0, 255)}.{rnd.randint(0, 255)}.{rnd.randint(1, 254)}"

    def port() -> int:
        return rnd.randint(1, 65535)

    flows = [ecmp.Flow(src(), ip("192.168.12"), 17, port(), port()) for _ in range(500)]
    flows += [ecmp.Flow(src(), ip("192.168.12"), 1, port(), port()) for _ in range(50)]
    flows += [ecmp.Flow(src(), ip("192.168.12"), 6, port(), port()) for _ in range(50)]
    flows += [ecmp.Flow(src(), ip("192.168.12"), 17, port(), port(), fragment=True)
              for _ in range(50)]
    return flows


def _vpp_choices(topo, flows: list[ecmp.Flow], table: int = 0) -> list[dict]:
    """VPP's choice per flow (one `test mirsw flow-hash` line each, run from a file)."""
    lines = [f"test mirsw flow-hash table {table} {f.src_ip} {f.dst_ip} {f.proto} {f.src_port} "
             f"{f.dst_port}{' fragment' if f.fragment else ''}" for f in flows]
    # One vppctl per line, looped inside the container (about 2 ms each). Not `vppctl exec`:
    # exec sends the output to VPP's own stdout. Not one piped session either: vppctl
    # closes it at stdin EOF and drops output still pending (98 of 700 answers came back),
    # and with stdin a plain file it hangs. Each vppctl's stdin is /dev/null so it does not
    # read the rest of the list.
    base.copy_text(_leaf(topo), "\n".join(lines) + "\n", CLI_FILE)
    out = base.docker("exec", _leaf(topo), "sh", "-c",
                      f'while read -r l; do vppctl $l < /dev/null; done < {CLI_FILE}')
    rows = [dict(kv.split("=", 1) for kv in line.split()[1:])
            for line in out.splitlines() if line.startswith("mirsw-test ")]
    assert len(rows) == len(flows), f"{len(rows)} answers for {len(flows)} flows:\n{out[-2000:]}"
    return rows


def _check_agreement(platform: str, flows, rows, members: list[str],
                     seed: int | None = None, algorithm: str | None = None) -> None:
    """Every flow: VPP's member == ecmp.select over `members`, and VPP's h == the model's
    (with the SAI overrides `seed` / `algorithm` in place of the set's when given)."""
    hs = ecmp.load_sets()[platform]
    bad, bad_h = [], []
    for f, r in zip(flows, rows):
        assert r["src"] == f.src_ip and r["dst"] == f.dst_ip and int(r["sport"]) == f.src_port
        want = ecmp.select(platform, f, members, seed=seed, algorithm=algorithm)
        h = ecmp.hash_value(f, hs, seed=seed, algorithm=algorithm)
        if r["chosen"] != want:
            bad.append((f, r["chosen"], want))
        if "h" in r and int(r["h"], 16) != h:
            bad_h.append((f, r["h"], hex(h)))
    picks = {r["chosen"] for r in rows}
    print(f"\n{platform}: {len(flows) - len(bad)}/{len(flows)} agree; members chosen: "
          f"{sorted(picks)}")
    assert not bad_h, f"{len(bad_h)} hash mismatches, first: {bad_h[:3]}"
    assert not bad, f"{len(bad)}/{len(flows)} flows disagree, first: {bad[:5]}"


def _spine_paths(topo) -> dict[str, str]:
    """leaf1's next hop -> VPP interface for h2's subnet (both spines up)."""
    out = _vpp(topo, "show", "ip", "fib", H2_SUBNET)
    # path lines: "        10.0.0.0 Ethernet0"; forwarding: "ipv4 via 10.0.0.0 Ethernet0: mtu..."
    found = dict(re.findall(r"^\s+(10\.0\.0\.[04]) (\S+)\s*$", out, re.M)) or \
        {nh: i.rstrip(":") for nh, i in re.findall(r"via (10\.0\.0\.[04]) (\S+)", out)}
    assert sorted(found) == SPINE_PEERS, f"no paths via both spines in:\n{out}"
    return found


VLAN_TOPO = {"mir": REPO / "lab" / "topo" / "vlan-mir.yml"}
VLAN_TOPO_STOCK = REPO / "lab" / "topo" / "vlan.yml"  # vs, vpp
VLANS = {"1002": "192.168.12.1/24", "1003": "192.168.13.1/24"}
BVI_STEPS = ["create_loopback", "create_bridge_domain", "bind_bvi"]


def _vlan_mlab(path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "mlab", *args, "--topo", str(path)],
                          capture_output=True, text=True, check=False, cwd=REPO)


@pytest.fixture
def vlan_lab(request):
    """lab/topo/vlan(-mir).yml on --platform: leaf1, h1 + h2 in Vlan1002, h3 in Vlan1003.
    Function scope, and the first test of the module, so it is gone before mir_fabric."""
    platform = request.config.getoption("--platform")
    path = VLAN_TOPO.get(platform, VLAN_TOPO_STOCK)
    topo = load_topology(str(path))
    try:
        p = _vlan_mlab(path, "deploy", "--platform", platform)
        assert p.returncode == 0, f"deploy failed:\n{p.stdout}\n{p.stderr}"
        yield topo, platform, path
    finally:
        _vlan_mlab(path, "destroy", "--platform", platform)


def _ping(topo, platform: str, src: str, dst_ip: str) -> bool:
    out = base.docker("exec", cli.cname(topo, platform, src), "ping", "-c", "3", "-W", "2",
                      dst_ip, check=False)
    return " 0% packet loss" in out


def test_vlanif_cases(vlan_lab):
    """On vs, vpp and mir (the one test here that follows --platform).
    Case 1: `show vlan brief` lists Vlan1002 and Vlan1003 with their IPs. Case 2: h1 and h2
    (both Vlan1002) ping each other inside the bridge domain, and leaf1's FDB (`show mac`)
    learned both MACs. Case 3: h1 (Vlan1002) pings h3 (Vlan1003), routed between the two
    VLAN interfaces. On mir also: `mlab sai leaf1 log` has the Vlan1002 RIF create with its
    three steps in dependency order, and each Vlan1002 member's add_bd_member step. On mir and
    vpp last: a memberless Vlan1004 (_memberless_vlan), whose bridge domain the RIF makes."""
    topo, platform, path = vlan_lab
    leaf = cli.cname(topo, platform, LEAF)

    def vlan_brief():
        out = base.docker("exec", leaf, "show", "vlan", "brief")
        rows = {vid: ip for vid, ip in VLANS.items()
                if re.search(rf"\|\s*{vid}\s*\|\s*{re.escape(ip)}\s*\|", out)}
        return out if rows == VLANS else False

    out = wait_for(vlan_brief, 300, what="leaf1: Vlan1002 and Vlan1003 with their IPs")
    print(f"[case 1] show vlan brief:\n{out}")

    ips = {h.name: h.ip.split("/")[0] for h in topo.hosts}
    wait_for(lambda: _ping(topo, platform, "h1", ips["h2"]), 120, what="h1 -> h2 (Vlan1002, L2)")
    assert _ping(topo, platform, "h2", ips["h1"]), "h2 -> h1 (Vlan1002, L2)"
    macs = {h: base.docker("exec", cli.cname(topo, platform, h), "cat",
                           "/sys/class/net/eth0/address").strip().lower() for h in ("h1", "h2")}

    def fdb_has_both():
        out = base.docker("exec", leaf, "show", "mac")
        rows = [l.lower() for l in out.splitlines()]
        learned = {h for h, mac in macs.items() if any(mac in r and "1002" in r for r in rows)}
        return out if learned == set(macs) else False

    out = wait_for(fdb_has_both, 60, interval=2, what=f"leaf1's FDB has {macs} in Vlan1002")
    print(f"[case 2] h1 <-> h2 ok; show mac:\n{out}")

    wait_for(lambda: _ping(topo, platform, "h1", ips["h3"]), 120, what="h1 -> h3 (Vlan1002 -> Vlan1003, L3)")
    print("[case 3] h1 -> h3 ok")

    if platform != "mir":
        if platform == "vpp":
            _memberless_vlan(leaf, platform, topo)  # upstream's bridge domain, for comparison
        return
    p = _vlan_mlab(path, "sai", LEAF, "log", "--tail", "5000", "--platform", platform)
    assert p.returncode == 0, p.stderr
    entries = [json.loads(l) for l in p.stdout.splitlines() if l.strip()]
    rifs = [e for e in entries if e["sai"].startswith("create ROUTER_INTERFACE")
            and e["sai"].endswith(" Vlan1002")]
    assert len(rifs) == 1, f"one Vlan1002 RIF create in the log, got {rifs}"
    rif = rifs[0]
    print(f"[mir] {json.dumps(rif)}")
    assert rif["status"] == "Ok"
    assert [s["name"] for s in rif["steps"]] == BVI_STEPS
    assert [s["result"] for s in rif["steps"]] == ["done"] * 3
    assert rif["steps"][2]["after"] == BVI_STEPS[:2] and rif["steps"][0]["after"] == []
    members = [e for e in entries if e["sai"].startswith("create VLAN_MEMBER")
               and e["sai"].endswith(" Vlan1002")]
    assert len(members) == 2, f"two Vlan1002 member creates, got {members}"
    for m in members:
        assert m["status"] == "Ok" and [(s["name"], s["result"]) for s in m["steps"]] == \
            [("add_bd_member", "done")]
    # whichever came first made the bridge domain: the RIF's step or VPP at the first member
    bd = _syslog(topo, "mirsw-vlanif: bridge domain 1002 ")
    print(f"[mir] {bd}")
    assert len(bd) == 1 and re.search(r"bridge domain 1002 (created|present)", bd[0]), bd
    _memberless_vlan(leaf, platform, topo)


def _bd_rows(leaf: str) -> dict[str, list[str]]:
    """`vppctl show bridge-domain`: BD-ID -> its columns."""
    out = base.docker("exec", leaf, "vppctl", "show", "bridge-domain")
    return {cols[0]: cols for cols in (l.split() for l in out.splitlines()) if cols and cols[0].isdigit()}


def _memberless_vlan(leaf: str, platform: str, topo) -> None:
    """Vlan1004 with an address and no member: no member made the bridge domain, so the
    RIF's create_bridge_domain step does (mir; upstream: VPP's implicit create at the BVI
    bind). Its flags must equal Vlan1002's, which VPP made at the first member. Then it is
    removed again (the bridge domain stays in VPP on both, as upstream leaves it)."""
    rows = None
    try:
        base.docker("exec", leaf, "config", "vlan", "add", "1004")
        base.docker("exec", leaf, "config", "interface", "ip", "add", "Vlan1004", "192.168.14.1/24")
        rows = wait_for(lambda: (lambda r: r if "1004" in r and r["1004"][-1] == "bvi1004" else False)(
            _bd_rows(leaf)), 60, interval=2, what="bridge domain 1004 with bvi1004")
        # BD-ID Index BSN Age Learning U-Forwrd UU-Flood Flooding ARP-Term arp-ufwd Learn-co Learn-li BVI
        flags = lambda r: r[3:10] + r[11:12]  # noqa: E731 - all but id, index, learned count, BVI
        print(f"[{platform}] bridge domains: 1002 {rows['1002']}, 1004 {rows['1004']}")
        assert flags(rows["1004"]) == flags(rows["1002"])
        if platform == "mir":
            assert _syslog(topo, "mirsw-vlanif: bridge domain 1004 created"), "no 'created' line"
            p = _vlan_mlab(VLAN_TOPO["mir"], "sai", LEAF, "log", "--tail", "200", "--platform", platform)
            rif = [json.loads(l) for l in p.stdout.splitlines()
                   if '"create ROUTER_INTERFACE' in l and 'Vlan1004"' in l]
            assert len(rif) == 1 and [s["name"] for s in rif[0]["steps"]] == BVI_STEPS, rif
    finally:
        base.docker("exec", leaf, "config", "interface", "ip", "remove", "Vlan1004", "192.168.14.1/24",
                    check=False)
        time.sleep(3)
        base.docker("exec", leaf, "config", "vlan", "del", "1004", check=False)
    wait_for(lambda: "bvi1004" not in base.docker("exec", leaf, "vppctl", "show", "interface"),
             60, interval=2, what="bvi1004 gone")
    print(f"[{platform}] after removal: {_bd_rows(leaf).get('1004')}")


# --- hardware status report (paper §3.2.1) ------------------------------------

PORT_TOPO = {"mir": FABRIC_MIR}
PORT_TOPO_STOCK = REPO / "lab" / "topo" / "fabric.yml"  # vs, vpp
PORT_TRIALS = 5
PORT_LIMIT_S = 2.0  # every trial reported within 2 s
PORT_WAIT_S = 30.0  # longest wait for the down report (BGP's hold time is 10 s)
PORT_RESULTS = REPO / "docs" / "results" / "port_status"
WATCH_STOP = "/tmp/mirsw-portwatch.stop"
# leaf1 side: a timestamped line each time APPL_DB's PORT_TABLE oper_status (what `show
# interfaces status` prints) or the BGP state to spine1 changes; `date` in the container reads
# the host's clock. Runs until the stop file exists.
OPER_WATCH = ('last=x; while [ ! -e {stop} ]; do v=$(redis-cli -n 0 hget "PORT_TABLE:{port}" oper_status); '
              'if [ "$v" != "$last" ]; then echo "$(date +%s.%N) $v"; last=$v; fi; sleep 0.02; done')
BGP_WATCH = ('last=x; while [ ! -e {stop} ]; do v=$(vtysh -c "show bgp neighbors {peer} json" 2>/dev/null '
             '| grep -o -m1 \'"bgpState":"[A-Za-z]*"\' | cut -d\'"\' -f4); '
             'if [ "$v" != "$last" ]; then echo "$(date +%s.%N) $v"; last=$v; fi; sleep 0.02; done')


@pytest.fixture
def port_lab(request):
    """fabric.yml (vs, vpp) or fabric-mir.yml (mir) on --platform. Function scope, deployed
    and destroyed here, before mir_fabric (same topology name)."""
    platform = request.config.getoption("--platform")
    path = PORT_TOPO.get(platform, PORT_TOPO_STOCK)
    topo = load_topology(str(path))
    try:
        p = _vlan_mlab(path, "deploy", "--platform", platform)
        assert p.returncode == 0, f"deploy failed:\n{p.stdout}\n{p.stderr}"
        yield topo, platform
    finally:
        _vlan_mlab(path, "destroy", "--platform", platform)


class _Watch:
    """A watch loop in a container: (time, value) for every change it printed."""

    def __init__(self, container: str, script: str) -> None:
        self.proc = subprocess.Popen(_sh.priv(["docker", "exec", container, "sh", "-c", script]),
                                     stdout=subprocess.PIPE, text=True, bufsize=1)
        self.seen: list[tuple[float, str]] = []
        self._t = threading.Thread(target=self._read, daemon=True)
        self._t.start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            ts, _, v = line.strip().partition(" ")
            self.seen.append((float(ts), v))

    def first(self, pred, since: float, timeout: float) -> float | None:
        """Time of the first change at or after `since` whose value matches `pred`."""
        end = time.time() + timeout
        while time.time() < end:
            for ts, v in list(self.seen):
                if ts >= since and pred(v):
                    return ts
            time.sleep(0.02)
        return None

    def current(self) -> str | None:
        return self.seen[-1][1] if self.seen else None

    def stop(self) -> None:
        """After the stop file is made: the loop ends within one pass."""
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def _spine_end(topo, platform: str) -> tuple[str, str]:
    """(container pid, interface) of spine1's end of the spine1:0 <-> leaf1:0 veth. The
    runtimes rename a switch's port N's veth to eth<N+1> in its namespace."""
    link = next(l for l in topo.links if (l.b.node, l.b.port) == (LEAF, 0))
    assert link.a.node == "spine1", link
    return base.container_pid(cli.cname(topo, platform, link.a.node)), f"eth{link.a.port + 1}"


def _set_link(pid: str, ifname: str, state: str) -> float:
    """`ip link set <ifname> <state>` in spine1's namespace; the time just before it."""
    t0 = time.time()
    _sh.run(_sh.priv(["nsenter", "-t", pid, "-n", "ip", "link", "set", ifname, state]))
    return t0


def _oper_column(leaf: str) -> str:
    """The Oper column of `show interfaces status Ethernet0`."""
    out = base.docker("exec", leaf, "show", "interfaces", "status", SPINE1_PORT)
    row = next((l.split() for l in out.splitlines() if l.split()[:1] == [SPINE1_PORT]), None)
    assert row, out
    hdr = next(l.split() for l in out.splitlines() if l.split()[:1] == ["Interface"])
    return row[hdr.index("Oper")]


def test_port_down_reported(port_lab):
    """(paper §3.2.1, hardware status report), on vs, vpp and mir. Five trials:
    spine1's end of the leaf1:0 veth goes down (the emulated cable pull: leaf1's veth loses
    its carrier), then the time until leaf1's APPL_DB says Ethernet0 is oper down (what
    `show interfaces status Ethernet0` prints, checked once per trial) and until leaf1's BGP
    session to spine1 leaves Established. Then the link comes back and the same for up. Raw
    data: docs/results/port_status/<platform>/<UTC time>/trials.json. On mir every trial
    must be reported down within 2 s; vs and vpp are recorded as they are
    (references: upstream SAI-VPP reports only VPP's link events)."""
    topo, platform = port_lab
    leaf = cli.cname(topo, platform, LEAF)
    peer = SPINE_PEERS[0]  # spine1
    pid, ifname = _spine_end(topo, platform)

    def established():
        out = base.docker("exec", leaf, "vtysh", "-c", f"show bgp neighbors {peer} json",
                          check=False)
        return '"bgpState":"Established"' in out.replace(" ", "")

    def oper_up():
        return base.docker("exec", leaf, "redis-cli", "-n", "0", "hget",
                           f"PORT_TABLE:{SPINE1_PORT}", "oper_status").strip() == "up"

    wait_for(lambda: established() and oper_up(), 300, interval=3,
             what=f"leaf1: {SPINE1_PORT} up and BGP to {peer} Established")
    image = base.docker("inspect", "-f", "{{.Image}}", leaf).strip()
    scan_line = f"mirsw-portscan: {SPINE1_PORT} "
    scans_before = len(_syslog_on(leaf, scan_line))

    base.docker("exec", leaf, "rm", "-f", WATCH_STOP)
    oper = _Watch(leaf, OPER_WATCH.format(port=SPINE1_PORT, stop=WATCH_STOP))
    bgp = _Watch(leaf, BGP_WATCH.format(peer=peer, stop=WATCH_STOP))
    trials = []
    try:
        for n in range(PORT_TRIALS):
            wait_for(lambda: oper.current() == "up" and bgp.current() == "Established", 300,
                     interval=1, what=f"trial {n}: watchers see up / Established")
            t_down = _set_link(pid, ifname, "down")
            port_down = oper.first(lambda v: v == "down", t_down, PORT_WAIT_S)
            bgp_down = bgp.first(lambda v: v != "Established", t_down, PORT_WAIT_S)
            cli_oper = _oper_column(leaf)
            t_up = _set_link(pid, ifname, "up")
            port_up = oper.first(lambda v: v == "up", t_up, PORT_WAIT_S)
            bgp_up = bgp.first(lambda v: v == "Established", t_up, 300)
            rel = lambda t, t0: None if t is None else round(t - t0, 3)  # noqa: E731
            trial = {"trial": n, "down_at": t_down, "up_at": t_up,
                     "port_down_s": rel(port_down, t_down), "bgp_down_s": rel(bgp_down, t_down),
                     "show_interfaces_oper_after_down": cli_oper,
                     "port_up_s": rel(port_up, t_up), "bgp_established_s": rel(bgp_up, t_up)}
            print(f"[{platform}] {trial}")
            trials.append(trial)
    finally:
        base.docker("exec", leaf, "touch", WATCH_STOP, check=False)
        oper.stop()
        bgp.stop()
        _set_link(pid, ifname, "up")

    scans = _syslog_on(leaf, scan_line)[scans_before:]
    out_dir = PORT_RESULTS / platform / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out_dir.mkdir(parents=True, exist_ok=True)
    record = {"platform": platform, "leaf_image": image, "port": SPINE1_PORT,
              "peer_end": f"spine1 {ifname}", "bgp_peer": peer, "wait_s": PORT_WAIT_S,
              "oper_source": "APPL_DB PORT_TABLE oper_status, polled every ~20 ms in leaf1",
              "mirsw_portscan_lines": scans, "trials": trials}
    (out_dir / "trials.json").write_text(json.dumps(record, indent=2) + "\n")
    print(f"[{platform}] raw data: {out_dir / 'trials.json'}")
    for line in scans:
        print(f"[{platform}] {line}")

    reported = [t for t in trials if t["port_down_s"] is not None]
    print(f"[{platform}] port down reported in {len(reported)}/{len(trials)} trials, "
          f"max {max((t['port_down_s'] for t in reported), default=None)} s")
    if platform == "mir":
        late = [t for t in trials if t["port_down_s"] is None or t["port_down_s"] > PORT_LIMIT_S]
        assert not late, f"port down not reported within {PORT_LIMIT_S} s: {late}"
        assert all(t["show_interfaces_oper_after_down"] == "down" for t in trials), trials
        assert all(t["port_up_s"] is not None and t["port_up_s"] <= PORT_LIMIT_S for t in trials), trials


def _syslog_on(container: str, pattern: str) -> list[str]:
    out = base.docker("exec", container, "sh", "-c",
                      f"grep -a -F '{pattern}' /var/log/syslog || true", check=False)
    return [l for l in out.splitlines() if l.strip()]


def test_image_has_mirsw_flow_hash(mir_fabric):
    """The VPP in the image is eVPP: the CLI exists and the CRC self-test passed. Only
    table 0 (ip4, ip6) has an algorithm: the platform's, from SAI-VPP (eVPP's own default
    is algo none, see test_unknown_platform_falls_back_loudly)."""
    out = _vpp(mir_fabric, "show", "mirsw", "flow-hash")
    print(f"\n{out}")
    assert "self-test ok" in out, out
    assert "2 table(s) with an algorithm" in out, out
    info = base.docker("exec", _leaf(mir_fabric), "cat", "/usr/share/mirswitch/vpp-build-info")
    assert "0001-mirsw-flow-hash-algo.patch" in info, info
    info = base.docker("exec", _leaf(mir_fabric), "cat", "/usr/share/mirswitch/sairedis-build-info")
    assert "0002-mirsw-platform-hash-set.patch" in info, info


def test_platform_picks_hash_set(mir_fabric):
    """At boot SAI-VPP gives table 0 the platform's hash set (spec 6): the Beta16 spines
    crc16_ccitt seed 0x1d0f, the Alpha32 leaves crc32c seed 0x5a5a5a5a, each with its key
    fields, and logs it. Then real traffic: 40 UDP flows from h1 leave leaf1 on the spine
    the model picks for Alpha32, with no CLI set anywhere."""
    for node, platform in (("spine1", BETA), ("spine2", BETA), ("leaf1", ALPHA), ("leaf2", ALPHA)):
        # the switch is created once syncd is up, which can lag the deploy's return
        got = wait_for(lambda: (lambda g: g if g == _expected_table0(platform) else False)(
            _table0(mir_fabric, node)), 240, what=f"{node}: {platform}'s hash set on table 0")
        print(f"\n{node}: {got}")
        hs = ecmp.load_sets()[platform]
        line = f"mirsw-hash: platform {platform} algo {hs['algorithm']} seed 0x{hs['seed']:x}"
        assert _syslog(mir_fabric, line, node), f"{node}: no '{line}' in syslog"
    _check_traffic(mir_fabric, ALPHA, _traffic_flows(40, seed=21))


def _set_switch_seed(topo, seed: int) -> None:
    """ecmp_hash_seed of APPL_DB SWITCH_TABLE:switch, written the way SONiC writes it at swss
    start (swssconfig, from switch.json): orchagent's SwitchOrch turns it into
    SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_SEED. The CONFIG_DB 'SWITCH|switch' is read by
    nothing in this SONiC (orchagent listens to the APPL_DB table only), and a plain hset
    into APPL_DB does not wake orchagent (a producer-state table needs swssconfig's
    notification)."""
    leaf = _leaf(topo)
    base.copy_text(leaf, json.dumps([{"SWITCH_TABLE:switch": {"ecmp_hash_seed": str(seed)},
                                      "OP": "SET"}]), "/tmp/mirsw-seed.json")
    base.docker("exec", leaf, "swssconfig", "/tmp/mirsw-seed.json")


def _set_switch_algorithm(topo, name: str) -> None:
    """CONFIG_DB SWITCH_HASH|GLOBAL ecmp_hash_algorithm: SwitchOrch turns it into
    SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_ALGORITHM (after its capability check)."""
    base.docker("exec", _leaf(topo), "sonic-db-cli", "CONFIG_DB", "hset", "SWITCH_HASH|GLOBAL",
                "ecmp_hash_algorithm", name)


def _hget(topo, db: str, key: str, field: str) -> str | None:
    out = base.docker("exec", _leaf(topo), "sonic-db-cli", db, "hget", key, field).strip()
    return None if out in ("", "None") else out


def _overrides(topo) -> tuple[str | None, str | None]:
    """leaf1's override fields as they are: APPL_DB's ecmp_hash_seed, CONFIG_DB's
    ecmp_hash_algorithm (None: not there)."""
    return (_hget(topo, "APPL_DB", "SWITCH_TABLE:switch", "ecmp_hash_seed"),
            _hget(topo, "CONFIG_DB", "SWITCH_HASH|GLOBAL", "ecmp_hash_algorithm"))


def _restore_overrides(topo, before: tuple[str | None, str | None]) -> None:
    """Every table back at the platform's set through the same SAI attributes, then the two
    DB fields as they were before the test: a field that was not there is removed. The
    APPL_DB hdel is raw (a producer-state table: no notification, orchagent does not see
    it); the CONFIG_DB one reaches SwitchOrch, which keeps the algorithm it has (CRC), and
    table 0 is checked again after it."""
    seed, algo = before
    _set_switch_algorithm(topo, algo or "CRC")
    _set_switch_seed(topo, int(seed) if seed else ecmp.load_sets()[LEAF_PLATFORM]["seed"])
    wait_for(lambda: _table0(topo) == _expected_table0(LEAF_PLATFORM), 60, interval=2,
             what="leaf1 table 0 back at the platform's set")
    leaf = _leaf(topo)
    if seed is None:
        base.docker("exec", leaf, "sonic-db-cli", "APPL_DB", "hdel", "SWITCH_TABLE:switch",
                    "ecmp_hash_seed")
    if algo is None:
        base.docker("exec", leaf, "sonic-db-cli", "CONFIG_DB", "hdel", "SWITCH_HASH|GLOBAL",
                    "ecmp_hash_algorithm")
        time.sleep(3)
    assert _overrides(topo) == before
    assert _table0(topo) == _expected_table0(LEAF_PLATFORM)


def test_seed_change_moves_paths(mir_fabric):
    """ecmp_hash_seed 10 reaches eVPP through orchagent and
    SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_SEED (spec 5): table 0 keeps crc32c and its fields,
    with seed 10. 200 flows agree with the model at seed 10 (100 %), at least 20 % of them
    change member, and real traffic follows seed 10.

    Not "about 50 % by chance": a CRC's init value enters linearly, so for keys of one length
    (Alpha32's are all 13 bytes) a new seed XORs every flow's h with the same constant. With
    2 members (h % 2, the low bit) either every flow moves or none does; seeds 0x5a5a5a5a and
    10 move all 200. Only a member count that is not a power of two reshuffles flows."""
    members = _route_members(mir_fabric, 2)
    flows = _flows(seed=14)[:200]
    _restore_boot_hash(mir_fabric)
    before = _vpp_choices(mir_fabric, flows)
    _check_agreement(ALPHA, flows, before, members)
    db_before = _overrides(mir_fabric)
    try:
        _set_switch_seed(mir_fabric, 10)
        wait_for(lambda: _table0(mir_fabric) == _expected_table0(ALPHA, seed=10), 60,
                 interval=2, what="leaf1 table 0 at seed 10")
        assert _syslog(mir_fabric, "mirsw-hash: SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_SEED: "
                       "algo crc32c seed 0xa on ")
        after = _vpp_choices(mir_fabric, flows)
        _check_agreement(ALPHA, flows, after, members, seed=10)
        moved = sum(a["chosen"] != b["chosen"] for a, b in zip(after, before))
        print(f"\n{moved}/{len(flows)} flows changed member with seed 10")
        assert moved >= 0.2 * len(flows)
        _check_traffic(mir_fabric, ALPHA, _traffic_flows(30, seed=22), seed=10)
    finally:
        _restore_overrides(mir_fabric, db_before)


XOR_REFUSED = "value(SAI_HASH_ALGORITHM_XOR) is not supported"


def test_algorithm_override(mir_fabric):
    """CONFIG_DB SWITCH_HASH|GLOBAL ecmp_hash_algorithm CRC_CCITT reaches eVPP through
    SwitchOrch and SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_ALGORITHM (spec 5): table 0 gets
    crc16_ccitt with Alpha32's seed and fields kept, and 200 flows agree with the model's
    SAI_HASH_ALGORITHM_CRC_CCITT override. CRC again: crc32c.

    XOR: SwitchOrch refuses it before SAI, because SAI-VPP's capability lists CRC and
    CRC_CCITT only; the test waits for that refusal in syslog, then checks table 0 did not
    change. SAI-VPP's own NOT_SUPPORTED for XOR and the other algorithms (reached only by a
    direct SAI call: orchagent never sends them, and would abort on the failed set) is
    tested where SAI-VPP decides it, mirsw::HashTables::setAlgorithm, by
    mirswitch/semantic/tests/MirswHashTest.cpp (build/sonic/test-semantic.sh)."""
    members = _route_members(mir_fabric, 2)
    flows = _flows(seed=15)[:200]
    _restore_boot_hash(mir_fabric)
    db_before = _overrides(mir_fabric)
    ccitt = {p: ("crc16_ccitt", s, f) for p, (_, s, f) in _expected_table0(ALPHA).items()}
    try:
        _set_switch_algorithm(mir_fabric, "CRC_CCITT")
        wait_for(lambda: _table0(mir_fabric) == ccitt, 60, interval=2,
                 what="leaf1 table 0 at crc16_ccitt")
        rows = _vpp_choices(mir_fabric, flows)
        _check_agreement(ALPHA, flows, rows, members, algorithm="SAI_HASH_ALGORITHM_CRC_CCITT")
        refused = len(_syslog(mir_fabric, XOR_REFUSED))
        _set_switch_algorithm(mir_fabric, "XOR")
        wait_for(lambda: len(_syslog(mir_fabric, XOR_REFUSED)) > refused, 60, interval=2,
                 what="SwitchOrch's refusal of XOR in leaf1's syslog")
        assert _table0(mir_fabric) == ccitt
    finally:
        _restore_overrides(mir_fabric, db_before)


@pytest.mark.parametrize("platform", [ALPHA, BETA])
def test_agreement(mir_fabric, platform):
    """650 flows to h2's subnet (UDP, ICMP, TCP, non-first fragments): VPP's member is the
    model's for both platforms' hash sets, 100 %. The route's member count equals its
    bucket count."""
    members = _route_members(mir_fabric, 2)
    assert members == SPINE_PEERS
    flows = _flows()
    _set_hash(mir_fabric, platform)
    try:
        rows = _vpp_choices(mir_fabric, flows)
        assert {r["algo"] for r in rows} == {ecmp.load_sets()[platform]["algorithm"]}
        assert {r["members"] for r in rows} == {",".join(SPINE_PEERS)}
        assert {r["buckets"] for r in rows} == {str(len(members))}
        _check_agreement(platform, flows, rows, members)
        assert {r["chosen"] for r in rows} == set(SPINE_PEERS)  # both used
    finally:
        _restore_boot_hash(mir_fabric)


def test_algo_none_leaves_upstream(mir_fabric):
    """algo none: the test CLI reports upstream's choice (no h), and switching an algorithm
    on and off again gives back exactly upstream's choices."""
    _route_members(mir_fabric, 2)
    flows = _flows(seed=6)[:200]
    try:
        _set_hash(mir_fabric, None)
        before = _vpp_choices(mir_fabric, flows)
        assert all(r["algo"] == "none" and "h" not in r for r in before)
        _set_hash(mir_fabric, ALPHA)
        alpha = _vpp_choices(mir_fabric, flows)
        assert _active_tables(mir_fabric) == 2  # table 0, ip4 and ip6
        _set_hash(mir_fabric, None)
        assert _active_tables(mir_fabric) == 0  # back to byte-for-byte upstream
        after = _vpp_choices(mir_fabric, flows)
    finally:
        _restore_boot_hash(mir_fabric)
    assert [r["chosen"] for r in after] == [r["chosen"] for r in before]
    differ = sum(a["chosen"] != b["chosen"] for a, b in zip(alpha, before))
    print(f"\n{differ}/{len(flows)} flows take another member under Alpha32 than under "
          "upstream's hash")
    assert differ > 0  # the override really changed something


def test_agreement_after_member_loss(mir_fabric):
    """Spine1's link down on leaf1: agreement over the one remaining member; back up:
    agreement over both again (spec 4: re-sorted, h % new n)."""
    leaf = _leaf(mir_fabric)
    _route_members(mir_fabric, 2)
    flows = _flows(seed=7)[:300] + _flows(seed=7)[500:550]  # UDP and ICMP
    _set_hash(mir_fabric, ALPHA)
    try:
        base.docker("exec", leaf, "config", "interface", "shutdown", SPINE1_PORT)
        try:
            members = _route_members(mir_fabric, 1)
            assert members == ["10.0.0.4"]
            rows = wait_for(lambda: (lambda rs: rs if {r["buckets"] for r in rs} == {"1"} else False)(
                _vpp_choices(mir_fabric, flows[:5])), 120, interval=3,
                what="VPP: one bucket for h2's subnet")
            rows = _vpp_choices(mir_fabric, flows)
            assert {r["buckets"] for r in rows} == {"1"}
            _check_agreement(ALPHA, flows, rows, members)
            assert {r["chosen"] for r in rows} == {"10.0.0.4"}
        finally:
            base.docker("exec", leaf, "config", "interface", "startup", SPINE1_PORT)
        members = _route_members(mir_fabric, 2)
        wait_for(lambda: (lambda rs: rs if {r["buckets"] for r in rs} == {"2"} else False)(
            _vpp_choices(mir_fabric, flows[:5])), 180, interval=3, what="VPP: two buckets again")
        rows = _vpp_choices(mir_fabric, flows)
        assert {r["members"] for r in rows} == {",".join(SPINE_PEERS)}
        _check_agreement(ALPHA, flows, rows, members)
    finally:
        _restore_boot_hash(mir_fabric)


def _vpp_route(topo, prefix: str, paths: list[tuple[str, str]], add: bool = True,
               table: int = 0) -> None:
    """Add `prefix` via `paths`, or delete them (no paths: the whole route)."""
    args = ["ip", "route", "add" if add else "del", prefix]
    if table:
        args += ["table", str(table)]
    for nh, ifname in paths:
        args += ["via", nh, ifname]
    out = _vpp(topo, *args)
    assert "error" not in out.lower() and "unknown" not in out.lower(), out


@pytest.mark.parametrize("platform", [ALPHA, BETA])
def test_agreement_duplicate_members(mir_fabric, platform):
    """A VPP route whose paths repeat a next hop ([A, B, A], and A again via B's interface):
    eVPP dedups by address (spec 4.1), n = 2, and agrees with the model given the list with
    the duplicates. Upstream gives each path its own buckets, so here the bucket count is
    not the member count; it is printed."""
    _route_members(mir_fabric, 2)
    ifs = _spine_paths(mir_fabric)
    a, b = SPINE_PEERS
    paths = [(a, ifs[a]), (b, ifs[b]), (a, ifs[a]), (a, ifs[b])]
    _vpp_route(mir_fabric, DUP_PREFIX, paths)
    _set_hash(mir_fabric, platform)
    try:
        print(f"\n{_vpp(mir_fabric, 'show', 'ip', 'fib', DUP_PREFIX)}")
        flows = [ecmp.Flow(f.src_ip, f"10.77.0.{i % 250 + 1}", f.proto, f.src_port,
                           f.dst_port, f.fragment) for i, f in enumerate(_flows(seed=8))]
        rows = _vpp_choices(mir_fabric, flows)
        assert {r["members"] for r in rows} == {f"{a},{b}"}
        print(f"buckets {sorted({r['buckets'] for r in rows})} for {len(paths)} paths, 2 members")
        _check_agreement(platform, flows, rows, [p[0] for p in paths])
    finally:
        _restore_boot_hash(mir_fabric)
        _vpp_route(mir_fabric, DUP_PREFIX, [], add=False)


@pytest.mark.parametrize("platform", [ALPHA, BETA])
def test_agreement_numeric_sort_three_members(mir_fabric, platform):
    """Three IPv4 members where string order is not numeric order (10.0.0.10 vs 10.0.0.9),
    so h % 3 over a 4-bucket LB: VPP agrees with the model."""
    _route_members(mir_fabric, 2)
    ifs = _spine_paths(mir_fabric)
    a, b = SPINE_PEERS
    paths = [("10.0.0.10", ifs[a]), ("10.0.0.9", ifs[a]), ("10.0.0.5", ifs[b])]
    _vpp_route(mir_fabric, SORT_PREFIX, paths)
    _set_hash(mir_fabric, platform)
    try:
        flows = [ecmp.Flow(f.src_ip, f"10.78.0.{i % 250 + 1}", f.proto, f.src_port,
                           f.dst_port, f.fragment) for i, f in enumerate(_flows(seed=9))]
        rows = _vpp_choices(mir_fabric, flows)
        assert {r["members"] for r in rows} == {"10.0.0.5,10.0.0.9,10.0.0.10"}
        _check_agreement(platform, flows, rows, [p[0] for p in paths])
        assert {r["chosen"] for r in rows} == {"10.0.0.5", "10.0.0.9", "10.0.0.10"}
    finally:
        _restore_boot_hash(mir_fabric)
        _vpp_route(mir_fabric, SORT_PREFIX, [], add=False)


@pytest.mark.parametrize("platform", [ALPHA, BETA])
def test_agreement_three_to_two_members(mir_fabric, platform):
    """Member loss where h % n really re-sorts (spec 4): the three-member route loses its
    middle member (10.0.0.9), the LB shrinks from 4 buckets to 2 in place, and VPP agrees
    with the model over the two left; the member back: agreement over three again."""
    _route_members(mir_fabric, 2)
    ifs = _spine_paths(mir_fabric)
    a, b = SPINE_PEERS
    paths = [("10.0.0.10", ifs[a]), ("10.0.0.9", ifs[a]), ("10.0.0.5", ifs[b])]
    _vpp_route(mir_fabric, SORT_PREFIX, paths)
    _set_hash(mir_fabric, platform)
    try:
        flows = [ecmp.Flow(f.src_ip, f"10.78.0.{i % 250 + 1}", f.proto, f.src_port,
                           f.dst_port, f.fragment) for i, f in enumerate(_flows(seed=11))]
        rows = _vpp_choices(mir_fabric, flows)
        assert {r["members"] for r in rows} == {"10.0.0.5,10.0.0.9,10.0.0.10"}
        lb = {r["lb"] for r in rows}
        _check_agreement(platform, flows, rows, [p[0] for p in paths])

        _vpp_route(mir_fabric, SORT_PREFIX, [paths[1]], add=False)  # one path only
        rows = _vpp_choices(mir_fabric, flows)
        assert {r["members"] for r in rows} == {"10.0.0.5,10.0.0.10"}
        assert {r["buckets"] for r in rows} == {"2"}
        print(f"\nLB {sorted(lb)} -> {sorted({r['lb'] for r in rows})} after the path delete")
        _check_agreement(platform, flows, rows, ["10.0.0.10", "10.0.0.5"])
        assert {r["chosen"] for r in rows} == {"10.0.0.5", "10.0.0.10"}

        _vpp_route(mir_fabric, SORT_PREFIX, [paths[1]])
        rows = _vpp_choices(mir_fabric, flows)
        assert {r["members"] for r in rows} == {"10.0.0.5,10.0.0.9,10.0.0.10"}
        _check_agreement(platform, flows, rows, [p[0] for p in paths])
    finally:
        _restore_boot_hash(mir_fabric)
        _vpp_route(mir_fabric, SORT_PREFIX, [], add=False)


def test_table_isolation_and_table_delete(mir_fabric):
    """Per-table config: table 10 with Alpha32 next to table 0 with none. Table 10's flows
    follow the model, table 0's stay upstream's (same choices as before table 10 was set).
    A set that cannot apply to every protocol asked for changes nothing; a seed over 32 bits
    is refused. Deleting table 10 drops its config, and a new table 10 starts with none."""
    leaf = _leaf(mir_fabric)
    _route_members(mir_fabric, 2)
    ifs = _spine_paths(mir_fabric)
    a, b = SPINE_PEERS
    try:
        _set_hash(mir_fabric, None)
        flows0 = _flows(seed=12)[:200]
        before0 = _vpp_choices(mir_fabric, flows0)
        _vpp(mir_fabric, "ip", "table", "add", str(VRF_TABLE))
        try:
            _vpp_route(mir_fabric, VRF_PREFIX, [(a, ifs[a]), (b, ifs[b])], table=VRF_TABLE)
            _set_hash(mir_fabric, ALPHA, VRF_TABLE, "ip4")
            show = _vpp(mir_fabric, "show", "mirsw", "flow-hash")
            print(f"\n{show}")
            assert _active_tables(mir_fabric) == 1 and f"ip4 table {VRF_TABLE} " in show, show

            flows10 = [ecmp.Flow(f.src_ip, f"10.79.0.{i % 250 + 1}", f.proto, f.src_port,
                                 f.dst_port, f.fragment) for i, f in enumerate(_flows(seed=13))]
            rows10 = _vpp_choices(mir_fabric, flows10, table=VRF_TABLE)
            assert {r["algo"] for r in rows10} == {"crc32c"}
            assert {r["members"] for r in rows10} == {f"{a},{b}"}
            _check_agreement(ALPHA, flows10, rows10, SPINE_PEERS)

            rows0 = _vpp_choices(mir_fabric, flows0)
            assert all(r["algo"] == "none" and "h" not in r for r in rows0)
            assert [r["chosen"] for r in rows0] == [r["chosen"] for r in before0]

            # all or nothing: no ip6 table 10, so `algo none` for both protocols changes nothing
            out = base.docker("exec", leaf, "vppctl", "set", "mirsw", "flow-hash", "table",
                              str(VRF_TABLE), "algo", "none", check=False)
            assert "ip6 table" in out, out
            assert _active_tables(mir_fabric) == 1
            out = base.docker("exec", leaf, "vppctl", "set", "mirsw", "flow-hash", "table",
                              str(VRF_TABLE), "ip4", "algo", "crc32c", "seed", "0x1ffffffff",
                              check=False)
            assert "32 bits" in out, out
            assert "seed 0x5a5a5a5a" in _vpp(mir_fabric, "show", "mirsw", "flow-hash")
        finally:
            _vpp(mir_fabric, "ip", "table", "del", str(VRF_TABLE))
        assert _active_tables(mir_fabric) == 0  # the table's config went with it
        _vpp(mir_fabric, "ip", "table", "add", str(VRF_TABLE))
        try:
            assert _active_tables(mir_fabric) == 0  # a reused fib_index does not inherit it
        finally:
            _vpp(mir_fabric, "ip", "table", "del", str(VRF_TABLE))
    finally:
        _restore_boot_hash(mir_fabric)


@pytest.mark.parametrize("platform", [ALPHA, BETA])
def test_agreement_ipv6(mir_fabric, platform):
    """IPv6 (spec 2.1, 16-byte addresses; 4.2, 128-bit numeric sort: fd00:9::9 before
    fd00:9::10): a VPP route over three IPv6 next hops."""
    _route_members(mir_fabric, 2)
    ifs = _spine_paths(mir_fabric)
    a, b = SPINE_PEERS
    nhs = ["fd00:9::10", "fd00:9::9", "fd00:9::2"]
    paths = [(nhs[0], ifs[a]), (nhs[1], ifs[b]), (nhs[2], ifs[a])]
    _vpp_route(mir_fabric, V6_PREFIX, paths)
    _set_hash(mir_fabric, platform)
    try:
        rnd = random.Random(10)
        flows = [ecmp.Flow(f"fd00:11::{rnd.randint(1, 0xffff):x}", f"fd00:77::{rnd.randint(1, 0xffff):x}",
                           proto, rnd.randint(1, 65535), rnd.randint(1, 65535))
                 for proto in (17,) * 200 + (6,) * 50 + (58,) * 50]
        rows = _vpp_choices(mir_fabric, flows)
        assert {r["members"] for r in rows} == {"fd00:9::2,fd00:9::9,fd00:9::10"}
        _check_agreement(platform, flows, rows, nhs)
    finally:
        _restore_boot_hash(mir_fabric)
        _vpp_route(mir_fabric, V6_PREFIX, [], add=False)


def _tables_with_set(topo) -> dict[tuple[str, int], tuple[str, int, str]]:
    out = _vpp(topo, "show", "mirsw", "flow-hash")
    return {(p, int(t)): (a, int(s, 16), f) for p, t, a, s, f in re.findall(
        r"(ip[46]) table (\d+) \(fib-index \d+\): algo (\S+) seed (0x[0-9a-f]+) fields (\S+)",
        out)}


def _wait_tables(topo, count: int, want: tuple[str, int, str], what: str):
    """`count` (protocol, table) rows in `show mirsw flow-hash`, all with set `want`."""
    return wait_for(lambda: (lambda t: t if len(t) == count and set(t.values()) == {want}
                             else False)(_tables_with_set(topo)), 90, interval=3, what=what)


def test_vrf_table_gets_the_set(mir_fabric):
    """A SONiC VRF (`config vrf add`) makes SAI-VPP create a VPP table for the new virtual
    router (vpp_add_ip_vrf), and that table gets leaf1's platform set too, both protocols.

    With the VRF table there, the SAI overrides replace the set on every table (spec 5):
    seed 10, then CRC_CCITT, each on table 0 and the VRF's, ip4 and ip6, and SAI-VPP logs
    both tables. A second VRF created after the overrides gets the overridden set, not the
    platform's. (A replace that VPP refuses on one table rolls the others back; that is
    not reachable here without breaking eVPP, and orchagent would abort on the failed set,
    so it is tested in mirsw::HashTables, MirswHashTest.RefusedTableRollsBack.)
    `config vrf del` removes the tables and their config (eVPP frees it with the table)."""
    leaf = _leaf(mir_fabric)
    _restore_boot_hash(mir_fabric)
    db_before = _overrides(mir_fabric)
    algo, seed, fields = _expected_table0(LEAF_PLATFORM)["ip4"]
    vrfs = []
    try:
        base.docker("exec", leaf, "config", "vrf", "add", "Vrf_t4")
        vrfs.append("Vrf_t4")
        got = _wait_tables(mir_fabric, 4, (algo, seed, fields), "a VRF table with the platform set")
        print(f"\n{got}")
        tables = {t for _, t in got}
        assert 0 in tables and len(tables) == 2, got
        vrf_table = max(tables)
        assert _syslog(mir_fabric, f"mirsw-hash: VRF table {vrf_table}: algo {algo}")

        _set_switch_seed(mir_fabric, 10)
        _wait_tables(mir_fabric, 4, (algo, 10, fields), "seed 10 on table 0 and the VRF's")
        assert _syslog(mir_fabric, "mirsw-hash: SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_SEED: "
                       f"algo {algo} seed 0xa on 2 table(s)")
        _set_switch_algorithm(mir_fabric, "CRC_CCITT")
        _wait_tables(mir_fabric, 4, ("crc16_ccitt", 10, fields),
                     "crc16_ccitt on table 0 and the VRF's")
        assert _syslog(mir_fabric, "mirsw-hash: SAI_SWITCH_ATTR_ECMP_DEFAULT_HASH_ALGORITHM: "
                       "algo crc16_ccitt seed 0xa on 2 table(s)")

        base.docker("exec", leaf, "config", "vrf", "add", "Vrf_t4b")
        vrfs.append("Vrf_t4b")
        got = _wait_tables(mir_fabric, 6, ("crc16_ccitt", 10, fields),
                           "the second VRF's table with the overridden set")
        print(got)
        assert len({t for _, t in got}) == 3, got
    finally:
        for vrf in reversed(vrfs):
            base.docker("exec", leaf, "config", "vrf", "del", vrf, check=False)
        _restore_overrides(mir_fabric, db_before)
    wait_for(lambda: set(_tables_with_set(mir_fabric)) == {("ip4", 0), ("ip6", 0)}, 90,
             interval=3, what="the VRF tables gone with their config")


SYNCD_INIT_FAILED = "Runtime error during syncd init"


@pytest.mark.last_in_module
def test_unknown_platform_falls_back_loudly(mir_fabric):
    """Runs last (tests/conftest.py, last_in_module): it restarts leaf1's syncd. With /etc/mirswitch/platform naming a platform
    the hash-set file does not have, the new syncd's SAI-VPP logs "mirsw-hash: no hash set
    for ..." at switch create and puts table 0 back to algo none (VPP's default), instead of
    keeping the first syncd's set. (An unknown platform in the EEPROM itself never gets this
    far: the ONIE step refuses to boot it.)

    This SONiC cannot restart syncd alone (test_semantic.test_syncd_restart_or_redeploy_keeps_tables:
    the new syncd's hard reinit fails later, on a router interface VPP still has), so only
    the switch-create step is checked, and the fabric is left for the module's destroy."""
    leaf = _leaf(mir_fabric)
    assert _table0(mir_fabric) == _expected_table0(LEAF_PLATFORM)
    base.docker("exec", leaf, "cp", "/etc/mirswitch/platform", "/etc/mirswitch/platform.t4")
    try:
        base.docker("exec", leaf, "sh", "-c", f"echo {GAMMA} > /etc/mirswitch/platform")
        base.docker("exec", leaf, "supervisorctl", "restart", "syncd")
        line = f"mirsw-hash: no hash set for {GAMMA}, using VPP default"
        lines = wait_for(lambda: _syslog(mir_fabric, line), 120, interval=3,
                         what=f"'{line}' in leaf1's syslog")
        print(f"\n{lines[-1]}")
        out = wait_for(lambda: (lambda o: o if "0 table(s) with an algorithm" in o else False)(
            _vpp(mir_fabric, "show", "mirsw", "flow-hash")), 60, interval=2,
            what="leaf1: no table with an algorithm")
        print(out)
        assert _table0(mir_fabric) == {}
        failed = _syslog(mir_fabric, SYNCD_INIT_FAILED)
        print(f"syncd init after the restart: {'failed (expected on this SONiC)' if failed else 'no failure logged'}")
    finally:
        base.docker("exec", leaf, "mv", "/etc/mirswitch/platform.t4", "/etc/mirswitch/platform",
                    check=False)
