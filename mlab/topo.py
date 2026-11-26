"""Topology model and YAML loader (pure Python, no root needed)."""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import Literal

import yaml


class TopologyError(Exception):
    pass


@dataclass(frozen=True)
class Endpoint:
    node: str
    port: int  # 0-based front-panel index
    sub: int | None = None  # 0-based subport of a split (breakout) port, else None

    def __str__(self) -> str:
        return f"{self.node}:{self.port}" + ("" if self.sub is None else f"/{self.sub}")


@dataclass(frozen=True)
class Link:
    a: Endpoint
    b: Endpoint
    subnet: str  # /31 for switch-switch, /24 for host-leaf
    # host-leaf only: the leaf port's VLAN (`vlan: <id>` in YAML). Links that name the same
    # VLAN share it (one bridge domain, one gateway; their subnet must match). None: the
    # port's own VLAN (mlab.configgen.HOST_VLAN_BASE + port).
    vlan: int | None = None
    # optional IPv6 subnet next to `subnet` (`subnet6:` in YAML): /127 switch-switch (lower
    # address on the `a` end, as for /31), /64 host-leaf (the leaf gets the first host address)
    subnet6: str | None = None


@dataclass(frozen=True)
class Hardware:
    """What a switch's system EEPROM holds (mir platform): the MirLab platform name, serial
    number and base MAC. The base MAC is the switch's system MAC."""
    platform: str
    serial: str
    base_mac: str  # lower case


@dataclass(frozen=True)
class Switch:
    name: str
    role: Literal["spine", "leaf"]
    asn: int
    loopback: str
    mac: str | None = None  # vs/vpp system MAC; None when hardware gives it (mir)
    hardware: Hardware | None = None
    # (front-panel port, breakout mode) for ports not in their platform's default mode,
    # from the topology's `breakout: {port: mode}`; needs a hardware block (mir)
    breakout: tuple[tuple[int, str], ...] = ()

    def mode(self, port: int) -> str | None:
        """The port's breakout mode: the topology's, else the platform's default; None
        without a hardware block."""
        given = dict(self.breakout)
        if port in given:
            return given[port]
        if self.hardware is None:
            return None
        from mirswitch.env.platforms import PLATFORMS
        ports = PLATFORMS[self.hardware.platform].ports
        return ports[port].breakout_modes[0] if 0 <= port < len(ports) else None

    def n_subports(self, port: int) -> int:
        """How many subports the port is split into (1: not split)."""
        mode = self.mode(port)
        return int(mode.split("x", 1)[0]) if mode else 1


@dataclass(frozen=True)
class Host:
    name: str
    ip: str
    gateway: str
    ip6: str | None = None  # address/64 on its link's subnet6, with gateway6 the leaf's
    gateway6: str | None = None


@dataclass(frozen=True)
class Bfd:
    """BFD on every BGP session: FRR transmit = receive interval (ms) and detect multiplier."""
    interval_ms: int
    multiplier: int


# FRR bfdd's accepted ranges for transmit/receive-interval and detect-multiplier
BFD_INTERVAL_MS = (10, 60000)
BFD_MULTIPLIER = (2, 255)


@dataclass(frozen=True)
class Topology:
    name: str
    switches: tuple[Switch, ...]
    hosts: tuple[Host, ...]
    links: tuple[Link, ...]
    bfd: Bfd | None = None


def _bfd(raw) -> Bfd | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"interval_ms", "multiplier"}:
        raise TopologyError(f"bfd must be {{interval_ms: int, multiplier: int}}, got {raw!r}")
    for key, (lo, hi) in (("interval_ms", BFD_INTERVAL_MS), ("multiplier", BFD_MULTIPLIER)):
        v = raw[key]
        if type(v) is not int or not lo <= v <= hi:
            raise TopologyError(f"bfd.{key} must be an integer in {lo}..{hi}, got {v!r}")
    return Bfd(raw["interval_ms"], raw["multiplier"])


_MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")


