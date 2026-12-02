"""PSU i <-> hw-state.json psus[i] = {"status": "ok"|"fail", "voltage": V, "power_w": W}."""
from sonic_platform_base.psu_base import PsuBase

from . import mirstate


class Psu(PsuBase):
    def __init__(self, index):
        PsuBase.__init__(self)
        self._index = index

    def _s(self):
        return mirstate.item("psus", self._index)

    def get_name(self):
        return f"PSU {self._index + 1}"

    def get_presence(self):
        s = self._s()
        return bool(s) and s.get("present", True) is not False

    def get_model(self):
        return "N/A"

    def get_serial(self):
        return "N/A"

    def get_revision(self):
        return "N/A"

    def get_status(self):
        return self.get_presence() and self._s().get("status") == "ok"

    def get_powergood_status(self):
        return self.get_status()

    def get_position_in_parent(self):
        return self._index + 1

    def is_replaceable(self):
        return True

    def get_voltage(self):
        return mirstate.num(self._s().get("voltage"), 0.0)

    def get_power(self):
        return mirstate.num(self._s().get("power_w"), 0.0)

    def get_current(self):
        v = self.get_voltage()
        return round(self.get_power() / v, 3) if v else 0.0

    def set_status_led(self, color):
        return True

    def get_status_led(self):
        return self.STATUS_LED_COLOR_GREEN if self.get_status() else self.STATUS_LED_COLOR_RED
