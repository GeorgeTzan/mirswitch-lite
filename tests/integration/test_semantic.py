"""Semantic adaptor on platform mir: SAI-VPP patched by patches/sairedis/series.

Run on the lab VM after build/sonic/build-mir.sh:
    .venv/bin/pytest -m integration tests/integration/test_semantic.py -v

These tests always deploy fabric-mir.yml on platform mir, whatever --platform says: the
adaptor exists only there.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mlab import cli, sai
from mlab.runtime import base, get_runtime, mir
from mlab.topo import load_topology

# the basic fabric checks, reused as they are (tests/integration is on sys.path under pytest)
from test_fabric import active_next_hops, selected_route, wait_for

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
FABRIC_MIR = REPO / "lab" / "topo" / "fabric-mir.yml"
BANNER = "mirsw-semantic: enabled"
PLATFORM = "mir"
LEAF = "leaf1"
H2_SUBNET = "192.168.12.0/24"
SPINE_PEERS = ["10.0.0.0", "10.0.0.4"]  # leaf1's /31 peers: spine1:0 and spine2:0
SPINE1_PEER, SPINE1_PORT = "10.0.0.0", "Ethernet0"  # leaf1:0 <-> spine1:0, 10.0.0.0/31
DEFAULT_TCAM = 4096  # lab/images/mirswitch/semantic.json
TCAM_ROUTES = [f"10.200.{k}.0/24" for k in range(1, 6)]


def _mlab(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "mlab", *args, "--topo", str(FABRIC_MIR)],
                          capture_output=True, text=True, check=False, cwd=REPO)


def _deploy() -> None:
    p = _mlab("deploy", "--platform", PLATFORM)
    assert p.returncode == 0, f"deploy failed:\n{p.stdout}\n{p.stderr}"


@pytest.fixture(scope="module")
def mir_fabric():
    topo = load_topology(str(FABRIC_MIR))
    try:
        _deploy()
        yield topo
    finally:
        _mlab("destroy", "--platform", PLATFORM)


def _leaf(topo) -> str:
    return cli.cname(topo, PLATFORM, LEAF)


def _converged(topo) -> None:
    """leaf1 has h2's subnet over both spines, and h1 reaches h2."""
    rt = get_runtime(PLATFORM, topo.name)
    wait_for(lambda: selected_route(rt, topo, PLATFORM), 240, what="leaf1: 2 next hops for h2")
    h1 = cli.cname(topo, PLATFORM, "h1")
    wait_for(lambda: (lambda o: o if " 0% packet loss" in o else False)(
        base.docker("exec", h1, "ping", "-c", "3", "-W", "2", "192.168.12.10", check=False)),
        120, what="h1 -> h2 ping with 0% loss")


def _tables(topo) -> dict:
    return sai.tables(topo, PLATFORM, LEAF)


def _stable_tables(topo, settle: float = 6.0) -> dict:
    """tables.json once `used` and `parked` stopped changing for `settle` s (it is written at
    most every 200 ms, after the change)."""
    deadline = time.monotonic() + 120
    last, since = None, time.monotonic()
    while time.monotonic() < deadline:
        t = _tables(topo)
        key = (t["used"], t["parked"], len(t["nexthops"]), len(t["groups"]))
        if key != last:
            last, since = key, time.monotonic()
        elif time.monotonic() - since >= settle:
            return t
        time.sleep(1)
    pytest.fail(f"leaf1's tables did not settle in 120 s (last used/parked/nh/groups: {last})")


def _h2_entry(t: dict) -> dict | bool:
    """leaf1's prefix entry for h2's subnet, if it points at a group of the 2 spine peers."""
    nexthops = {n["index"]: n for n in t["nexthops"]}
    groups = {g["id"]: g for g in t["groups"]}
    for p in t["prefixes"]:
        if p["prefix"] == H2_SUBNET and p["vrf"] == 0 and p.get("group") in groups:
            members = groups[p["group"]]["members"]
            ips = sorted(nexthops[m["nh_index"]]["ip"] for m in members)
            if ips == SPINE_PEERS:
                return {"prefix": p, "members": members, "ips": ips}
    return False