def _hardware(name, raw) -> Hardware | None:
    """A switch's optional `hardware: {platform, serial, base_mac}` (its EEPROM contents)."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"platform", "serial", "base_mac"}:
        raise TopologyError(f"switch {name}: hardware must be {{platform, serial, base_mac}}, "
                            f"got {raw!r}")
    from mirswitch.env.platforms import PLATFORMS  # stdlib-only platform definitions
    plat, serial, mac = raw["platform"], raw["serial"], str(raw["base_mac"]).lower()
    if plat not in PLATFORMS:
        raise TopologyError(f"switch {name}: unknown platform {plat!r} "
                            f"(known: {', '.join(sorted(PLATFORMS))})")
    if not isinstance(serial, str) or not serial or not serial.isascii() or len(serial) > 255:
        raise TopologyError(f"switch {name}: hardware.serial must be a non-empty ASCII string")
    if not _MAC.fullmatch(mac) or int(mac[:2], 16) & 1 or mac == "00:00:00:00:00:00":
        raise TopologyError(f"switch {name}: hardware.base_mac {raw['base_mac']!r} is not a "
                            "unicast MAC aa:bb:cc:dd:ee:ff")
    return Hardware(plat, serial, mac)


def _breakout(name, hw: Hardware | None, raw) -> tuple[tuple[int, str], ...]:
    """A switch's optional `breakout: {port: mode}`, checked against its platform's ports."""
    if raw is None:
        return ()
    if not isinstance(raw, dict) or not all(type(p) is int for p in raw):
        raise TopologyError(f"switch {name}: breakout must be {{port: mode}}, got {raw!r}")
    if hw is None:
        raise TopologyError(f"switch {name}: breakout needs a hardware block (its platform "
                            "defines the ports and their modes)")
    from mirswitch.env.platforms import PLATFORMS
    ports = PLATFORMS[hw.platform].ports
    for p, mode in sorted(raw.items()):
        if not 0 <= p < len(ports):
            raise TopologyError(f"{name} port {p}: no such port on "
                                f"{PLATFORMS[hw.platform].hwsku} (0-{len(ports) - 1})")
        if mode not in ports[p].breakout_modes:
            raise TopologyError(f"{name} port {p}: breakout {mode} not supported "
                                f"(supported: {', '.join(ports[p].breakout_modes)})")
    return tuple(sorted(raw.items()))


def _switch(raw) -> Switch:
    fields = dict(raw)
    hw = _hardware(fields.get("name"), fields.pop("hardware", None))
    brk = _breakout(fields.get("name"), hw, fields.pop("breakout", None))
    sw = Switch(**fields, hardware=hw, breakout=brk)
    if sw.mac is None and hw is None:
        raise TopologyError(f"switch {sw.name}: needs a mac or a hardware block")
    return sw


_ENDPOINT = re.compile(r"(?P<node>.+):(?P<port>\d+)(?:/(?P<sub>\d+))?")


def _endpoint(s: str) -> Endpoint:
    m = _ENDPOINT.fullmatch(str(s))
    if not m:
        raise TopologyError(f"bad endpoint {s!r}, expected 'node:port' or 'node:port/sub'")
    sub = m.group("sub")
    return Endpoint(m.group("node"), int(m.group("port")), None if sub is None else int(sub))


def expand_ports(sw: Switch, platform: str) -> list[tuple[int, int | None, str]]:
    """(front-panel port, subport, SONiC name) of every port of `sw` on mlab platform
    `platform`, in port then subport order. A split port gives one entry per subport
    (sub 0..n-1, named as DPB names them: Ethernet<first lane>); an unsplit port gives
    sub None. vs/vpp ports are never split (Force10-S6000 names, 32 ports)."""
    from mlab.configgen import S6000_LANES, port_name  # lazy: configgen imports this module
    from mlab.runtime import uses_hardware
    if not uses_hardware(platform):
        return [(p, None, port_name(platform, p)) for p in range(len(S6000_LANES))]
    if sw.hardware is None:
        raise TopologyError(f"switch {sw.name}: platform {platform} needs a hardware block")
    from mirswitch import devicegen
    from mirswitch.env.platforms import PLATFORMS
    out: list[tuple[int, int | None, str]] = []
    for pd in PLATFORMS[sw.hardware.platform].ports:
        subs = devicegen.split(pd, sw.mode(pd.index))
        if len(subs) == 1:
            out.append((pd.index, None, subs[0][0]))
        else:
            out += [(pd.index, k, name) for k, (name, _, _) in enumerate(subs)]
    return out


def load_topology(path: str) -> Topology:
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    if not isinstance(raw, dict) or not raw:
        raise TopologyError(f"topology file {path} is empty or not a mapping")
    for s in raw.get("switches") or []:
        if not isinstance(s, dict) or s.get("role") not in ("spine", "leaf"):
            raise TopologyError(
                f"switch {s.get('name') if isinstance(s, dict) else s!r}: role must be spine or leaf")
    try:
        switches = tuple(_switch(s) for s in raw.get("switches") or [])
        hosts = tuple(Host(**h) for h in raw.get("hosts") or [])
        links = tuple(
            Link(_endpoint(l["a"]), _endpoint(l["b"]), l["subnet"], l.get("vlan"), l.get("subnet6"))
            for l in raw.get("links") or []
        )
        topo = Topology(raw["name"], switches, hosts, links, _bfd(raw.get("bfd")))
    except (TypeError, KeyError) as e:
        raise TopologyError(f"malformed topology: {e!r}") from None

    names = [n.name for n in switches] + [h.name for h in hosts]
    if len(set(names)) != len(names):
        raise TopologyError("duplicate node names")
    leaf_asns = [s.asn for s in switches if s.role == "leaf"]
    if len(set(leaf_asns)) != len(leaf_asns):
        raise TopologyError("duplicate ASN on two leaves")
    known = set(names)
    seen: set[Endpoint] = set()
    for link in links:
        for ep in (link.a, link.b):
            if ep.node not in known:
                raise TopologyError(f"link references unknown node {ep.node!r}")
            if ep in seen:
                raise TopologyError(f"port {ep} used twice")
            seen.add(ep)
    _check_unique_identities(switches)
    _check_hardware_ports({s.name: s for s in switches}, seen)  # before the subport check
    _check_subports({s.name: s for s in switches}, seen)
    _check_ports(switches, seen)
    _check_gateways(switches, hosts, links)
    _check_vlans(switches, hosts, links)
    _check_ipv6(switches, hosts, links)
    return topo


VLAN_ID_RANGE = (1, 4094)


def _check_vlans(switches: tuple[Switch, ...], hosts: tuple[Host, ...],
                 links: tuple[Link, ...]) -> None:
    """`vlan` only on a host-leaf link, a valid VLAN id. Whether links sharing one agree on
    the subnet is configgen's check (it also sees the default VLANs)."""
    leaves = {s.name for s in switches if s.role == "leaf"}
    host_names = {h.name for h in hosts}
    lo, hi = VLAN_ID_RANGE
    for link in links:
        if link.vlan is None:
            continue
        if type(link.vlan) is not int or not lo <= link.vlan <= hi:
            raise TopologyError(f"link {link.a}-{link.b}: vlan must be an integer in "
                                f"{lo}..{hi}, got {link.vlan!r}")
        ends = {link.a.node, link.b.node}
        if not (ends & host_names and ends & leaves):
            raise TopologyError(f"link {link.a}-{link.b}: vlan is for host-leaf links only")


