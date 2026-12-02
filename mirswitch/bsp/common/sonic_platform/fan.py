"""Chassis fan i <-> hw-state.json fans[i] = {"rpm": int, "status": "ok"|"fail"}."""
from sonic_platform_base.fan_base import FanBase

from . import mirstate

TARGET_RPM = 9000  # hwstate.defaults' nominal speed
TOLERANCE_PCT = 20


def _pct(rpm):
    return max(0, min(100, int(round(rpm * 100.0 / mirstate.FAN_MAX_RPM))))


class Fan(FanBase):
    def __init__(self, index):
        FanBase.__init__(self)
        self._index = index

    def _s(self):
        return mirstate.item("fans", self._index)

    def get_name(self):
        return f"Fan{self._index + 1}"

    def get_presence(self):
        s = self._s()
        return bool(s) and s.get("present", True) is not False

    def get_model(self):
        return "N/A"

    def get_serial(self):
        return "N/A"

    def get_status(self):
        return self.get_presence() and self._s().get("status") == "ok"

    def get_position_in_parent(self):
        return 1

    def is_replaceable(self):
        return True

    def get_direction(self):
        return self.FAN_DIRECTION_EXHAUST

    def get_speed(self):
        """Percentage of FAN_MAX_RPM (12000 rpm)."""
        return _pct(mirstate.num(self._s().get("rpm"), 0.0))

    def get_target_speed(self):
        return _pct(TARGET_RPM)

    def get_speed_tolerance(self):
        return TOLERANCE_PCT

    def set_speed(self, speed):
        return False

    def set_status_led(self, color):
        return True

    def get_status_led(self):
        return self.STATUS_LED_COLOR_GREEN if self.get_status() else self.STATUS_LED_COLOR_RED