def _appl_route(topo, prefix: str, nexthop: str | None = None, ifname: str | None = None) -> None:
    """Set (with nexthop) or delete a route in leaf1's APPL_DB ROUTE_TABLE, as fpmsyncd does.

    `config route add` cannot be used: it only reaches CONFIG_DB. bgpcfgd turns it into
    `ip route ...` for vtysh, and FRR 10 applies static routes through mgmtd, which this
    image does not run ("mgmtd is not running"), so the route never reaches zebra. Writing
    where fpmsyncd writes takes the same path from orchagent on."""
    code = ("from swsscommon import swsscommon as s\n"
            "t = s.ProducerStateTable(s.DBConnector('APPL_DB', 0), 'ROUTE_TABLE')\n")
    if nexthop is None:
        code += f"t._del({prefix!r})\n"
    else:
        code += (f"t.set({prefix!r}, s.FieldValuePairs([('nexthop', {nexthop!r}), "
                 f"('ifname', {ifname!r}), ('protocol', 'static')]))\n")
    base.docker("exec", _leaf(topo), "python3", "-c", code)


def _in_vpp(topo, prefix: str) -> bool:
    out = base.docker("exec", _leaf(topo), "vppctl", "show", "ip", "fib", prefix)
    return any(line.startswith(f"{prefix} fib:") for line in out.splitlines())


def _log(topo) -> list[dict]:
    return sai.log(topo, PLATFORM, LEAF, tail=10000)


def _sai_text(prefix: str) -> str:
    return f"ROUTE_ENTRY {prefix}"


def test_image_carries_the_patched_sairedis():
    """The image's build info names the series' patches (build-mir.sh step 5)."""
    info = base.docker("run", "--rm", "--entrypoint", "cat", mir.IMAGE,
                       "/usr/share/mirswitch/sairedis-build-info")
    assert "0000-mirsw-version-banner.patch" in info, info
    assert "0001-mirsw-semantic-adaptor-hooks.patch" in info, info
    assert "ShadowFib.cpp" in info and "Introspect.cpp" in info, info


def test_banner_in_syncd_log(mir_fabric):
    """After `deploy --platform mir`, spine1's syslog has the banner that the patched SAI-VPP
    logs when syncd creates the switch: the running syncd is ours."""
    name = f"{mir_fabric.name}-mir-spine1"
    deadline = time.monotonic() + 240
    lines = ""
    while time.monotonic() < deadline:
        lines = base.docker("exec", name, "sh", "-c",
                            f"grep -a -F '{BANNER}' /var/log/syslog || true", check=False).strip()
        if lines:
            break
        time.sleep(3)
    assert lines, f"no '{BANNER}' in {name}:/var/log/syslog within 240 s"
    assert all("syncd" in l for l in lines.splitlines()), lines
    print(f"\n{lines}")


def test_tables_reflect_fabric(mir_fabric):
    """leaf1's shadow tables hold h2's subnet as one TCAM entry pointing at a group of two
    next-hop table entries, the spine /31 peers (Fig. 6's two-level form)."""
    _converged(mir_fabric)
    entry = wait_for(lambda: _h2_entry(_tables(mir_fabric)), 60,
                     what=f"leaf1 tables: {H2_SUBNET} -> group of {SPINE_PEERS}")
    assert len(entry["members"]) == 2
    t = _tables(mir_fabric)
    assert t["used"] == len(t["prefixes"]) and t["capacity"] == DEFAULT_TCAM
    # IPv6 takes TCAM entries too: orchagent's default ::/0 (drop) is in the table
    v6 = [p for p in t["prefixes"] if ":" in p["prefix"]]
    print(f"\nIPv6 entries: {v6}")
    assert any(p["prefix"] == "::/0" for p in v6), v6
    print(f"\n{json.dumps(entry, indent=1)}\nused {t['used']} of {t['capacity']}, parked {t['parked']}")


