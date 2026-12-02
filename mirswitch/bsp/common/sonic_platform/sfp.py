"""Front-panel port p (0-based PortDef.index) <-> hw-state.json sfps["<p>"] =
{"present": bool, "vendor": str, "rx_power_dbm": [..], "tx_power_dbm": [..]}.

There is no module EEPROM to page through: the SfpBase methods answer straight
from the state file, and get_xcvr_api() is None. Powers are lists in dBm.
"""
from sonic_platform_base.sfp_base import SfpBase

from . import mirstate

MODEL = "MirLab-QSFP"


class Sfp(SfpBase):
    def __init__(self, port):
        SfpBase.__init__(self)
        self._port = port  # PortDef

    def _s(self):
        return mirstate.item("sfps", str(self._port.index))

    # --- device ----------------------------------------------------------
    def get_name(self):
        return f"Ethernet{self._port.lanes[0]}"

    def get_presence(self):
        return self._s().get("present") is True

    def get_model(self):
        return MODEL if self.get_presence() else "N/A"

    def get_serial(self):
        if not self.get_presence():
            return "N/A"
        sw = mirstate.eeprom_fields().get("serial_number", "UNKNOWN")
        return f"{sw}-P{self._port.index + 1:02d}"

    def get_status(self):
        return self.get_presence()

    def get_position_in_parent(self):
        return self._port.index

    def is_replaceable(self):
        return True

    # --- no EEPROM pages -------------------------------------------------
    def read_eeprom(self, offset, num_bytes):
        return None

    def write_eeprom(self, offset, num_bytes, write_buffer):
        return False

    def get_xcvr_api(self):
        return None

    def refresh_xcvr_api(self):
        return None

    # --- transceiver info / DOM --------------------------------------------
    def get_transceiver_info(self):
        s = self._s()
        if s.get("present") is not True:
            return None
        n = len(self._port.lanes)
        return {
            "type": "QSFP28 or later",
            "type_abbrv_name": "QSFP28",
            "hardware_rev": "1.0",
            "vendor_rev": "1.0",
            "serial": self.get_serial(),
            "manufacturer": str(s.get("vendor", mirstate.platform().manufacturer)),
            "model": MODEL,
            "connector": "MPO 1x12",
            "encoding": "Unspecified",
            "ext_identifier": "N/A",
            "ext_rateselect_compliance": "N/A",
            "cable_type": "Length Cable Assembly(m)",
            "cable_length": 0.0,
            "nominal_bit_rate": 255,
            "specification_compliance": str(
                {"Extended Specification Compliance": f"{self._port.speed_g}G emulated optic"}),
            "vendor_date": "2026-12-01",
            "vendor_oui": "N/A",
            "application_advertisement": "N/A",
            "host_lane_count": n,
            "media_lane_count": n,
        }

    # Powers are in dBm (what xcvrd's TRANSCEIVER_DOM_SENSOR and `show` expect), not the
    # mW SfpBase's docstring names: a caller converting with 10*log10(x) would fail.
    def get_rx_power(self):
        s = self._s()
        return mirstate.nums(s.get("rx_power_dbm")) if s.get("present") is True else None

    def get_tx_power(self):
        s = self._s()
        return mirstate.nums(s.get("tx_power_dbm")) if s.get("present") is True else None

    def get_tx_bias(self):
        return [0.0] * len(self._port.lanes) if self.get_presence() else None

    def get_temperature(self):
        return 0.0 if self.get_presence() else None

    def get_voltage(self):
        return 0.0 if self.get_presence() else None

    def get_transceiver_dom_real_value(self):
        """rxNpower/txNpower (dBm), txNbias, temperature, voltage from one state snapshot."""
        s = self._s()
        if s.get("present") is not True:
            return None
        out = {"temperature": 0.0, "voltage": 0.0}
        for key, vals in (("rx{}power", mirstate.nums(s.get("rx_power_dbm"))),
                          ("tx{}power", mirstate.nums(s.get("tx_power_dbm"))),
                          ("tx{}bias", [0.0] * len(self._port.lanes))):
            for i, v in enumerate(vals, 1):
                out[key.format(i)] = v
        return out

    # SfpOptoeBase methods xcvrd's DOM/status/VDM/PM tasks call at this pin (AttributeError
    # kills xcvrd otherwise). SfpOptoeBase answers None when there is no xcvr api, and so do
    # we: the module has no flags, status, firmware, VDM or PM pages to report. Except the
    # two flag methods: xcvrd logs an error for None flags on every poll and skips {}.
    def get_transceiver_dom_flags(self):
        return {}

    def get_transceiver_status(self):
        return None

    def get_transceiver_status_flags(self):
        return {}

    def get_transceiver_info_firmware_versions(self):
        return None

    def get_transceiver_pm(self):
        return None

    def is_transceiver_vdm_supported(self):
        return None

    def is_vdm_statistic_supported(self):
        return None

    def get_transceiver_vdm_real_value_basic(self):
        return None

    def get_transceiver_vdm_real_value_statistic(self):
        return None

    def get_transceiver_vdm_flags(self):
        return None

    def get_transceiver_vdm_thresholds(self):
        return None

    def get_transceiver_bulk_status(self):
        return self.get_transceiver_dom_real_value()

    def get_transceiver_threshold_info(self):
        return {}

    def get_tx_fault(self):
        return [False] * len(self._port.lanes) if self.get_presence() else None

    def get_tx_disable(self):
        return [False] * len(self._port.lanes) if self.get_presence() else None

    def get_tx_disable_channel(self):
        return 0

    def get_reset_status(self):
        return False

    def get_lpmode(self):
        return False

    def get_power_override(self):
        return False

    def get_power_override_support(self):
        return False

    def get_error_description(self):
        return self.SFP_STATUS_OK if self.get_presence() else self.SFP_STATUS_UNPLUGGED
