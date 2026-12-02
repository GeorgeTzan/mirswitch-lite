import json
import re

import pytest

from mirswitch import devicegen
from mirswitch.env.platforms import PLATFORMS

ALPHA = PLATFORMS["x86_64-mirlab_alpha32-r0"]
BETA = PLATFORMS["x86_64-mirlab_beta16-r0"]


def _ini_rows(path):
    lines = path.read_text().splitlines()
    return lines[0], [l.split() for l in lines[1:] if l.strip()]


def test_writes_under_platform_name(tmp_path):
    d = devicegen.write_device_dir(BETA, tmp_path)
    assert d == tmp_path / BETA.name
    for rel in ("platform.json", "default_sku", "platform_env.conf",
                "MirLab-Beta16/port_config.ini", "MirLab-Beta16/hwsku.json",
                "MirLab-Beta16/lanemap.ini", "plugins/eeprom.py"):
        assert (d / rel).is_file(), rel


def test_beta16_platform_json_breakout(tmp_path):
    d = devicegen.write_device_dir(BETA, tmp_path)
    pj = json.loads((d / "platform.json").read_text())
    e0 = pj["interfaces"]["Ethernet0"]
    assert set(e0["breakout_modes"]) == {"1x200G", "2x100G"}
    assert e0["lanes"] == "0,1,2,3,4,5,6,7"
    assert e0["index"] == ",".join(["0"] * 8)
    assert len(e0["breakout_modes"]["2x100G"]) == 2
    assert len(e0["breakout_modes"]["1x200G"]) == 1
    assert len(pj["interfaces"]) == 16


def test_alpha32_platform_json_no_breakout(tmp_path):
    d = devicegen.write_device_dir(ALPHA, tmp_path)
    pj = json.loads((d / "platform.json").read_text())
    assert len(pj["interfaces"]) == 32
    e4 = pj["interfaces"]["Ethernet4"]
    assert list(e4["breakout_modes"]) == ["1x100G"]
    assert e4["lanes"] == "4,5,6,7"
    assert e4["index"] == "1,1,1,1"


def test_port_names_by_lane(tmp_path):
    for plat, second in ((BETA, "Ethernet8"), (ALPHA, "Ethernet4")):
        d = devicegen.write_device_dir(plat, tmp_path)
        names = list(json.loads((d / "platform.json").read_text())["interfaces"])
        assert names[1] == second
        _, rows = _ini_rows(d / plat.hwsku / "port_config.ini")
        assert rows[1][0] == second
        assert devicegen.port_name(plat.ports[1]) == second


def test_port_config_ini_columns(tmp_path):
    d = devicegen.write_device_dir(BETA, tmp_path)
    header, rows = _ini_rows(d / "MirLab-Beta16" / "port_config.ini")
    assert header == "# name lanes alias index speed"
    assert len(rows) == 16
    assert all(len(r) == 5 for r in rows)
    name, lanes, alias, index, speed = rows[2]
    assert (name, lanes, index, speed) == ("Ethernet16", "16,17,18,19,20,21,22,23", "2", "200000")


def test_aliases_agree_between_files(tmp_path):
    """port_config.ini aliases must be the default mode's aliases in platform.json (DPB)."""
    for plat in (ALPHA, BETA):
        d = devicegen.write_device_dir(plat, tmp_path)
        pj = json.loads((d / "platform.json").read_text())["interfaces"]
        hw = json.loads((d / plat.hwsku / "hwsku.json").read_text())["interfaces"]
        _, rows = _ini_rows(d / plat.hwsku / "port_config.ini")
        assert set(hw) == set(pj)
        for name, alias in ((r[0], r[2]) for r in rows):
            mode = hw[name]["default_brkout_mode"]
            assert pj[name]["breakout_modes"][mode] == [alias]


def test_hwsku_json_default_mode(tmp_path):
    d = devicegen.write_device_dir(BETA, tmp_path)
    hw = json.loads((d / "MirLab-Beta16" / "hwsku.json").read_text())
    assert hw["interfaces"]["Ethernet0"] == {"default_brkout_mode": "1x200G"}
    d = devicegen.write_device_dir(ALPHA, tmp_path)
    hw = json.loads((d / "MirLab-Alpha32" / "hwsku.json").read_text())
    assert hw["interfaces"]["Ethernet124"] == {"default_brkout_mode": "1x100G"}