def test_log_maps_route_to_one_vpp_add(mir_fabric):
    """The SAI request that made h2's subnet an ECMP route is logged with the one VPP route
    op it became: one Add with both paths."""
    _converged(mir_fabric)
    mine = [e for e in _log(mir_fabric) if e["sai"] == f"create {_sai_text(H2_SUBNET)}"]
    assert mine, f"no 'create {_sai_text(H2_SUBNET)}' in leaf1's sai2vpp log"
    for e in mine:
        print(f"\n{json.dumps(e)}")
    two = [e for e in mine if e["status"] == "Ok" and len(e["vpp"]) == 1
           and e["vpp"][0]["kind"] == "Add" and e["vpp"][0]["prefix"] == H2_SUBNET
           and sorted(p["ip"] for p in e["vpp"][0]["paths"]) == SPINE_PEERS]
    assert two, f"no create of {H2_SUBNET} logged as exactly one Add with paths {SPINE_PEERS}"


def test_tcam_full_refuses_and_reports(mir_fabric):
    """With the TCAM 2 entries short of full, of 5 new routes 2 go in and 3 are refused with
    SAI_STATUS_TABLE_FULL: absent from VPP, TableFull in the log, and orchagent sees it."""
    _converged(mir_fabric)
    leaf = _leaf(mir_fabric)
    before = _stable_tables(mir_fabric)
    used = before["used"]
    since = time.time()
    sai.set_capacity(mir_fabric, PLATFORM, LEAF, used + 2)
    try:
        for prefix in TCAM_ROUTES:
            _appl_route(mir_fabric, prefix, SPINE1_PEER, SPINE1_PORT)

        def decided() -> list[dict] | bool:
            mine = [e for e in _log(mir_fabric) if e["ts"] >= since * 1000
                    and e["sai"] in {f"create {_sai_text(p)}" for p in TCAM_ROUTES}]
            seen = {e["sai"] for e in mine}
            return mine if len(seen) == len(TCAM_ROUTES) else False

        mine = wait_for(decided, 120, interval=2, what="a logged create for each of the 5 routes")
        time.sleep(3)  # VPP is programmed before the log line; settle anyway
        present = [p for p in TCAM_ROUTES if _in_vpp(mir_fabric, p)]
        absent = [p for p in TCAM_ROUTES if p not in present]
        full = sorted({e["sai"].split()[-1] for e in mine if e["status"] == "TableFull"})
        ok = sorted({e["sai"].split()[-1] for e in mine if e["status"] == "Ok"})
        print(f"\ncapacity {used + 2} (used {used}); in VPP: {present}; absent: {absent}")
        print(f"log: Ok {ok}; TableFull {full} "
              f"({sum(e['status'] == 'TableFull' for e in mine)} TableFull lines incl. retries)")
        assert len(present) == 2, present
        assert ok == sorted(present)
        assert full == sorted(absent) and len(full) == 3
        for e in mine:
            if e["status"] == "TableFull":
                assert e["vpp"] == [], e  # refused: no VPP op
        t = _stable_tables(mir_fabric)
        assert t["used"] == used + 2 and t["capacity"] == used + 2

        # orchagent's handling of the TABLE_FULL answers (its exact text is in the report)
        syslog = base.docker("exec", leaf, "sh", "-c",
                             "grep -a '#orchagent' /var/log/syslog | grep -a -E '10\\.200\\.|TABLE_FULL|table full|TableFull' || true",
                             check=False)
        lines = [l for l in syslog.splitlines() if any(p in l for p in absent) or "FULL" in l.upper()]
        print("orchagent:\n" + "\n".join(lines[-12:]))
        assert any(any(p in l for p in absent) for l in lines), "orchagent logged nothing for the refused routes"
    finally:
        # capacity first: the deletes are requests, and every request re-reads it (the
        # refused routes may go in on orchagent's next retry; the deletes take them out)
        sai.set_capacity(mir_fabric, PLATFORM, LEAF, DEFAULT_TCAM)
        for prefix in TCAM_ROUTES:
            _appl_route(mir_fabric, prefix)
    after = wait_for(lambda: (lambda t: t if t["used"] == used and t["capacity"] == DEFAULT_TCAM else False)(
        _tables(mir_fabric)), 120, what=f"leaf1 back to {used} used of {DEFAULT_TCAM} after the deletes")
    assert not any(_in_vpp(mir_fabric, p) for p in TCAM_ROUTES)
    assert after["capacity"] == DEFAULT_TCAM


