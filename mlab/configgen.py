"""Generate SONiC config_db.json objects from a Topology."""
from __future__ import annotations

import ipaddress
from mlab.topo import Endpoint, Link, Switch, Topology, TopologyError

# docker-sonic-vs runs HWSKU Force10-S6000 (32x40G). Lanes per front-panel index,
# copied from /usr/share/sonic/device/x86_64-kvm_x86_64-r0/Force10-S6000/port_config.ini
# in docker-sonic-vs master.1290414-c2ba0609b. Not 4*i+25: the order is shuffled
# (e.g. Ethernet16 is 45-48, Ethernet20 is 41-44). The image's lanemap.ini maps
# eth{i+1} to the same lanes, so front-panel index i <-> eth{i+1} <-> Ethernet{4i}.
S6000_LANES: tuple[str, ...] = (
    "25,26,27,28", "29,30,31,32", "33,34,35,36", "37,38,39,40",
    "45,46,47,48", "41,42,43,44", "1,2,3,4", "5,6,7,8",
    "13,14,15,16", "9,10,11,12", "17,18,19,20", "21,22,23,24",
    "53,54,55,56", "49,50,51,52", "57,58,59,60", "61,62,63,64",
    "69,70,71,72", "65,66,67,68", "73,74,75,76", "77,78,79,80",
    "109,110,111,112", "105,106,107,108", "113,114,115,116", "117,118,119,120",
    "125,126,127,128", "121,122,123,124", "81,82,83,84", "85,86,87,88",
    "93,94,95,96", "89,90,91,92", "101,102,103,104", "97,98,99,100",
)

# Host-facing ports become untagged members of Vlan{HOST_VLAN_BASE + port} (or of the
# link's `vlan`, which several host links can share: one VLAN, one gateway); the
# leaf's gateway address sits on that VLAN interface. SONiC's bgpd template
# (bgpd.main.conf.j2, block vlan_advertisement) emits `network <prefix>` for every
# VLAN_INTERFACE prefix, and nothing for a plain routed INTERFACE, so this is how
# the host subnet gets into BGP.
HOST_VLAN_BASE = 1000
# A host on subport s of split port p: Vlan{HOST_SUBPORT_VLAN_BASE + 8p + s} (MirLab ports
# split into at most 8), clear of the HOST_VLAN_BASE + port range.
HOST_SUBPORT_VLAN_BASE = 2000

# SONiC device types are tiers: ToRRouter = T0, LeafRouter = T1, SpineRouter = T2.
# Our 2-tier fabric is T0 leaves under T1 spines. "SpineRouter" would be wrong:
# sonic_py_common.device_info.is_chassis() returns True for it, and bgpcfgd then
# dies registering CHASSIS_APP_DB, which a single-box vs has no database for.
DEVICE_TYPE = {"leaf": "ToRRouter", "spine": "LeafRouter"}


def port_name(platform: str, port: int, hw_platform: str | None = None) -> str:
    # vs: Force10-S6000 port_config.ini names ports Ethernet0, 4, 8, ...
    # vpp: docker-sonic-vpp replaces the hwsku's platform.json/hwsku.json with its
    # own (one port per index: Ethernet0, 1, 2, ...), and start_sonic.sh maps
    # VPP_DPDK_PORTS left to right onto those names.
    # mir: the MirLab platform's own name for the port, Ethernet<first lane>
    # (hw_platform = the switch's hardware.platform).
    from mlab.runtime import uses_hardware  # lazy: mlab.runtime.vpp imports this module
    if uses_hardware(platform):  # raises ValueError for an unknown platform
        return _mir_port(hw_platform, port)[0]
    return f"Ethernet{4 * port}" if platform == "vs" else f"Ethernet{port}"


