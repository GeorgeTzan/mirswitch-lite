"""MirLab BSP tests.

The assembly tests run anywhere. The platform-API tests need sonic_platform_base,
which only the SONiC image has, so they skip on the VM venv. Run them in the image:

    docker run --rm --entrypoint python3 -v ~/mirswitch-lite:/repo -w /repo \
      -v ~/mirswitch-lite/.venv/lib/python3.12/site-packages:/venv-site:ro \
      -e PYTHONPATH=/repo:/venv-site mlab-sonic-vpp:latest \
      -m pytest -p no:cacheprovider tests/unit/test_bsp.py -q
"""
import importlib.util
import json
import sys

import pytest

from mirswitch import bsp, devicegen
from mirswitch.env import eeprom, hwstate
from mirswitch.env.platforms import PLATFORMS

ALPHA = "x86_64-mirlab_alpha32-r0"
BETA = "x86_64-mirlab_beta16-r0"
MAC = "52:54:00:12:34:01"


def _fields(name, serial="MLB16-0001"):
    p = PLATFORMS[name]
    return {
        "product_name": p.product_name,
        "part_number": p.hwsku,
        "serial_number": serial,
        "base_mac": MAC,
        "platform_name": name,
        "manufacturer": p.manufacturer,
        "vendor": p.manufacturer,
        "mac_count": 64,
    }


# --- assembly (no SONiC needed) ---------------------------------------------

def test_platform_info_names_a_platform():
    for name in (ALPHA, BETA):
        assert bsp.platform_dir(name).name in ("alpha32", "beta16")
    with pytest.raises(KeyError):
        bsp.platform_dir("x86_64-kvm_x86_64-r0")


def test_assemble_lays_out_one_package(tmp_path):
    for name in (ALPHA, BETA):
        pkg = bsp.assemble(name, tmp_path / name)
        assert pkg == tmp_path / name / "sonic_platform"
        for mod in ("__init__", "platform", "chassis", "eeprom", "fan", "fan_drawer",
                    "psu", "thermal", "sfp", "mirstate", "platform_info"):
            assert (pkg / f"{mod}.py").is_file(), mod
        spec = importlib.util.spec_from_file_location("pi", pkg / "platform_info.py")
        pi = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pi)
        assert pi.PLATFORM == name


def test_assemble_replaces_stale_package(tmp_path):
    bsp.assemble(ALPHA, tmp_path)
    (tmp_path / "sonic_platform" / "stale.py").write_text("")
    bsp.assemble(BETA, tmp_path)
    assert not (tmp_path / "sonic_platform" / "stale.py").exists()
    assert BETA in (tmp_path / "sonic_platform" / "platform_info.py").read_text()