def test_ecmp_still_works(mir_fabric):
    """The test_fabric checks on mir: leaf1 has both spines for h2's subnet, h1 pings h2."""
    rt = get_runtime(PLATFORM, mir_fabric.name)
    route = wait_for(lambda: selected_route(rt, mir_fabric, PLATFORM), 240, what="leaf1: 2 next hops")
    assert route["protocol"] == "bgp"
    assert active_next_hops(route) == set(SPINE_PEERS)
    h1 = cli.cname(mir_fabric, PLATFORM, "h1")
    out = wait_for(lambda: (lambda o: o if " 0% packet loss" in o else False)(
        base.docker("exec", h1, "ping", "-c", "3", "-W", "2", "192.168.12.10", check=False)),
        60, what="h1 -> h2 ping with 0% loss")
    assert " 0% packet loss" in out


FAULT_PATH = "/etc/mirswitch/semantic-fault"  # read by SwitchVppSemantic.cpp mirswUpstreamCall
FAULT_ROUTE = "10.201.1.0/24"


def test_upstream_exception_rolls_back(mir_fabric):
    """An exception thrown by upstream's handler is a failed request: the shadow tables are
    put back (no TCAM entry leaks), VPP has nothing, and a later create of the same route
    goes in. The throw is injected by listing the request in FAULT_PATH."""
    _converged(mir_fabric)
    leaf = _leaf(mir_fabric)
    before = _stable_tables(mir_fabric)
    request = f"create {_sai_text(FAULT_ROUTE)}"
    since = time.time()
    base.copy_text(leaf, request + "\n", FAULT_PATH)
    try:
        _appl_route(mir_fabric, FAULT_ROUTE, SPINE1_PEER, SPINE1_PORT)
        failed = wait_for(lambda: [e for e in _log(mir_fabric) if e["ts"] >= since * 1000
                                   and e["sai"] == request] or False,
                          120, interval=2, what=f"a logged '{request}'")
        print(f"\n{json.dumps(failed)}")
        assert all(e["status"] == "Error" and e["vpp"] == [] for e in failed), failed
        t = _stable_tables(mir_fabric)
        assert t["used"] == before["used"] and t["parked"] == before["parked"], (before["used"], t["used"])
        assert all(p["prefix"] != FAULT_ROUTE for p in t["prefixes"])
        assert not _in_vpp(mir_fabric, FAULT_ROUTE)
        threw = base.docker("exec", leaf, "sh", "-c",
                            f"grep -a -E 'mirsw-semantic: upstream create .* threw|Encountered failure in create operation|Failed to create route {FAULT_ROUTE}' "
                            "/var/log/syslog | tail -4 || true", check=False)
        print(threw)
        assert "threw: injected fault" in threw, threw

        # without the fault the same route goes in: nothing of the failed create is left
        base.docker("exec", leaf, "rm", "-f", FAULT_PATH)
        since = time.time()
        _appl_route(mir_fabric, FAULT_ROUTE, SPINE1_PEER, SPINE1_PORT)
        ok = wait_for(lambda: [e for e in _log(mir_fabric) if e["ts"] >= since * 1000
                               and e["sai"] == request and e["status"] == "Ok"] or False,
                      120, interval=2, what=f"'{request}' Ok without the fault")
        print(json.dumps(ok))
        wait_for(lambda: _in_vpp(mir_fabric, FAULT_ROUTE), 30, interval=2, what=f"{FAULT_ROUTE} in VPP")
        assert _stable_tables(mir_fabric)["used"] == before["used"] + 1
    finally:
        base.docker("exec", leaf, "rm", "-f", FAULT_PATH, check=False)
        _appl_route(mir_fabric, FAULT_ROUTE)
    wait_for(lambda: (lambda t: t if t["used"] == before["used"] else False)(_tables(mir_fabric)), 120,
             what=f"leaf1 back to {before['used']} used")
    assert not _in_vpp(mir_fabric, FAULT_ROUTE)


