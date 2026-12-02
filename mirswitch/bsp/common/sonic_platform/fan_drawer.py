"""One fan per drawer. thermalctld only reaches chassis fans through fan drawers."""
from sonic_platform_base.fan_drawer_base import FanDrawerBase


class FanDrawer(FanDrawerBase):
    def __init__(self, index, fan):
        FanDrawerBase.__init__(self)
        self._index = index
        self._fan_list.append(fan)

    def get_name(self):
        return f"Drawer{self._index + 1}"

    def get_presence(self):
        return self._fan_list[0].get_presence()

    def get_status(self):
        return self._fan_list[0].get_status()

    def get_model(self):
        return "N/A"

    def get_serial(self):
        return "N/A"

    def get_position_in_parent(self):
        return self._index + 1

    def is_replaceable(self):
        return True

    def set_status_led(self, color):
        return True

    def get_status_led(self):
        return self._fan_list[0].get_status_led()

    def get_maximum_consumed_power(self):
        return 0.0
