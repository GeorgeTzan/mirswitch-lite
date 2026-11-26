"""Network helpers. Naming only for now; veth/netns plumbing lives in the runtimes."""
from __future__ import annotations

import re
from typing import Literal

from mlab import _sh


def veth_name(topo_name: str, link_index: int, side: Literal["a", "b"]) -> str:
    """Interface name <=15 chars (IFNAMSIZ-1), unique per (topo, link, side).

    3-char topo prefix + 2+ digit index + side: 6 chars for index < 100.
    """
    return f"{topo_name[:3]}{link_index:02d}{side}"


# --- veth plumbing (needs root; privileged calls go through sudo) -----------

def create_links(topo) -> dict[tuple[str, int, int | None], str]:
    """Create one veth pair per link; the 'a' end goes to link.a's node, 'b' to link.b's.
    Keyed by (node, port, sub): each subport of a split port is its own link, so its own veth."""
    out: dict[tuple[str, int, int | None], str] = {}
    for i, link in enumerate(topo.links):
        a, b = veth_name(topo.name, i, "a"), veth_name(topo.name, i, "b")
        _sh.run(_sh.priv(["ip", "link", "add", a, "type", "veth", "peer", "name", b]))
        out[(link.a.node, link.a.port, link.a.sub)] = a
        out[(link.b.node, link.b.port, link.b.sub)] = b
    return out


def existing_links(topo) -> list[str]:
    """Names of the veth ends on the host that look like this topology's."""
    pat = re.compile(rf"^{re.escape(topo.name[:3])}\d{{2,}}[ab]$")
    listing = _sh.run(["ip", "-o", "link", "show"], check=False)
    out = []
    for line in listing.splitlines():
        parts = line.split(":", 2)
        if len(parts) < 2:
            continue
        name = parts[1].strip().split("@")[0]
        if pat.match(name):
            out.append(name)
    return out


def destroy_links(topo) -> None:
    """Delete every veth named like this topology's, whether or not created this run."""
    for name in existing_links(topo):
        # deleting one end removes the peer; the peer may already be gone
        _sh.run(_sh.priv(["ip", "link", "del", name]), check=False)
