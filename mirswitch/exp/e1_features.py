"""E1: feature checklist (paper §4.1.1, Table 2; full lists in App. B, Tables 5-7).

Each row of FEATURES is checked live on one platform and gives {name, pass, evidence}:
pass True/False is measured; None means not attempted (warm reboot) or
skipped (the VLAN row in quick mode). The paper's values for MirSwitch, SONiC-vs and
SONiC-bmv2 are quoted in PAPER (never measured here); markdown_table() prints them in
columns headed "paper: ...".

Labs:
- "fabric": lab/topo/e1.yml (e1-mir.yml on platforms with MirLab hardware): the 2x2 fabric
  with BFD 100 ms x 3 (E6's) and IPv6 next to IPv4 on every link and host (an IPv6 BGP
  session per switch link). BGP, BFD, IPv4/IPv6, platform commands, syseeprom, SFP,
  fan/PSU, breakout and drop counters are checked on it.
- "vlan": lab/topo/vlan.yml (vlan-mir.yml): the three VLANIF cases.
- None: from files (the latest full E5 run) or nothing to deploy (warm reboot).

Drop counters: `show dropcounters counts` must run (rc 0), and a counter of leaf1's
host-facing port must grow after TTL_PKTS TTL=1 packets from h1 to h2 (they expire at
leaf1), by at least half of them more than the same counter grew in an idle window of the
same length. The counter is a configured drop counter with reason TTL when the platform's
`show dropcounters capabilities` offers TTL, else the port's RX_DROPS.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from mlab import cli, configgen
from mlab.exp import common
from mlab.runtime import uses_hardware
from mlab.runtime.base import docker
from mlab.topo import load_topology

EXP = "e1_features"
LEAF, HOST_A, HOST_B = "leaf1", "h1", "h2"
WAIT_S = 300  # BGP (both families) and BFD after deploy
PMON_WAIT_S = 120  # pmon daemons fill STATE_DB after boot (thermalctld polls every 10 s on mir)
TTL_PKTS = 50
DROP_SETTLE_S = 4.0  # > 2 port counter polls (1 s)
MLAB_DROP = "MLAB_TTL"
VLANS = {"1002": "192.168.12.1/24", "1003": "192.168.13.1/24"}
RAW: list[str] = []  # every command and its output during a run (raw.txt)


@dataclass(frozen=True)
class Feature:
    name: str
    paper_row: str  # the paper's row this is compared with ("" if it has none)
    check: Callable  # (topo, platform) -> (pass: bool | None, evidence: str)
    lab: str | None = "fabric"  # "fabric", "vlan" or None (no deploy)


# The paper's values (quoted, not measured): MirSwitch, SONiC-vs, SONiC-bmv2; None = no such
# row in Tables 2/5/6/7. Page: Table 2 on p. 1661, Tables 5-7 on p. 1667 (App. B).
PAPER: dict[str, tuple] = {
    "BGP": (True, True, True, "Table 2 / Table 5 \"BGP\""),
    "BFD": (True, True, True, "Table 5 \"BFD\""),
    "IPv4/IPv6": (True, True, True, "Table 2 / Table 7 \"IPv4/IPv6\""),
    "VLAN/VLANIF": (True, True, True, "Table 7 \"VLAN\""),
    "Faithful ECMP": (True, False, False, "Table 2 \"Faithful ECMP\" / Table 7 \"ECMP\""),
    "Platform-specific commands": (True, False, False, "Table 2 / Table 6 \"Platform(-)specific commands\""),
    "Syseeprom": (None, None, None, "no row"),
    "SFP utilities": (True, False, False, "Table 2 / Table 6 \"SFP utilities\""),
    "Fan/PSU status": (None, None, None, "no row"),
    "Port breakout": (None, None, None, "no row"),
    "Drop counters": (True, False, False, "Table 2 / Table 7 \"Drop counter\""),
    "Warm reboot": (True, False, False, "Table 2 / Table 5 \"Warm reboot\""),
}
PAPER_COLUMNS = ("MirSwitch", "SONiC-vs", "SONiC-bmv2")
PLATFORM_ORDER = ("vs", "vpp", "mir")


# ---------------------------------------------------------------- helpers
def _x(container: str, *cmd: str) -> tuple[int, str]:
    """(rc, stdout+stderr) of a command in a container; recorded in RAW."""
    out = docker("exec", container, "sh", "-c", " ".join(_q(c) for c in cmd) + " 2>&1; echo \"rc=$?\"",
                 check=False)
    body, _, rc = out.rstrip().rpartition("rc=")
    RAW.append(f"$ [{container}] {' '.join(cmd)}\n{body.rstrip()}\n(rc={rc.strip()})\n")
    try:
        return int(rc.strip()), body
    except ValueError:
        return -1, out


def _q(s: str) -> str:
    return s if re.fullmatch(r"[\w@%+=:,./-]+", s) else "'" + s.replace("'", "'\\''") + "'"


def _poll(fn, timeout: float, interval: float = 3.0):
    """fn() -> (done, value) until done or timeout; returns the last value."""
    t0 = time.monotonic()
    while True:
        done, val = fn()
        if done or time.monotonic() - t0 > timeout:
            return val
        time.sleep(interval)


def _name(topo, platform: str, node: str) -> str:
    return cli.cname(topo, platform, node)


def _switches(topo) -> list[str]:
    return [s.name for s in topo.switches]


def _neighbors(topo, platform: str, sw: str) -> dict:
    return configgen.config_db(topo, sw, platform)["BGP_NEIGHBOR"]


def _ports(topo, platform: str, sw: str) -> list[str]:
    return sorted(configgen.config_db(topo, sw, platform)["PORT"])


def _host_port(topo, platform: str, leaf: str, host: str) -> str:
    sws = {s.name: s for s in topo.switches}
    for ln in topo.links:
        for me, peer in ((ln.a, ln.b), (ln.b, ln.a)):
            if me.node == leaf and peer.node == host:
                hw = sws[leaf].hardware.platform if sws[leaf].hardware else None
                return configgen.port_name(platform, me.port, hw)
    raise KeyError(f"{host} is not on {leaf}")


# ---------------------------------------------------------------- pure parsers
def parse_table(text: str) -> list[dict[str, str]]:
    """Rows of a SONiC tabulate table (header line, dashes line, rows), keyed by header.
    Column j runs from the start of the j-th dash run to the start of the next one, so a
    cell may hold single spaces ("PSU 1") and may be right-aligned."""
    lines = [l for l in text.splitlines() if l.strip()]
    for i, l in enumerate(lines):
        if i > 0 and "-" in l and re.fullmatch(r"[\s-]+", l):
            starts = [m.start() for m in re.finditer(r"-+", l)]
            bounds = list(zip(starts, starts[1:] + [None]))

            def cells(s: str) -> list[str]:
                return [s[a:b].strip() for a, b in bounds]
            heads = cells(lines[i - 1])
            return [dict(zip(heads, cells(r))) for r in lines[i + 1:]]
    return []


def parse_presence(text: str) -> dict[str, str]:
    """{port: presence} from `sfputil show presence`."""
    return {r.get("Port", ""): r.get("Presence", "") for r in parse_table(text) if r.get("Port")}


def parse_capabilities(text: str) -> dict[str, list[str]]:
    """{counter type: [reasons]} from `show dropcounters capabilities` (the indented lists
    after the totals table)."""
    out: dict[str, list[str]] = {}
    cur = None
    for line in text.splitlines():
        if not line.strip() or set(line.strip()) <= {"-"}:
            continue
        if not line.startswith((" ", "\t")):
            words = line.split()
            cur = words[0] if len(words) == 1 else None
            if cur:
                out[cur] = []
        elif cur:
            out[cur].append(line.strip())
    return out


def breakout_modes(show_json: dict, platform_json: dict) -> dict[str, tuple[list, list]]:
    """{port: (modes `show interfaces breakout` lists, modes platform.json lists)} for every
    port either names."""
    pj = platform_json.get("interfaces", {})
    ports = set(show_json) | set(pj)
    return {p: (sorted(show_json.get(p, {}).get("breakout_modes", {})),
                sorted(pj.get(p, {}).get("breakout_modes", {}))) for p in sorted(ports)}


def time_exceeded(ping_out: str) -> int:
    """How many "Time to live exceeded" replies a `ping -t 1` printed."""
    return ping_out.count("Time to live exceeded")


def ttl_drop_verdict(burst: int, idle: int, sent: int) -> bool:
    return burst - idle >= sent // 2


# ---------------------------------------------------------------- checks (fabric lab)
def check_bgp(topo, platform):
    """Every configured neighbor (IPv4 and IPv6 sessions) Established on every switch."""
    def probe():
        bad, got = {}, {}
        for sw in _switches(topo):
            want = _neighbors(topo, platform, sw)
            s = common.bgp_summary(_name(topo, platform, sw))
            p = common.bgp_problems(s, len(want))
            peers = {ip for v in s.values() if isinstance(v, dict) and isinstance(v.get("peers"), dict)
                     for ip, d in v["peers"].items() if d.get("state") == "Established"}
            got[sw] = f"{len(peers & set(want))}/{len(want)}"
            if p or not set(want) <= peers:
                bad[sw] = p or {"missing": sorted(set(want) - peers)}
        return not bad, (bad, got)
    bad, got = _poll(probe, WAIT_S)
    RAW.append(f"BGP Established per switch: {got}; problems: {bad}\n")
    ev = "Established (IPv4+IPv6 sessions): " + ", ".join(f"{k} {v}" for k, v in got.items())
    return (not bad), ev + ("" if not bad else f"; not up: {bad}")


def check_bfd(topo, platform):
    """`show bfd peers json`: one session per BGP neighbor, all up, on every switch."""
    from mlab.exp.e6_bfd import parse_bfd_peers

    def probe():
        bad, got = {}, {}
        for sw in _switches(topo):
            want = set(_neighbors(topo, platform, sw))
            rc, out = _x(_name(topo, platform, sw), "vtysh", "-c", "show bfd peers json")
            try:
                peers = parse_bfd_peers(out)
            except ValueError:
                peers = {}
            up = {p for p, st in peers.items() if st == "up"}
            got[sw] = f"{len(up & want)}/{len(want)}"
            if not want <= up:
                bad[sw] = {p: peers.get(p, "absent") for p in sorted(want - up)}
        return not bad, (bad, got)
    bad, got = _poll(probe, WAIT_S, 5)
    ms, mult = topo.bfd.interval_ms, topo.bfd.multiplier
    ev = f"BFD {ms} ms x {mult}, up: " + ", ".join(f"{k} {v}" for k, v in got.items())
    return (not bad), ev + ("" if not bad else f"; not up: {bad}")


def _ping(src: str, dst: str, v6: bool) -> tuple[bool, str]:
    rc, out = _x(src, "ping", *(["-6"] if v6 else []), "-c", "3", "-W", "2", dst)
    line = next((l for l in out.splitlines() if "packets transmitted" in l), out.strip()[-120:])
    return rc == 0 and " 0% packet loss" in out, line.strip()


def check_ip(topo, platform):
    """h1 -> h2 over IPv4 and over IPv6 (h2's /64 reached through the fabric)."""
    hb = next(h for h in topo.hosts if h.name == HOST_B)
    src = _name(topo, platform, HOST_A)
    res = {}
    for fam, dst, v6 in (("IPv4", hb.ip.split("/")[0], False), ("IPv6", hb.ip6.split("/")[0], True)):
        res[fam] = _poll(lambda: (lambda r: (r[0], r))(_ping(src, dst, v6)), 120, 3)
        res[fam] = (res[fam][0], f"{dst}: {res[fam][1]}")
    ok = all(v[0] for v in res.values())
    leaf = _name(topo, platform, LEAF)
    _x(leaf, "show", "ipv6", "route", hb.ip6.split("/")[0])
    return ok, "; ".join(f"{k} h1->h2 {'ok' if v[0] else 'FAIL'} ({v[1]})" for k, v in res.items())


def check_platform_summary(topo, platform):
    """`show platform summary` names a MirLab platform."""
    rc, out = _x(_name(topo, platform, LEAF), "show", "platform", "summary")
    lines = [l.strip() for l in out.splitlines() if l.startswith(("Platform:", "HwSKU:"))]
    ok = rc == 0 and bool(re.search(r"^Platform:\s*\S*mirlab", out, re.M | re.I))
    return ok, "; ".join(lines) or f"rc={rc}: {out.strip()[:160]}"


def check_syseeprom(topo, platform):
    """`show platform syseeprom` decodes the EEPROM and says its CRC is valid."""
    leaf = _name(topo, platform, LEAF)
    out = _poll(lambda: (lambda r: ("(checksum valid)" in r[1], r))(
        _x(leaf, "show", "platform", "syseeprom")), PMON_WAIT_S, 5)
    rc, text = out
    crc = next((l.strip() for l in text.splitlines() if l.startswith("CRC-32")), "")
    ok = "(checksum valid)" in text
    if ok:
        return True, f"{crc}; (checksum valid)"
    lines = [l.strip() for l in text.splitlines() if l.strip() and "unable to resolve host" not in l]
    return False, f"rc={rc}: " + " / ".join(lines[:3])


def check_sfp(topo, platform):
    """`sfputil show presence` lists every configured port of every switch as Present."""
    got, bad = {}, {}
    for sw in _switches(topo):
        rc, out = _x(_name(topo, platform, sw), "sfputil", "show", "presence")
        pres = parse_presence(out)
        ports = _ports(topo, platform, sw)
        n = sum(pres.get(p) == "Present" for p in ports)
        got[sw] = f"{n}/{len(ports)}"
        if n != len(ports):
            first = [l.strip() for l in out.splitlines() if l.strip()][:2]
            bad[sw] = f"rc={rc}: " + " / ".join(first)
    ev = "configured ports Present: " + ", ".join(f"{k} {v}" for k, v in got.items())
    return (not bad), ev + ("" if not bad else f"; {bad}")


def check_fan_psu(topo, platform):
    """`show platform fan` and `show platform psustatus` list fans and PSUs, all OK."""
    leaf = _name(topo, platform, LEAF)

    def probe():
        _, fo = _x(leaf, "show", "platform", "fan")
        _, po = _x(leaf, "show", "platform", "psustatus")
        fans = [r for r in parse_table(fo) if r.get("FAN")]
        psus = [r for r in parse_table(po) if r.get("PSU")]
        ok = bool(fans) and bool(psus) and all(r.get("Status") == "OK" for r in fans + psus)
        return ok, (ok, fans, psus, fo, po)
    ok, fans, psus, fo, po = _poll(probe, PMON_WAIT_S, 5)
    if fans or psus:
        ev = (f"fans {sum(r.get('Status') == 'OK' for r in fans)}/{len(fans)} OK, "
              f"PSUs {sum(r.get('Status') == 'OK' for r in psus)}/{len(psus)} OK")
    else:
        ev = f"fan: {fo.strip().splitlines()[-1][:80] if fo.strip() else 'no output'}; " \
             f"psustatus: {len(psus)} PSU rows"
    return ok, ev


def check_breakout(topo, platform):
    """`show interfaces breakout` lists, for every port, the modes the platform's
    platform.json declares (leaf1)."""
    leaf = _name(topo, platform, LEAF)
    rc, out = _x(leaf, "show", "interfaces", "breakout")
    try:
        shown = json.loads(out[out.index("{"):])
    except ValueError:
        return False, f"rc={rc}: no breakout list ({out.strip()[:120]})"
    _, plat = _x(leaf, "sonic-cfggen", "-d", "-v", "DEVICE_METADATA.localhost.platform")
    plat = plat.strip().splitlines()[-1] if plat.strip() else ""
    rc2, pj = _x(leaf, "cat", f"/usr/share/sonic/device/{plat}/platform.json")
    try:
        pjd = json.loads(pj)
    except ValueError:
        return False, f"{len(shown)} ports listed, but platform.json of {plat} not readable (rc={rc2})"
    modes = breakout_modes(shown, pjd)
    same = [p for p, (a, b) in modes.items() if a and a == b]
    diff = {p: v for p, v in modes.items() if p not in same}
    example = next(iter(sorted(same, key=lambda p: -len(modes[p][0]))), None)
    ev = (f"{len(same)}/{len(modes)} ports list platform.json's modes ({plat})"
          + (f", e.g. {example}: {','.join(modes[example][0])}" if example else ""))
    return (rc == 0 and bool(modes) and not diff), ev + (f"; differ: {dict(list(diff.items())[:3])}" if diff else "")


def _drop_count(leaf: str, port: str, column: str) -> int | None:
    _, out = _x(leaf, "show", "dropcounters", "counts")
    for r in parse_table(out):
        if r.get("IFACE") == port:
            v = r.get(column, "").replace(",", "")
            return int(v) if v.isdigit() else None
    return None


def check_drop_counters(topo, platform):
    leaf = _name(topo, platform, LEAF)
    rc, _ = _x(leaf, "show", "dropcounters", "counts")
    if rc != 0:
        return False, f"show dropcounters counts: rc={rc}"
    _, cap = _x(leaf, "show", "dropcounters", "capabilities")
    caps = parse_capabilities(cap)
    ttl = "TTL" in caps.get("PORT_INGRESS_DROPS", [])
    column = "RX_DROPS"
    _x(leaf, "counterpoll", "port", "enable")
    if ttl:
        _x(leaf, "config", "dropcounters", "install", MLAB_DROP, "PORT_INGRESS_DROPS", "[TTL]")
        column = MLAB_DROP
    port = _host_port(topo, platform, LEAF, HOST_A)
    try:
        time.sleep(DROP_SETTLE_S)
        c0 = _poll(lambda: (lambda v: (v is not None, v))(_drop_count(leaf, port, column)), 30, 2)
        if c0 is None:
            return False, f"no {column} value for {port}"
        time.sleep(DROP_SETTLE_S)
        c1 = _drop_count(leaf, port, column)
        hb = next(h for h in topo.hosts if h.name == HOST_B).ip.split("/")[0]
        _, pout = _x(_name(topo, platform, HOST_A), "ping", "-t", "1", "-c", str(TTL_PKTS),
                     "-i", "0.02", "-W", "1", hb)
        time.sleep(DROP_SETTLE_S)
        c2 = _drop_count(leaf, port, column)
        if c1 is None or c2 is None:
            return False, f"{column} of {port} unreadable"
        ok = ttl_drop_verdict(c2 - c1, c1 - c0, TTL_PKTS)
        reasons = ",".join(caps.get("PORT_INGRESS_DROPS", [])) or "none"
        return ok, (f"counts runs; {column} on {port}: idle +{c1 - c0}, after {TTL_PKTS} TTL=1 "
                    f"packets +{c2 - c1}; h1 got {time_exceeded(pout)} ICMP time-exceeded replies "
                    f"(port ingress drop reasons offered: {reasons})")
    finally:
        if ttl:
            _x(leaf, "config", "dropcounters", "delete", MLAB_DROP)


# ---------------------------------------------------------------- checks (vlan lab, files)
def check_vlan(topo, platform):
    """The cases: (1) `show vlan brief` has Vlan1002/1003 with their IPs; (2) h1 <-> h2
    in Vlan1002 and leaf1's FDB has both MACs; (3) h1 (Vlan1002) -> h3 (Vlan1003)."""
    leaf = _name(topo, platform, LEAF)

    def brief():
        _, out = _x(leaf, "show", "vlan", "brief")
        rows = {v for v, ip in VLANS.items() if re.search(rf"\|\s*{v}\s*\|\s*{re.escape(ip)}\s*\|", out)}
        return rows == set(VLANS), rows
    c1 = _poll(brief, WAIT_S, 5) == set(VLANS)
    ips = {h.name: h.ip.split("/")[0] for h in topo.hosts}
    c2a = _poll(lambda: (lambda r: (r[0], r[0]))(_ping(_name(topo, platform, "h1"), ips["h2"], False)), 120)
    c2b = _ping(_name(topo, platform, "h2"), ips["h1"], False)[0]
    macs = {h: _x(_name(topo, platform, h), "cat", "/sys/class/net/eth0/address")[1].strip().lower()
            for h in ("h1", "h2")}

    def fdb():
        _, out = _x(leaf, "show", "mac")
        rows = [l.lower() for l in out.splitlines()]
        got = {h for h, m in macs.items() if any(m in r and "1002" in r for r in rows)}
        return got == set(macs), got
    c2c = _poll(fdb, 60, 2) == set(macs)
    c3 = _poll(lambda: (lambda r: (r[0], r[0]))(_ping(_name(topo, platform, "h1"), ips["h3"], False)), 120)
    ok = c1 and c2a and c2b and c2c and c3
    return ok, (f"case 1 (Vlan1002/1003 with IPs) {'ok' if c1 else 'FAIL'}; case 2 (h1<->h2 L2 "
                f"{'ok' if c2a and c2b else 'FAIL'}, FDB both MACs {'ok' if c2c else 'FAIL'}); "
                f"case 3 (h1->h3 routed) {'ok' if c3 else 'FAIL'}")


def check_ecmp(topo, platform, root: Path | None = None):
    """The latest full E5 run on the platform: rate >= 0.99; None (not attempted) without one."""
    from mirswitch.exp import e5_paths
    runs = common.load_runs(e5_paths.EXP, platform, root=root)
    if not runs:
        return None, "not attempted: no full E5 run on this platform under this results root"
    r = runs[-1]
    rate = r.get("rate")
    ok = isinstance(rate, (int, float)) and rate >= 0.99
    return ok, f"E5 rate {rate} ({r.get('consistent')}/{r.get('n')} flows on the predicted spine), {r['_path']}"


def check_warm_reboot(topo, platform):
    return None, ("not attempted: warm reboot was skipped "
                  "(see docs/results/README.md)")


FEATURES: list[Feature] = [
    Feature("BGP", PAPER["BGP"][3], check_bgp),
    Feature("BFD", PAPER["BFD"][3], check_bfd),
    Feature("IPv4/IPv6", PAPER["IPv4/IPv6"][3], check_ip),
    Feature("VLAN/VLANIF", PAPER["VLAN/VLANIF"][3], check_vlan, lab="vlan"),
    Feature("Faithful ECMP", PAPER["Faithful ECMP"][3], check_ecmp, lab=None),
    Feature("Platform-specific commands", PAPER["Platform-specific commands"][3], check_platform_summary),
    Feature("Syseeprom", PAPER["Syseeprom"][3], check_syseeprom),
    Feature("SFP utilities", PAPER["SFP utilities"][3], check_sfp),
    Feature("Fan/PSU status", PAPER["Fan/PSU status"][3], check_fan_psu),
    Feature("Port breakout", PAPER["Port breakout"][3], check_breakout),
    Feature("Drop counters", PAPER["Drop counters"][3], check_drop_counters),
    Feature("Warm reboot", PAPER["Warm reboot"][3], check_warm_reboot, lab=None),
]


# ---------------------------------------------------------------- table
def _cell(v) -> str:
    return {True: "pass", False: "fail", None: "not attempted"}.get(v, str(v))


def _paper_cell(v) -> str:
    return {True: "yes", False: "no", None: "-"}[v]


def markdown_table(results: dict[str, list[dict]], paper: dict = PAPER) -> str:
    """One row per feature: our platforms' measured pass/fail (results: {platform: rows}),
    then the paper's three columns, each headed "paper: <system>" (quoted, not measured)."""
    plats = sorted(results, key=lambda p: PLATFORM_ORDER.index(p) if p in PLATFORM_ORDER else 99)
    head = ["Feature", *plats, *(f"paper: {c}" for c in PAPER_COLUMNS), "paper row"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    names = [f.name for f in FEATURES] + sorted({r["name"] for rs in results.values() for r in rs}
                                                - {f.name for f in FEATURES})
    for n in names:
        by = {p: next((r for r in results[p] if r["name"] == n), None) for p in plats}
        pv = paper.get(n, (None, None, None, "no row"))
        cells = [n, *(_cell(by[p]["pass"]) if by[p] else "-" for p in plats),
                 *(_paper_cell(v) for v in pv[:3]), pv[3]]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- run
def e1_topo(platform: str) -> str:
    name = "e1-mir.yml" if uses_hardware(platform) else "e1.yml"
    return str(common.REPO_ROOT / "lab" / "topo" / name)


def vlan_topo(platform: str) -> str:
    name = "vlan-mir.yml" if uses_hardware(platform) else "vlan.yml"
    return str(common.REPO_ROOT / "lab" / "topo" / name)


def _row(f: Feature, topo, platform: str, **kw) -> dict:
    t0 = time.monotonic()
    try:
        ok, ev = f.check(topo, platform, **kw)
        err = None
    except Exception as e:  # noqa: BLE001 - recorded as a failed check
        ok, ev, err = False, f"check raised {type(e).__name__}: {e}", True
    row = {"name": f.name, "pass": ok, "evidence": ev, "paper_row": f.paper_row,
           "seconds": round(time.monotonic() - t0, 1)}
    if err:
        row["check_error"] = True
    return row


def _lab(path: str, platform: str, poll, features: list[Feature], rows: list, summary: dict,
         key: str) -> None:
    topo = load_topology(path)
    try:
        summary.setdefault("deploy", {})[key] = common.deploy(topo, platform, poll)
        summary.setdefault("topologies", {})[key] = common.rel_path(Path(path))
        for f in features:
            rows.append(_row(f, topo, platform))
    finally:
        cli.destroy(topo, platform)


def run(platform: str, topo_path: str | None, quick: bool,
        poll_sleep_usec=common.DEFAULT_POLL, results_root: Path | None = None) -> Path:
    """Run E1 into <results>/e1_features/<platform>/<stamp>/: features.json (the rows),
    raw.txt (every command and its output), summary.json last. topo_path replaces the
    fabric lab's topology. Quick: the VLAN row is skipped (no second deploy)."""
    common.require_clean_lab()
    poll = common.poll_sleep_for(platform, poll_sleep_usec)
    out = common.new_run_dir(EXP, platform, root=results_root)
    summary: dict = {"status": "error"}
    summary.update(common.platform_fields(platform, poll))
    RAW.clear()
    rows: list[dict] = []
    try:
        _lab(topo_path or e1_topo(platform), platform, poll,
             [f for f in FEATURES if f.lab == "fabric"], rows, summary, "fabric")
        vlan = [f for f in FEATURES if f.lab == "vlan"]
        if quick:
            rows += [{"name": f.name, "pass": None, "evidence": "skipped (quick run)",
                      "paper_row": f.paper_row} for f in vlan]
        else:
            _lab(vlan_topo(platform), platform, poll, vlan, rows, summary, "vlan")
        for f in FEATURES:
            if f.lab is None:  # Faithful ECMP reads E5 from this run's own results root
                rows.append(_row(f, None, platform, **({"root": results_root} if f.check is check_ecmp else {})))
        order = [f.name for f in FEATURES]
        rows.sort(key=lambda r: order.index(r["name"]))
        summary["status"] = "partial" if any(r.get("check_error") for r in rows) else "ok"
    except (Exception, SystemExit) as e:  # noqa: BLE001 - recorded; Ctrl-C aborts
        summary["status"] = "error"
        summary["error"] = f"{type(e).__name__}: {e}"
    (out / "features.json").write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
    (out / "raw.txt").write_text("\n".join(RAW), encoding="utf-8")
    summary["features"] = rows
    summary["passed"] = sum(r["pass"] is True for r in rows)
    summary["failed"] = sum(r["pass"] is False for r in rows)
    summary["not_attempted"] = sum(r["pass"] is None for r in rows)
    status = summary.pop("status")
    common.write_summary(out, summary, status=status, quick=quick)
    return out


def table(root: Path | None = None) -> str:
    """markdown_table from the newest full run per platform."""
    runs = common.load_runs(EXP, root=root)
    latest = {}
    for r in runs:
        latest[r["platform"]] = r
    return markdown_table({p: r["features"] for p, r in latest.items()})


if __name__ == "__main__":  # python -m mirswitch.exp.e1_features -> the table
    print(table())
