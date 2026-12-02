"""Generate SONiC device directories for the MirLab platforms (stdlib only).

write_device_dir(platform, root) writes root/<platform.name>/:

  platform.json              interfaces with lanes, index and DPB breakout_modes
  default_sku                "<hwsku> t1"
  platform_env.conf
  plugins/eeprom.py          legacy plugin: TlvInfo decoder on /etc/mirswitch/eeprom.bin
  <hwsku>/hwsku.json         default breakout mode per port (the first listed mode)
  <hwsku>/port_config.ini    default-mode ports: name lanes alias index speed
  <hwsku>/lanemap.ini        eth<n>:<lanes>, one line per default-mode port (saivpp)
  <hwsku>/sai_vpp.profile    saivs profile syncd loads for asic_type vpp (SAI_VS_SWITCH_TYPE_VPP)
  <hwsku>/sai.profile        the same text
  <hwsku>/pg_profile_lookup.ini  buffermgrd's static PG profiles, one row per port speed
  platform_asic, asic.conf   "vpp" and NUM_ASIC=1, as the kvm platform has
  pmon_daemon_control.json   which platform daemons mlab-mirswitch runs (skip_* flags)

Port names follow SONiC: a port (or breakout subport) is Ethernet<first lane>.
The physical index is the 0-based PortDef.index, the same index the BSP's
Chassis.get_sfp() and hw-state.json's "sfps" keys use.

CLI: python3 -m mirswitch.devicegen <root>   (writes every platform)
"""
import json
import re
import sys
from pathlib import Path

from mirswitch.env.eeprom import EEPROM_PATH
from mirswitch.env.platforms import PLATFORMS


_MODE = re.compile(r"^(\d+)x(\d+)G$")

# saivs (sonic-sairedis vslib) profile. No vendor chip type: the VPP switch type is the
# vendor-neutral one, and syncd_init_common.sh loads sai_vpp.profile for asic_type vpp.
# No core-port-index or fabric lane maps: an NPU switch does not need them (the kvm
# profile names a coreportindexmap.ini that does not exist either).
SAI_PROFILE = (
    "SAI_VS_SWITCH_TYPE=SAI_VS_SWITCH_TYPE_VPP\n"
    "SAI_VS_HOSTIF_USE_TAP_DEVICE=true\n"
    "SAI_VS_INTERFACE_LANE_MAP_FILE=/usr/share/sonic/hwsku/lanemap.ini\n"
)

# The platform daemons mlab-mirswitch runs (lab/images/mirswitch/mirswitch.conf).
PMON_DAEMON_CONTROL = {
    "skip_ledd": True,
    "skip_pcied": True,
    "skip_ycabled": True,
    "skip_psud": False,
    "skip_thermalctld": False,
    "skip_syseepromd": False,
    "skip_xcvrd": False,
}

# buffermgrd -l pg_profile_lookup.ini: generic lossless PG numbers (as the kvm hwsku's).
_PG_ROW = "56368     18432   55120  -3        2496"

_EEPROM_PLUGIN = '''\
"""MirLab system EEPROM (legacy plugin interface).

daemon_base.load_platform_util("eeprom", "board") loads this file when
sonic_platform cannot be imported. The EEPROM is a file written before boot.
"""
from sonic_platform_base.sonic_eeprom import eeprom_tlvinfo

EEPROM_PATH = "{path}"


class board(eeprom_tlvinfo.TlvInfoDecoder):
    def __init__(self, name, path, cpld_root, ro):
        super().__init__(EEPROM_PATH, 0, "", True)
'''


def port_name(port):
    return f"Ethernet{port.lanes[0]}"


def split(port, mode):
    """[(name, lanes, speed_g)] for port in breakout mode 'NxSG'."""
    m = _MODE.match(mode)
    if not m:
        raise ValueError(f"bad breakout mode {mode!r}")
    n, speed = int(m.group(1)), int(m.group(2))
    if n < 1 or len(port.lanes) % n:
        raise ValueError(f"port {port.index}: {mode} does not divide {len(port.lanes)} lanes")
    w = len(port.lanes) // n
    return [(f"Ethernet{port.lanes[k * w]}", tuple(port.lanes[k * w:(k + 1) * w]), speed)
            for k in range(n)]