def _mir_port(hw_platform: str | None, port: int, mode: str | None = None,
              sub: int | None = None) -> tuple[str, dict]:
    """(name, PORT entry) of front-panel port `port` (subport `sub` when the port is split)
    of a MirLab platform in breakout `mode` (default: the port's first listed mode), from
    mirswitch's PLATFORMS through devicegen, the code that writes the image's
    platform.json/port_config.ini, so the two cannot disagree. A split port's entries
    carry `subport` 1..n as sonic-cfggen's portconfig.py writes it for DPB; an unsplit
    port's carry none."""
    from mirswitch import devicegen
    from mirswitch.env.platforms import PLATFORMS
    if hw_platform not in PLATFORMS:
        raise ValueError(f"mir port needs a MirLab platform, got {hw_platform!r}")
    plat = PLATFORMS[hw_platform]
    if not 0 <= port < len(plat.ports):
        raise ValueError(f"port {port} out of range for {plat.hwsku} (0-{len(plat.ports) - 1})")
    pd = plat.ports[port]
    mode = mode or pd.breakout_modes[0]
    if mode not in pd.breakout_modes:
        raise ValueError(f"{plat.hwsku} port {port}: breakout {mode} not supported")
    subs = devicegen.split(pd, mode)
    if (len(subs) == 1) != (sub is None) or (sub is not None and not 0 <= sub < len(subs)):
        raise ValueError(f"{plat.hwsku} port {port} in {mode}: no subport {sub!r}")
    k = sub or 0
    name, lanes, speed_g = subs[k]
    entry = {
        "admin_status": "up",
        "alias": devicegen.aliases(pd, mode)[k],
        "index": str(pd.index),
        "lanes": ",".join(str(x) for x in lanes),
        "mtu": "9100",
        "speed": str(speed_g * 1000),
    }
    if sub is not None:
        entry["subport"] = str(k + 1)
    return name, entry


def breakout_cfg(sw: Switch) -> dict:
    """CONFIG_DB BREAKOUT_CFG of a MirLab switch: every parent port's current breakout mode
    (DPB, `config interface breakout`, reads it; real SONiC derives it from hwsku.json)."""
    from mirswitch import devicegen
    from mirswitch.env.platforms import PLATFORMS
    assert sw.hardware is not None
    return {devicegen.port_name(pd): {"brkout_mode": sw.mode(pd.index)}
            for pd in PLATFORMS[sw.hardware.platform].ports}


def port_entry(platform: str, port: int, hw_platform: str | None = None) -> dict:
    """PORT table entry matching what the platform's image generates for that port.

    mir: the MirLab platform's (hw_platform) port, as its generated port_config.ini has it.

    vs: Force10-S6000 port_config.ini (40G). vpp: `sonic-cfggen -k Force10-S6000
    -p platform.json` in docker-sonic-vpp, i.e. the image's own default: the same
    lanes and alias per index as S6000, but 100G and with `subport` set. (Its FAQ
    says lanes are meaningless for VPP; they are kept so PORT matches the image.)
    """
    from mlab.runtime import is_vpp_based, uses_hardware  # lazy: mlab.runtime.vpp imports us
    if uses_hardware(platform):  # raises ValueError for an unknown platform
        return _mir_port(hw_platform, port)[1]
    if not 0 <= port < len(S6000_LANES):
        raise ValueError(f"port {port} out of range for Force10-S6000 (0-31)")
    entry = {
        "admin_status": "up",
        "alias": f"fortyGigE0/{4 * port}",
        "index": str(port),
        "lanes": S6000_LANES[port],
        "mtu": "9100",
        "speed": "40000",
    }
    if is_vpp_based(platform):
        entry.update(speed="100000", subport="0")
    return entry


def port_config_ini(ports: dict) -> str:
    """hwsku port_config.ini text for a PORT table, in port index order.

    saivpp maps a port's lanes to its name through this file, so it must agree
    with the PORT table. start.sh keeps a line only if `\\s<lanes>\\s` matches one
    of the present eth* links' lanemap.ini lanes, so columns are space-separated.
    """
    lines = ["# name lanes alias index speed"]
    for name, p in _port_order(ports):
        lines.append(f"{name} {p['lanes']} {p['alias']} {p['index']} {p['speed']}")
    return "\n".join(lines) + "\n"