SYNCD_INIT_FAILED = "Runtime error during syncd init"


def test_syncd_restart_or_redeploy_keeps_tables(mir_fabric):
    """After a syncd restart, or (on this SONiC, always) after the full redeploy the test falls
    back to, leaf1's tables hold what they held before and h1 still reaches h2. Renamed
    (was test_syncd_restart_rebuilds_tables): a pass does NOT prove "rebuilt without doubling",
    because the redeploy starts a fresh syncd.

    The pinned SONiC cannot restart syncd alone in this container: the new syncd does a hard
    reinit from ASIC_DB, which fails on the VLAN router interface because VPP still has it
    from the first syncd ("Runtime error during syncd init: ... failed to create object
    SAI_OBJECT_TYPE_ROUTER_INTERFACE"). It then asks orchagent to shut down (which orchagent
    ignores) and serves restart queries only, so the data plane stays broken. The test
    records that, and checks the same thing after a full redeploy (mlab has no per-switch
    redeploy: deploy rebuilds the fabric). A redeploy starts a fresh syncd, so it cannot show
    a doubling: the rebuild-without-doubling risk is not exercised on this SONiC.

    "Rebuilt" is only accepted from a tables.json written after the restart: the old
    process's file stays until the new syncd writes its own."""
    _converged(mir_fabric)
    leaf = _leaf(mir_fabric)
    before = _stable_tables(mir_fabric)
    print(f"\nbefore: used {before['used']}, parked {before['parked']}")

    tables_path = f"{sai.SEMANTIC_DIR}/{sai.TABLES_FILE}"
    restarted_at = int(base.docker("exec", leaf, "date", "+%s").strip())
    base.docker("exec", leaf, "supervisorctl", "restart", "syncd")
    started = time.monotonic()
    outcome = None
    while time.monotonic() - started < 120 and outcome is None:
        time.sleep(5)
        failed = base.docker("exec", leaf, "sh", "-c",
                             f"grep -a -F '{SYNCD_INIT_FAILED}' /var/log/syslog | tail -1 || true",
                             check=False).strip()
        if failed:
            outcome = ("init failed", failed)
            break
        # the new syncd's start (supervisorctl restart stops the old one first) and the file's
        # mtime. Start = now - elapsed seconds (ps etimes), not the mtime of /proc/<pid>: that
        # is set when the inode is first looked up, not at process start.
        stamps = base.docker("exec", leaf, "sh", "-c",
                             f"p=$(pgrep -xo syncd) && echo $(( $(date +%s) - $(ps -o etimes= -p $p) )) "
                             f"$(stat -c %Y {tables_path})",
                             check=False).split()
        if len(stamps) != 2 or not all(s.isdigit() for s in stamps) or int(stamps[0]) < restarted_at \
                or int(stamps[1]) < int(stamps[0]):
            continue  # no new syncd yet, or still the old syncd's tables
        try:
            t = _tables(mir_fabric)
        except Exception:  # noqa: BLE001 - tables.json being replaced
            continue
        if t["used"] == before["used"] and _h2_entry(t):
            outcome = ("rebuilt", t)
    print(f"syncd restart alone: {outcome[0] if outcome else 'nothing within 120 s'}")
    if outcome and outcome[0] == "init failed":
        print(outcome[1])

    if not (outcome and outcome[0] == "rebuilt"):
        # the fallback: the same checks after a full redeploy
        _deploy()

    _converged(mir_fabric)
    after = _stable_tables(mir_fabric)
    print(f"after: used {after['used']}, parked {after['parked']}")
    assert after["used"] == before["used"], (before["used"], after["used"])
    assert _h2_entry(after)
    assert re.search(r"^\d+$", str(after["capacity"]))
