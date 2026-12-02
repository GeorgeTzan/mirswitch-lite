"""State readers shared by the MirLab BSP.

Every platform-API call reads the files again: no caching. The paths are module
constants so tests can point them at tmp files (set mirstate.HW_STATE_PATH).
A missing or unreadable hw-state file reads as empty, so every device looks
absent rather than crashing the pmon daemons.
"""
import time

from mirswitch.env import eeprom as _eeprom
from mirswitch.env import hwstate
from mirswitch.env.platforms import PLATFORMS

HW_STATE_PATH = "/etc/mirswitch/hw-state.json"
EEPROM_PATH = _eeprom.EEPROM_PATH
POLL_S = 1.0  # get_change_event polling interval

FAN_MAX_RPM = 12000


def platform():
    from . import platform_info
    return PLATFORMS[platform_info.PLATFORM]


def state():
    """The effective hw-state now. Never raises: an unreadable file reads as {},
    and a malformed flicker section is ignored (the static values still apply)."""
    try:
        s = hwstate.load(HW_STATE_PATH)
    except (OSError, ValueError):
        return {}
    if not isinstance(s, dict):
        return {}
    if not isinstance(s.get("flicker", {}), dict):
        s = dict(s, flicker={})
    try:
        return hwstate.effective(s, time.time())
    except Exception:  # noqa: BLE001 - a bad flicker spec must not take down pmon reads
        return dict(s, flicker={})


def item(kind, key):
    """state()[kind][key] as a dict, or {} if absent. key: list index or sfps key."""
    node = state().get(kind)
    try:
        v = node[key]
    except (KeyError, IndexError, TypeError):
        return {}
    return v if isinstance(v, dict) else {}


def eeprom_fields():
    """Decoded system EEPROM fields, or {} if the file is missing or corrupt."""
    try:
        with open(EEPROM_PATH, "rb") as f:
            return _eeprom.decode(f.read())
    except (OSError, _eeprom.EepromError):
        return {}


def num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def nums(v):
    if not isinstance(v, list):
        return []
    return [num(x) for x in v]