def _port_order(ports: dict) -> list[tuple[str, dict]]:
    """PORT entries by front-panel index, then first lane (subports of a split port):
    the order mlab hands a switch its veths in (cli._ifaces_for)."""
    return sorted(ports.items(),
                  key=lambda kv: (int(kv[1]["index"]), int(kv[1]["lanes"].split(",")[0])))


def lanemap_ini(ports: dict) -> str:
    """saivpp lanemap.ini for a PORT table: eth<k+1>:<lanes> for the k-th port in
    _port_order, i.e. the k-th veth (renamed eth<k+1> in the container). mir writes it so a
    split port's subports each get their own eth line (the image's file lists default-mode
    ports only); start.sh and mirsw-ifmap read it."""
    return "".join(f"eth{k + 1}:{p['lanes']}\n" for k, (_, p) in enumerate(_port_order(ports)))


def _switch_ip(link: Link, ep: Endpoint, subnet: str | None = None) -> str | None:
    """Interface address (with prefix) for a switch endpoint on link.subnet (or `subnet`,
    e.g. link.subnet6): a /31 or /127 gives the `a` end the lower address; a host-facing
    subnet gives the leaf the first host address (.1, ::1)."""
    net = ipaddress.ip_network(subnet or link.subnet)
    if net.prefixlen == net.max_prefixlen - 1:
        lo, hi = net[0], net[1]
        addr = lo if link.a == ep else hi
    else:  # host-facing /24 or /64: leaf gets .1 / ::1
        addr = net[1]
    return f"{addr}/{net.prefixlen}"


def device_metadata(sw: Switch, platform: str) -> dict:
    """DEVICE_METADATA.localhost. On a platform whose hardware comes from the topology (mir)
    it names the switch's platform and hwsku and carries no mac: the system MAC is the
    EEPROM's base MAC, set inside the container (mlab.runtime.mir). Elsewhere: sw.mac."""
    from mlab.runtime import uses_hardware
    md = {"hostname": sw.name, "bgp_asn": str(sw.asn), "type": DEVICE_TYPE[sw.role]}
    if uses_hardware(platform):
        if sw.hardware is None:
            raise TopologyError(f"switch {sw.name}: platform {platform} needs a hardware block "
                                "{platform, serial, base_mac}")
        if sw.mac is not None and str(sw.mac).lower() != sw.hardware.base_mac:
            raise TopologyError(f"switch {sw.name}: mac {sw.mac} differs from hardware.base_mac "
                                f"{sw.hardware.base_mac}, the system MAC on {platform}")
        from mirswitch.env.platforms import PLATFORMS
        md.update(platform=sw.hardware.platform, hwsku=PLATFORMS[sw.hardware.platform].hwsku)
    else:
        if sw.mac is None:
            raise TopologyError(f"switch {sw.name}: platform {platform} needs a mac")
        md["mac"] = sw.mac
    return md


