"""MirLab chassis. Identity comes from the system EEPROM, inventory from the
platform definition, and live readings from hw-state.json on every call."""
import time

from sonic_platform_base.chassis_base import ChassisBase

from mirswitch.env.eeprom import TLV

from . import mirstate
from .eeprom import Eeprom
from .fan import Fan
from .fan_drawer import FanDrawer
from .psu import Psu
from .sfp import Sfp
from .thermal import Thermal


class Chassis(ChassisBase):
    def __init__(self):
        ChassisBase.__init__(self)
        self._status_led = None  # get_status_led before any set: green
        self._platform = mirstate.platform()
        p = self._platform
        self._eeprom = Eeprom()
        self._fan_list = [Fan(i) for i in range(p.n_fans)]
        self._fan_drawer_list = [FanDrawer(i, f) for i, f in enumerate(self._fan_list)]
        self._psu_list = [Psu(i) for i in range(p.n_psus)]
        self._thermal_list = [Thermal(i) for i in range(p.n_thermals)]
        # Indexed by physical port = PortDef.index (0-based), as in port_config.ini.
        self._sfp_list = [Sfp(port) for port in p.ports]
        self._sfp_presence = self._presence()

    # --- identity --------------------------------------------------------
    def get_name(self):
        return mirstate.eeprom_fields().get("product_name", self._platform.product_name)

    def get_model(self):
        return self._platform.hwsku

    def get_serial(self):
        return mirstate.eeprom_fields().get("serial_number", "N/A")

    def get_revision(self):
        return str(mirstate.eeprom_fields().get("device_version", "N/A"))

    def get_presence(self):
        return True

    def get_status(self):
        return True

    def get_position_in_parent(self):
        return -1

    def is_replaceable(self):
        return False

    def get_base_mac(self):
        mac = mirstate.eeprom_fields().get("base_mac")
        return mac.upper() if mac else None

    def get_system_eeprom_info(self):
        out = {}
        for name, value in mirstate.eeprom_fields().items():
            if name == "base_mac":
                value = value.upper()
            out[f"0x{TLV[name]:02X}"] = str(value)
        return out

    def get_reboot_cause(self):
        return (self.REBOOT_CAUSE_NON_HARDWARE, None)

    # --- status LED (no LED to drive) -------------------------------------
    def set_status_led(self, color):
        self._status_led = color
        return True

    def get_status_led(self):
        return self._status_led or self.STATUS_LED_COLOR_GREEN

    # --- SFP insert/remove events -------------------------------------------
    def _presence(self):
        sfps = mirstate.state().get("sfps")
        sfps = sfps if isinstance(sfps, dict) else {}
        out = {}
        for i in range(len(self._sfp_list)):
            s = sfps.get(str(i))
            out[str(i)] = isinstance(s, dict) and s.get("present") is True
        return out

    def get_change_event(self, timeout=0):
        """Poll hw-state.json for SFP presence changes. timeout in ms, 0 = block."""
        deadline = None if not timeout else time.monotonic() + timeout / 1000.0
        while True:
            now = self._presence()
            changes = {k: "1" if v else "0" for k, v in now.items()
                       if v != self._sfp_presence.get(k)}
            if changes:
                self._sfp_presence = now
                return True, {"sfp": changes}
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    return True, {"sfp": {}}
                time.sleep(min(mirstate.POLL_S, left))
            else:
                time.sleep(mirstate.POLL_S)
