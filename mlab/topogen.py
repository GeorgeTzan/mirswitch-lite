"""Topology generators: star (one leaf, many hosts) and leaf-spine fabrics.

Both return the YAML-shaped dict that `mlab.topo.load_topology` reads, so a
generated topology goes through the same validation as a hand-written one.
"""
from __future__ import annotations

from pathlib import Path

import yaml


def _link(a: str, b: str, subnet: str) -> dict:
    return {"a": a, "b": b, "subnet": subnet}


ALPHA32 = "x86_64-mirlab_alpha32-r0"  # 32 ports
BETA16 = "x86_64-mirlab_beta16-r0"  # 16 ports
_SERIAL = {ALPHA32: "MLA32", BETA16: "MLB16"}


def _identity(mac: str, hardware: bool, platform: str, index: int) -> dict:
    """The switch's system MAC: a plain `mac`, or with `hardware` the EEPROM block of a
    MirLab `platform` carrying that MAC as base_mac (platforms such as mir need it)."""
    if not hardware:
        return {"mac": mac}
    return {"hardware": {"platform": platform, "serial": f"{_SERIAL[platform]}-{index:04d}",
                         "base_mac": mac}}


def star(n_pairs: int, name: str = "star", hardware: bool = False) -> dict:
    """One leaf, `leaf1`, with hosts s1..sN and r1..rN (N = n_pairs) on ports 0..2N-1.

    Host k (1-based; s1..sN are 1..N, r1..rN are N+1..2N) sits on port k-1 in
    subnet 192.168.{100+k}.0/24. No spines, no BGP. hardware=True: the leaf gets a MirLab
    Alpha32 `hardware` block instead of `mac`.
    """
    if not 1 <= n_pairs <= 16:  # one port per host on the 32-port S6000 SKU
        raise ValueError(f"n_pairs must be 1..16 (32 ports on the S6000 SKU), got {n_pairs}")
    names = [f"s{i}" for i in range(1, n_pairs + 1)] + [f"r{i}" for i in range(1, n_pairs + 1)]
    hosts, links = [], []
    for k, h in enumerate(names, start=1):
        net = f"192.168.{100 + k}"
        hosts.append({"name": h, "ip": f"{net}.10/24", "gateway": f"{net}.1"})
        links.append(_link(f"leaf1:{k - 1}", f"{h}:0", f"{net}.0/24"))
    leaf = {"name": "leaf1", "role": "leaf", "asn": 65001,
            "loopback": "10.255.1.1/32", **_identity("52:54:00:aa:01:01", hardware, ALPHA32, 1)}
    return {"name": name, "switches": [leaf], "hosts": hosts, "links": links}


def fabric(spines: int, leaves: int, name: str = "fab", hardware: bool = False) -> dict:
    """Leaf-spine fabric: every leaf links to every spine, one host `h{j}` per leaf.

    Pattern of lab/topo/fabric.yml. Spines: ASN 65000, loopback 10.255.0.i/32,
    MAC 52:54:00:aa:00:ii. Leaves: ASN 65000+j, loopback 10.255.1.j/32, MAC
    52:54:00:aa:01:jj. Spine i port j-1 <-> leaf j port i-1, /31s from 10.0.0.0 in
    link order (spine-major). Leaf j port `spines` <-> h{j}, 192.168.{10+j}.0/24.

    hardware=True: MirLab `hardware` blocks instead of `mac` (same MACs as base_mac):
    leaves Alpha32, spines Beta16 while the leaves fit its 16 ports, else Alpha32. For
    2x2 that is lab/topo/fabric-mir.yml.
    """
    if spines < 1 or leaves < 1:
        raise ValueError("need at least one spine and one leaf")
    if max(leaves, spines + 1) > 32:
        raise ValueError("a switch would need more than 32 ports (S6000 SKU)")
    spine_hw = BETA16 if leaves <= 16 else ALPHA32
    switches = [{"name": f"spine{i}", "role": "spine", "asn": 65000, "loopback": f"10.255.0.{i}/32",
                 **_identity(f"52:54:00:aa:00:{i:02x}", hardware, spine_hw, i)}
                for i in range(1, spines + 1)]
    switches += [{"name": f"leaf{j}", "role": "leaf", "asn": 65000 + j, "loopback": f"10.255.1.{j}/32",
                  **_identity(f"52:54:00:aa:01:{j:02x}", hardware, ALPHA32,
                              # serials stay unique when spines are Alpha32 too
                              j if spine_hw == BETA16 else spines + j)}
                 for j in range(1, leaves + 1)]
    links = []
    for i in range(1, spines + 1):
        for j in range(1, leaves + 1):
            base = 2 * len(links)
            links.append(_link(f"spine{i}:{j - 1}", f"leaf{j}:{i - 1}",
                               f"10.0.{base // 256}.{base % 256}/31"))
    hosts = []
    for j in range(1, leaves + 1):
        net = f"192.168.{10 + j}"
        hosts.append({"name": f"h{j}", "ip": f"{net}.10/24", "gateway": f"{net}.1"})
        links.append(_link(f"leaf{j}:{spines}", f"h{j}:0", f"{net}.0/24"))
    return {"name": name, "switches": switches, "hosts": hosts, "links": links}


def write(d: dict, path: Path) -> Path:
    path = Path(path)
    path.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")
    return path