def config_db(topo: Topology, switch: str, platform: str) -> dict:
    sw = next(s for s in topo.switches if s.name == switch)
    metadata = device_metadata(sw, platform)
    from mlab.runtime import uses_hardware
    mir = uses_hardware(platform)
    hw_platform = sw.hardware.platform if sw.hardware else None
    by_name = {s.name: s for s in topo.switches}
    port = {}
    interface = {}
    vlan, vlan_member, vlan_interface = {}, {}, {}
    vlan_ip: dict[str, str] = {}  # VLAN name -> the leaf's address on it
    vlan_ip6: dict[str, str] = {}  # same for IPv6 (only links with subnet6)
    bgp = {}

    for link in topo.links:
        for me, peer in ((link.a, link.b), (link.b, link.a)):
            if me.node != switch:
                continue
            if me.sub is not None and not mir:
                raise TopologyError(f"{me}: split ports need a platform with MirLab hardware "
                                    f"(mir), not {platform}")
            if mir:  # in the switch's breakout mode; me.sub set iff split (topo checked)
                pn, port[pn] = _mir_port(hw_platform, me.port, sw.mode(me.port), me.sub)
            else:
                pn = port_name(platform, me.port, hw_platform)
                port[pn] = port_entry(platform, me.port, hw_platform)
            ip = _switch_ip(link, me)
            if peer.node not in by_name:  # host-facing: L3 on a VLAN interface
                if link.vlan is not None:  # shared with the other links that name it
                    vid = link.vlan
                else:
                    vid = HOST_VLAN_BASE + me.port if me.sub is None else \
                        HOST_SUBPORT_VLAN_BASE + 8 * me.port + me.sub
                vname = f"Vlan{vid}"
                if vlan_ip.setdefault(vname, ip) != ip:
                    raise TopologyError(f"{switch} {vname}: links on it disagree on the subnet "
                                        f"({vlan_ip[vname]} and {ip})")
                vlan[vname] = {"vlanid": str(vid)}
                vlan_member[f"{vname}|{pn}"] = {"tagging_mode": "untagged"}
                vlan_interface[vname] = {}
                vlan_interface[f"{vname}|{ip}"] = {}
                if link.subnet6 is not None:  # bgpd's vlan_advertisement announces it too
                    ip6 = _switch_ip(link, me, link.subnet6)
                    if vlan_ip6.setdefault(vname, ip6) != ip6:
                        raise TopologyError(f"{switch} {vname}: links on it disagree on the IPv6 "
                                            f"subnet ({vlan_ip6[vname]} and {ip6})")
                    vlan_interface[f"{vname}|{ip6}"] = {}
                continue
            interface[pn] = {}
            for sub in (link.subnet, link.subnet6):
                if sub is None:
                    continue
                my = _switch_ip(link, me, sub)
                interface[f"{pn}|{my}"] = {}
                # an IPv6 neighbor is its own session (bgpcfgd puts it in PEER_V6)
                bgp[_switch_ip(link, peer, sub).split("/")[0]] = {
                    "asn": str(by_name[peer.node].asn),
                    "name": peer.node,
                    "local_addr": my.split("/")[0],
                    "holdtime": "10",
                    "keepalive": "3",
                    "admin_status": "up",
                }

    out = {
        "DEVICE_METADATA": {"localhost": metadata},
        "PORT": port,
        "INTERFACE": interface,
        "LOOPBACK_INTERFACE": {"Loopback0": {}, f"Loopback0|{sw.loopback}": {}},
        "BGP_NEIGHBOR": bgp,
    }
    if vlan:
        out.update(VLAN=vlan, VLAN_MEMBER=vlan_member, VLAN_INTERFACE=vlan_interface)
    if mir:
        out["BREAKOUT_CFG"] = breakout_cfg(sw)
    return out


# BFD reaches FRR through this fragment, not CONFIG_DB: bgpcfgd's BGP_NEIGHBOR template
# (bgpd/templates/general/instance.conf.j2) has no bfd field at the pinned commit, and
# bgpcfgd's BfdMgr only mirrors STATE_DB software BFD sessions. The runtime starts bfdd and
# applies this with `vtysh -f` once bgpcfgd has created the neighbors (base.enable_bfd).
BFD_PROFILE = "mlab"


def frr_bfd_conf(topo: Topology, config: dict) -> str:
    """vtysh config: a bfd profile with topo.bfd's timers, and `bfd profile` on every
    BGP_NEIGHBOR of `config` (one switch's config_db)."""
    if topo.bfd is None:
        raise ValueError(f"topology {topo.name} has no bfd section")
    ms, mult = topo.bfd.interval_ms, topo.bfd.multiplier
    asn = config["DEVICE_METADATA"]["localhost"]["bgp_asn"]
    lines = ["bfd", f" profile {BFD_PROFILE}", f"  transmit-interval {ms}",
             f"  receive-interval {ms}", f"  detect-multiplier {mult}", " exit", "exit",
             f"router bgp {asn}"]
    lines += [f" neighbor {peer} bfd profile {BFD_PROFILE}" for peer in sorted(config["BGP_NEIGHBOR"])]
    lines.append("exit")
    return "\n".join(lines) + "\n"
