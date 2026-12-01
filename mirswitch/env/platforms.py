"""Fictional MirLab platform definitions (stdlib only)."""
from dataclasses import dataclass


@dataclass(frozen=True)
class PortDef:
    index: int
    lanes: tuple
    speed_g: int
    breakout_modes: tuple


@dataclass(frozen=True)
class Platform:
    name: str
    hwsku: str
    manufacturer: str
    product_name: str
    ports: tuple
    n_fans: int
    n_psus: int
    n_thermals: int


def _ports(count, lanes_per_port, speed_g, modes):
    return tuple(
        PortDef(
            index=i,
            lanes=tuple(range(i * lanes_per_port, (i + 1) * lanes_per_port)),
            speed_g=speed_g,
            breakout_modes=modes,
        )
        for i in range(count)
    )


PLATFORMS = {
    "x86_64-mirlab_alpha32-r0": Platform(
        name="x86_64-mirlab_alpha32-r0",
        hwsku="MirLab-Alpha32",
        manufacturer="MirLab",
        product_name="MirLab Alpha32",
        ports=_ports(32, 4, 100, ("1x100G",)),
        n_fans=4,
        n_psus=2,
        n_thermals=3,
    ),
    "x86_64-mirlab_beta16-r0": Platform(
        name="x86_64-mirlab_beta16-r0",
        hwsku="MirLab-Beta16",
        manufacturer="MirLab",
        product_name="MirLab Beta16",
        ports=_ports(16, 8, 200, ("1x200G", "2x100G")),
        n_fans=6,
        n_psus=2,
        n_thermals=3,
    ),
}
