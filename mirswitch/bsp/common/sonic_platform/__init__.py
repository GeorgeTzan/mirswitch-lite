"""MirLab sonic_platform: shared implementation, served for the platform named in
platform_info.py (placed next to this file by mirswitch.bsp.assemble)."""
__all__ = ["platform", "chassis", "eeprom", "fan", "fan_drawer", "psu", "thermal", "sfp"]

from . import platform  # noqa: E402,F401  (decode-syseeprom uses sonic_platform.platform)
