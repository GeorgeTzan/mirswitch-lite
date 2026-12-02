"""Thermal i <-> hw-state.json thermals[i] = {"temp_c": C, "high_c": C}."""
from sonic_platform_base.thermal_base import ThermalBase

from . import mirstate


class Thermal(ThermalBase):
    def __init__(self, index):
        ThermalBase.__init__(self)
        self._index = index

    def _s(self):
        return mirstate.item("thermals", self._index)

    def get_name(self):
        return f"Thermal {self._index + 1}"

    def get_presence(self):
        return bool(self._s())

    def get_model(self):
        return "N/A"

    def get_serial(self):
        return "N/A"

    def get_status(self):
        return self.get_presence()

    def get_position_in_parent(self):
        return self._index + 1

    def is_replaceable(self):
        return False

    def get_temperature(self):
        return mirstate.num(self._s().get("temp_c"), 0.0)

    def get_high_threshold(self):
        return mirstate.num(self._s().get("high_c"), 0.0)