def _check_ipv6(switches: tuple[Switch, ...], hosts: tuple[Host, ...],
                links: tuple[Link, ...]) -> None:
    """subnet6: an IPv6 network, /127 between switches and /64 to a host. A host with ip6
    sits on its link's subnet6 and its gateway6 is the leaf's address there (the first host
    address); ip6 and gateway6 come together, and only on a link with subnet6."""
    sw_names = {s.name for s in switches}
    by_host = {h.name: h for h in hosts}
    host_link = {}
    for link in links:
        ends = (link.a.node, link.b.node)
        host = next((n for n in ends if n in by_host), None)
        if host is not None:
            host_link[host] = link
        if link.subnet6 is None:
            continue
        try:
            net = ipaddress.ip_network(link.subnet6)
        except ValueError:
            raise TopologyError(f"link {link.a}-{link.b}: bad subnet6 {link.subnet6!r}") from None
        want = 64 if host is not None else 127
        if net.version != 6 or net.prefixlen != want:
            raise TopologyError(f"link {link.a}-{link.b}: subnet6 must be an IPv6 /{want}, "
                                f"got {link.subnet6}")
        if host is None and not set(ends) <= sw_names:
            raise TopologyError(f"link {link.a}-{link.b}: unknown node")
    for h in hosts:
        if (h.ip6 is None) != (h.gateway6 is None):
            raise TopologyError(f"host {h.name}: ip6 and gateway6 go together")
        if h.ip6 is None:
            continue
        link = host_link.get(h.name)
        if link is None or link.subnet6 is None:
            raise TopologyError(f"host {h.name}: ip6 needs subnet6 on its link")
        net = ipaddress.ip_network(link.subnet6)
        try:
            addr = ipaddress.ip_interface(h.ip6)
        except ValueError:
            raise TopologyError(f"host {h.name}: bad ip6 {h.ip6!r}") from None
        if addr.network != net:
            raise TopologyError(f"host {h.name}: ip6 {h.ip6} is not on {link.subnet6}")
        gw = str(next(net.hosts()))
        if h.gateway6 != gw:
            raise TopologyError(f"host {h.name}: gateway6 {h.gateway6} is not the leaf's {gw}")


