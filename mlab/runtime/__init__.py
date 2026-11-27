"""Switch runtimes by platform name.

RUNTIMES maps a platform name to its runtime class. Each class declares `vpp_based`: a
VPP-based runtime (vpp, and the mir platform, which subclasses VppRuntime and inherits True) runs
VPP's main loop, takes `poll_sleep_usec` as its second constructor argument, and reports
its recorded default through `default_poll_sleep_usec()`. Code that needs "does this
platform take poll-sleep?" asks is_vpp_based(platform), never compares platform names.
Likewise `hardware_from_eeprom` (mir): the switch's platform and MAC come from the
topology's `hardware` block through an EEPROM; ask uses_hardware(platform).
"""
from __future__ import annotations

from mlab.runtime.base import Runtime
from mlab.runtime.mir import MirRuntime
from mlab.runtime.vpp import VppRuntime
from mlab.runtime.vs import VsRuntime

RUNTIMES: dict[str, type] = {"vs": VsRuntime, "vpp": VppRuntime, "mir": MirRuntime}


class _Default:
    def __repr__(self) -> str:
        return "DEFAULT"


DEFAULT = _Default()
"""Sentinel for poll_sleep_usec: the platform's recorded default (None means stock VPP)."""


def platforms() -> tuple[str, ...]:
    return tuple(RUNTIMES)


def runtime_class(platform: str) -> type:
    try:
        return RUNTIMES[platform]
    except KeyError:
        raise ValueError(f"unknown platform {platform!r}") from None


def is_vpp_based(platform: str) -> bool:
    return bool(getattr(runtime_class(platform), "vpp_based", False))


def uses_hardware(platform: str) -> bool:
    """True for a platform whose switches take their platform, serial and system MAC from
    the topology's per-switch `hardware` block, written into an EEPROM (mir)."""
    return bool(getattr(runtime_class(platform), "hardware_from_eeprom", False))


def resolve_poll_sleep(platform: str, poll_sleep_usec=DEFAULT) -> int | None:
    """The poll-sleep a deploy of `platform` uses: None for a platform that is not VPP-based;
    for a VPP-based one the given value (None = stock VPP busy poll), or its default."""
    cls = runtime_class(platform)
    if not getattr(cls, "vpp_based", False):
        return None
    return cls.default_poll_sleep_usec() if poll_sleep_usec is DEFAULT else poll_sleep_usec


def get_runtime(platform: str, topo_name: str = "fab", poll_sleep_usec=DEFAULT) -> Runtime:
    """A runtime for `platform`. poll_sleep_usec is used by VPP-based platforms only."""
    cls = runtime_class(platform)
    if getattr(cls, "vpp_based", False):
        return cls(topo_name, resolve_poll_sleep(platform, poll_sleep_usec))
    return cls(topo_name)