def aliases(port, mode):
    """platform.json breakout_modes aliases of port in mode: Eth<index+1>/<sub+1>."""
    return [f"Eth{port.index + 1}/{k + 1}" for k in range(len(split(port, mode)))]


def _csv(xs):
    return ",".join(str(x) for x in xs)


def platform_json(platform):
    interfaces = {}
    for p in platform.ports:
        interfaces[port_name(p)] = {
            "index": _csv([p.index] * len(p.lanes)),
            "lanes": _csv(p.lanes),
            "breakout_modes": {m: aliases(p, m) for m in p.breakout_modes},
        }
    return {"interfaces": interfaces}


def hwsku_json(platform, modes=None):
    """Breakout mode per port: modes[port index] where given (mlab writes this for a
    switch split at deploy), else the port's first listed mode (the image's default)."""
    modes = modes or {}
    out = {}
    for p in platform.ports:
        mode = modes.get(p.index, p.breakout_modes[0])
        if mode not in p.breakout_modes:
            raise ValueError(f"port {p.index}: breakout {mode} not supported "
                             f"(supported: {', '.join(p.breakout_modes)})")
        out[port_name(p)] = {"default_brkout_mode": mode}
    return {"interfaces": out}


def _default_subports(platform):
    """[(port, name, lanes, speed_g, alias)] in the default mode, in port order."""
    out = []
    for p in platform.ports:
        mode = p.breakout_modes[0]
        for (name, lanes, speed), alias in zip(split(p, mode), aliases(p, mode)):
            out.append((p, name, lanes, speed, alias))
    return out


def port_config_ini(platform):
    lines = ["# name lanes alias index speed"]
    for p, name, lanes, speed, alias in _default_subports(platform):
        lines.append(f"{name} {_csv(lanes)} {alias} {p.index} {speed * 1000}")
    return "\n".join(lines) + "\n"


def lanemap_ini(platform):
    return "".join(f"eth{i + 1}:{_csv(lanes)}\n"
                   for i, (_, _, lanes, _, _) in enumerate(_default_subports(platform)))


def _speeds_g(platform):
    return sorted({g for p in platform.ports for m in p.breakout_modes for _, _, g in split(p, m)})


def pg_profile_lookup_ini(platform):
    lines = ["# PG lossless profiles.", "# speed cable size      xon     xoff   threshold xon_offset"]
    for cable in ("5m", "40m", "300m"):
        for g in _speeds_g(platform):
            lines.append(f"{g * 1000:>7}  {cable:<4} {_PG_ROW}")
    return "\n".join(lines) + "\n"


def write_device_dir(platform, root):
    d = Path(root) / platform.name
    sku = d / platform.hwsku
    (d / "plugins").mkdir(parents=True, exist_ok=True)
    sku.mkdir(parents=True, exist_ok=True)
    (d / "platform.json").write_text(json.dumps(platform_json(platform), indent=4) + "\n")
    (d / "default_sku").write_text(f"{platform.hwsku} t1\n")
    (d / "platform_env.conf").write_text(
        f"# {platform.product_name}: emulated platform, no platform-specific environment\n")
    (d / "plugins" / "eeprom.py").write_text(_EEPROM_PLUGIN.format(path=EEPROM_PATH))
    (sku / "hwsku.json").write_text(json.dumps(hwsku_json(platform), indent=4) + "\n")
    (sku / "port_config.ini").write_text(port_config_ini(platform))
    (sku / "lanemap.ini").write_text(lanemap_ini(platform))
    (sku / "sai_vpp.profile").write_text(SAI_PROFILE)
    (sku / "sai.profile").write_text(SAI_PROFILE)
    (sku / "pg_profile_lookup.ini").write_text(pg_profile_lookup_ini(platform))
    (d / "platform_asic").write_text("vpp\n")
    (d / "asic.conf").write_text("NUM_ASIC=1\n")
    (d / "pmon_daemon_control.json").write_text(json.dumps(PMON_DAEMON_CONTROL, indent=4) + "\n")
    return d


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python3 -m mirswitch.devicegen <root>", file=sys.stderr)
        return 2
    for p in PLATFORMS.values():
        print(write_device_dir(p, argv[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