def test_split_subports_take_first_lane_of_each_split():
    assert devicegen.split(BETA.ports[1], "2x100G") == [
        ("Ethernet8", (8, 9, 10, 11), 100),
        ("Ethernet12", (12, 13, 14, 15), 100),
    ]
    assert devicegen.split(BETA.ports[1], "1x200G") == [("Ethernet8", tuple(range(8, 16)), 200)]
    with pytest.raises(ValueError):
        devicegen.split(BETA.ports[0], "3x50G")


def test_default_sku_and_lanemap(tmp_path):
    d = devicegen.write_device_dir(ALPHA, tmp_path)
    assert (d / "default_sku").read_text() == "MirLab-Alpha32 t1\n"
    lm = (d / "MirLab-Alpha32" / "lanemap.ini").read_text().splitlines()
    assert lm[0] == "eth1:0,1,2,3"
    assert lm[31] == "eth32:124,125,126,127"


def test_eeprom_plugin_points_at_mirswitch_bin(tmp_path):
    d = devicegen.write_device_dir(BETA, tmp_path)
    src = (d / "plugins" / "eeprom.py").read_text()
    compile(src, "eeprom.py", "exec")
    assert "/etc/mirswitch/eeprom.bin" in src
    assert re.search(r"^class board\(", src, re.M)


def test_no_real_vendor_names(tmp_path):
    banned = ("force10", "dell", "mellanox", "nvidia", "arista", "accton", "broadcom",
              "bcm", "celestica", "juniper", "cisco", "marvell", "edgecore", "quanta",
              "fortygige", "kvm")
    for plat in (ALPHA, BETA):
        d = devicegen.write_device_dir(plat, tmp_path)
        for f in d.rglob("*"):
            if f.is_file():
                text = f.read_text().lower()
                for word in banned:
                    assert word not in text, (f, word)


def test_main_writes_every_platform(tmp_path):
    assert devicegen.main([str(tmp_path)]) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(PLATFORMS)


def test_sai_profiles_select_vpp(tmp_path):
    """syncd_init_common.sh (asic_type vpp) runs syncd -p <hwsku>/sai_vpp.profile; saivs
    needs SAI_VS_SWITCH_TYPE (no vendor chip type) and the lanemap that start.sh filters."""
    for plat in (ALPHA, BETA):
        d = devicegen.write_device_dir(plat, tmp_path) / plat.hwsku
        for name in ("sai_vpp.profile", "sai.profile"):
            kv = dict(l.split("=", 1) for l in (d / name).read_text().splitlines())
            assert kv["SAI_VS_SWITCH_TYPE"] == "SAI_VS_SWITCH_TYPE_VPP"
            assert kv["SAI_VS_INTERFACE_LANE_MAP_FILE"] == "/usr/share/sonic/hwsku/lanemap.ini"
            assert kv["SAI_VS_HOSTIF_USE_TAP_DEVICE"] == "true"


def test_platform_level_files(tmp_path):
    d = devicegen.write_device_dir(BETA, tmp_path)
    assert (d / "platform_asic").read_text() == "vpp\n"
    assert (d / "asic.conf").read_text() == "NUM_ASIC=1\n"
    ctl = json.loads((d / "pmon_daemon_control.json").read_text())
    assert ctl["skip_psud"] is False and ctl["skip_thermalctld"] is False
    assert ctl["skip_syseepromd"] is False and ctl["skip_ledd"] is True


def test_pg_profile_lookup_covers_port_speeds(tmp_path):
    for plat in (ALPHA, BETA):
        d = devicegen.write_device_dir(plat, tmp_path) / plat.hwsku
        rows = [l.split() for l in (d / "pg_profile_lookup.ini").read_text().splitlines()
                if l.strip() and not l.startswith("#")]
        speeds = {int(r[0]) for r in rows}
        for p in plat.ports:
            for mode in p.breakout_modes:
                for _, _, g in devicegen.split(p, mode):
                    assert g * 1000 in speeds
        assert {r[1] for r in rows} == {"5m", "40m", "300m"} and all(len(r) == 7 for r in rows)