def _check_unique_identities(switches: tuple[Switch, ...]) -> None:
    """No two switches share a system MAC or serial. `mac` and hardware.base_mac are checked
    separately: a platform uses one or the other (configgen refuses a conflict on mir)."""
    for what, values in (
            ("mac", [(s.name, str(s.mac).lower()) for s in switches if s.mac is not None]),
            ("hardware.base_mac", [(s.name, s.hardware.base_mac) for s in switches if s.hardware]),
            ("hardware.serial", [(s.name, s.hardware.serial) for s in switches if s.hardware])):
        first: dict[str, str] = {}
        for name, value in values:
            if value in first:
                raise TopologyError(f"switches {first[value]} and {name}: duplicate {what} {value}")
            first[value] = name


def _check_hardware_ports(by_name: dict[str, Switch], seen: set[Endpoint]) -> None:
    """A switch with a hardware block only has the ports its platform has."""
    from mirswitch.env.platforms import PLATFORMS
    for ep in sorted(seen, key=lambda e: (e.node, e.port, e.sub or 0)):
        sw = by_name.get(ep.node)
        if sw is None or sw.hardware is None:
            continue
        plat = PLATFORMS[sw.hardware.platform]
        if not 0 <= ep.port < len(plat.ports):
            raise TopologyError(f"{ep.node} port {ep.port}: no such port on {plat.hwsku} "
                                f"(0-{len(plat.ports) - 1})")


def _check_subports(by_name: dict[str, Switch], seen: set[Endpoint]) -> None:
    """An endpoint names a subport exactly when its port is split (hosts never are)."""
    for ep in sorted(seen, key=str):
        sw = by_name.get(ep.node)
        n = sw.n_subports(ep.port) if sw else 1
        if n == 1 and ep.sub is not None:
            raise TopologyError(f"{ep}: port {ep.port} is not split")
        if n > 1 and ep.sub is None:
            raise TopologyError(f"{ep}: port {ep.port} is split {sw.mode(ep.port)}; "
                                f"name a subport {ep}/0..{ep}/{n - 1}")
        if n > 1 and ep.sub >= n:
            raise TopologyError(f"{ep}: port {ep.port} has {n} subports ({sw.mode(ep.port)})")


def _check_ports(switches: tuple[Switch, ...], seen: set[Endpoint]) -> None:
    for sw in switches:
        ports = sorted({ep.port for ep in seen if ep.node == sw.name})
        if ports != list(range(len(ports))):
            raise TopologyError(
                f"{sw.name}: ports must be contiguous from 0, got {ports}")


def _check_gateways(switches: tuple[Switch, ...], hosts: tuple[Host, ...],
                    links: tuple[Link, ...]) -> None:
    leaves = {s.name for s in switches if s.role == "leaf"}
    by_host = {h.name: h for h in hosts}
    for link in links:
        for h_ep, l_ep in ((link.a, link.b), (link.b, link.a)):
            if h_ep.node in by_host and l_ep.node in leaves:
                try:
                    want = str(next(ipaddress.ip_network(link.subnet).hosts()))
                except ValueError:
                    raise TopologyError(f"bad subnet {link.subnet!r}") from None
                gw = by_host[h_ep.node].gateway
                if gw != want:
                    raise TopologyError(
                        f"host {h_ep.node}: gateway {gw} is not the leaf's {want} "
                        f"on {link.subnet}")