def _load_mirstate(tmp_path, state_text):
    """mirstate.py on its own (it needs no sonic_platform_base), on a tmp state file."""
    spec = importlib.util.spec_from_file_location("mirstate_under_test", bsp.COMMON / "mirstate.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    hw = tmp_path / "hw-state.json"
    hw.write_text(state_text)
    m.HW_STATE_PATH = str(hw)
    return m


@pytest.mark.parametrize("flicker", ["null", "[]", '["sfps.0.rx_power_dbm"]', '"x"', "3"])
def test_state_tolerates_non_dict_flicker(tmp_path, flicker):
    """A malformed flicker section must not crash every BSP read."""
    s = hwstate.defaults(PLATFORMS[BETA], (0,))
    text = json.dumps({**s, "flicker": None}).replace('"flicker": null', f'"flicker": {flicker}')
    m = _load_mirstate(tmp_path, text)
    st = m.state()
    assert st["fans"] == s["fans"] and st["sfps"] == s["sfps"]
    assert m.item("fans", 0) == {"rpm": 9000, "status": "ok"}


@pytest.mark.parametrize("text", ["", "{", "[]", "null", '{"fans": 3}', '{"fans": [1]}'])
def test_state_never_raises_on_malformed_file(tmp_path, text):
    m = _load_mirstate(tmp_path, text)
    assert isinstance(m.state(), dict)
    assert m.item("fans", 0) == {}


# --- platform API (needs sonic_platform_base: in-image only) ---------------

def _drop_sonic_platform():
    for m in list(sys.modules):
        if m == "sonic_platform" or m.startswith("sonic_platform."):
            del sys.modules[m]


@pytest.fixture
def env(tmp_path, monkeypatch):
    pytest.importorskip("sonic_platform_base")

    class Env:
        def load(self, name, used_ports=(0, 1), serial="MLB16-0001", write_state=True):
            root = tmp_path / "bsp"
            bsp.assemble(name, root)
            self.eeprom = tmp_path / "eeprom.bin"
            self.eeprom.write_bytes(eeprom.encode(_fields(name, serial)))
            self.hw = tmp_path / "hw-state.json"
            if write_state:
                hwstate.save(str(self.hw), hwstate.defaults(PLATFORMS[name], used_ports))
            _drop_sonic_platform()
            monkeypatch.syspath_prepend(str(root))
            import sonic_platform
            from sonic_platform import mirstate
            monkeypatch.setattr(mirstate, "HW_STATE_PATH", str(self.hw))
            monkeypatch.setattr(mirstate, "EEPROM_PATH", str(self.eeprom))
            monkeypatch.setattr(mirstate, "POLL_S", 0.05)
            self.mirstate = mirstate
            self.chassis = sonic_platform.platform.Platform().get_chassis()
            return self.chassis

        def edit(self, fn):
            s = hwstate.load(str(self.hw))
            fn(s)
            hwstate.save(str(self.hw), s)

    yield Env()
    _drop_sonic_platform()


def test_chassis_identity_from_eeprom(env):
    from sonic_platform_base.chassis_base import ChassisBase
    c = env.load(BETA)
    assert isinstance(c, ChassisBase)
    assert c.get_model() == "MirLab-Beta16"
    assert c.get_name() == "MirLab Beta16"
    assert c.get_serial() == "MLB16-0001"
    assert c.get_base_mac() == MAC.upper()  # ChassisBase: "XX:XX:XX:XX:XX:XX"
    info = c.get_system_eeprom_info()
    assert info["0x24"] == MAC.upper() and info["0x28"] == BETA and info["0x2B"] == "MirLab"
    assert c.get_presence() and c.get_status()


def test_same_package_alpha32(env):
    c = env.load(ALPHA)
    assert c.get_model() == "MirLab-Alpha32"
    assert (c.get_num_fans(), c.get_num_psus(), c.get_num_thermals(), c.get_num_sfps()) == (4, 2, 3, 32)


def test_inventory_counts_and_drawers(env):
    c = env.load(BETA)
    assert c.get_num_fans() == 6 and len(c.get_all_fans()) == 6
    assert len(c.get_all_psus()) == 2 and len(c.get_all_thermals()) == 3
    assert len(c.get_all_sfps()) == 16
    drawers = c.get_all_fan_drawers()
    assert len(drawers) == 6 and all(d.get_num_fans() == 1 for d in drawers)
    assert drawers[1].get_all_fans()[0].get_name() == "Fan2"
    assert c.get_sfp(1).get_name() == "Ethernet8"


def test_fan_reads_state_on_every_call(env):
    c = env.load(BETA)
    fan = c.get_all_fans()[1]
    assert fan.get_speed() == 75  # 9000 of 12000 rpm
    assert fan.get_status() and fan.get_presence()
    env.edit(lambda s: s["fans"][1].update(rpm=0, status="fail"))
    assert fan.get_speed() == 0
    assert not fan.get_status()
    assert c.get_all_fans()[0].get_status()


def test_psu_and_thermal(env):
    c = env.load(BETA)
    psu = c.get_all_psus()[0]
    assert psu.get_status() and psu.get_presence() and psu.get_powergood_status()
    assert psu.get_voltage() == 12.0 and psu.get_power() == 180.0
    env.edit(lambda s: s["psus"][0].update(status="fail"))
    assert not psu.get_status() and not psu.get_powergood_status()
    t = c.get_all_thermals()[2]
    assert t.get_temperature() == 38.0 and t.get_high_threshold() == 80.0
    env.edit(lambda s: s["thermals"][2].update(temp_c=91.5))
    assert t.get_temperature() == 91.5


def test_sfp_info_and_power(env):
    c = env.load(BETA, used_ports=(0, 1))
    s0, s1, s5 = c.get_sfp(0), c.get_sfp(1), c.get_sfp(5)
    assert s0.get_presence() and not s5.get_presence()
    info = s0.get_transceiver_info()
    assert info["manufacturer"] == "MirLab" and info["model"] == "MirLab-QSFP"
    assert info["serial"] and info["serial"] != s1.get_transceiver_info()["serial"]
    assert info["serial"] == s0.get_transceiver_info()["serial"]
    assert s5.get_transceiver_info() is None
    assert s0.get_rx_power() == [-2.1] * 8 and s0.get_tx_power() == [-1.0] * 8
    env.edit(lambda s: s["sfps"]["0"].update(present=False))
    assert not s0.get_presence()


def test_flicker_applied(env, monkeypatch):
    c = env.load(BETA)
    env.edit(lambda s: s["flicker"].update(
        {"sfps.0.rx_power_dbm": {"low": -20.0, "high": -3.0, "period_s": 2}}))
    monkeypatch.setattr(env.mirstate.time, "time", lambda: 100.5)
    assert c.get_sfp(0).get_rx_power() == [-3.0] * 8
    monkeypatch.setattr(env.mirstate.time, "time", lambda: 101.5)
    assert c.get_sfp(0).get_rx_power() == [-20.0] * 8


def test_dom_real_value_one_snapshot(env, monkeypatch):
    """The DOM dict is built from one state read, flicker included."""
    c = env.load(BETA)
    env.edit(lambda s: s["flicker"].update(
        {"sfps.0.rx_power_dbm": {"low": -20.0, "high": -3.0, "period_s": 2}}))
    reads = []
    real_state = env.mirstate.state
    monkeypatch.setattr(env.mirstate, "state", lambda: reads.append(1) or real_state())
    monkeypatch.setattr(env.mirstate.time, "time", lambda: 100.5)
    dom = c.get_sfp(0).get_transceiver_dom_real_value()
    assert len(reads) == 1
    assert [dom[f"rx{i}power"] for i in range(1, 9)] == [-3.0] * 8
    assert [dom[f"tx{i}power"] for i in range(1, 9)] == [-1.0] * 8
    assert [dom[f"tx{i}bias"] for i in range(1, 9)] == [0.0] * 8
    assert "rx9power" not in dom and dom["temperature"] == 0.0 and dom["voltage"] == 0.0
    monkeypatch.setattr(env.mirstate.time, "time", lambda: 101.5)
    dom = c.get_sfp(0).get_transceiver_dom_real_value()
    assert [dom[f"rx{i}power"] for i in range(1, 9)] == [-20.0] * 8
    env.edit(lambda s: s["sfps"]["0"].update(present=False))
    reads.clear()
    assert c.get_sfp(0).get_transceiver_dom_real_value() is None and len(reads) == 1


XCVRD_OPTOE_METHODS = (
    "get_transceiver_status",
    "get_transceiver_info_firmware_versions", "get_transceiver_pm",
    "is_transceiver_vdm_supported", "is_vdm_statistic_supported",
    "get_transceiver_vdm_real_value_basic", "get_transceiver_vdm_real_value_statistic",
    "get_transceiver_vdm_flags", "get_transceiver_vdm_thresholds")


def test_sfp_has_the_optoe_methods_xcvrd_calls(env):
    """xcvrd's DOM/status/VDM/PM tasks call these; a missing one kills xcvrd. No module
    pages here, so they answer None like SfpOptoeBase without an xcvr api (the two flag
    methods answer {}, tested below)."""
    s = env.load(BETA).get_sfp(0)
    for m in XCVRD_OPTOE_METHODS:
        assert getattr(s, m)() is None, m


def test_missing_state_file_reads_as_absent(env):
    c = env.load(BETA, write_state=False)
    fan = c.get_all_fans()[0]
    assert not fan.get_presence() and not fan.get_status() and fan.get_speed() == 0
    assert not c.get_sfp(0).get_presence()
    assert c.get_model() == "MirLab-Beta16"


def test_eeprom_object_is_tlvinfo(env):
    """decode-syseeprom and syseepromd use chassis.get_eeprom()."""
    c = env.load(BETA)
    e = c.get_eeprom()
    data = e.read_eeprom()
    assert e.is_checksum_valid(data)[0]
    assert e.base_mac_addr(data).lower() == MAC
    assert e.serial_number_str(data) == "MLB16-0001"


def test_change_event_reports_sfp_removal(env):
    c = env.load(BETA)
    assert c.get_change_event(timeout=100) == (True, {"sfp": {}})
    env.edit(lambda s: s["sfps"]["1"].update(present=False))
    assert c.get_change_event(timeout=2000) == (True, {"sfp": {"1": "0"}})
    env.edit(lambda s: s["sfps"]["1"].update(present=True))
    assert c.get_change_event(timeout=2000) == (True, {"sfp": {"1": "1"}})


def test_legacy_eeprom_plugin(env, tmp_path):
    env.load(BETA)
    d = devicegen.write_device_dir(PLATFORMS[BETA], tmp_path / "dev")
    spec = importlib.util.spec_from_file_location("mir_eeprom_plugin", d / "plugins" / "eeprom.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.EEPROM_PATH = str(env.eeprom)
    b = mod.board("", "", "", "")
    data = b.read_eeprom()
    assert b.is_checksum_valid(data)[0]
    assert b.base_mac_addr(data).lower() == MAC


def test_status_led_before_any_set(env):
    c = env.load(BETA)
    assert c.get_status_led() == c.STATUS_LED_COLOR_GREEN


def test_sfp_flag_methods_return_empty_dicts(env):
    """xcvrd logs an error for None flags on every DOM poll; {} is silently skipped."""
    s = env.load(BETA).get_sfp(0)
    assert s.get_transceiver_dom_flags() == {} and s.get_transceiver_status_flags() == {}
