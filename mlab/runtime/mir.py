"""mir runtime: one mlab-mirswitch:m5 container per switch (SONiC-VPP + MirLab BSPs;
its SAI-VPP carries the semantic adaptor, patches/sairedis/series; and its VPP is
eVPP, patches/vpp/series).

MirRuntime is VppRuntime on another image, so it inherits the VPP-based parts unchanged:
poll-sleep (vpp_based), the gated boot, AF_PACKET veths renamed eth1..N, the staged config,
and the memory estimate (vpp.MEM_ESTIMATE_MB until mir is measured). What differs:

- The switch's hardware comes from the topology's `hardware: {platform, serial, base_mac}`
  block (a TopologyError without one). While the container waits at the gate, mlab writes
  it as the system EEPROM (/etc/mirswitch/eeprom.bin, ONIE TlvInfo with the platform's
  product data) together with hw-state.json (hwstate.defaults for the ports in use). When
  the gate opens, the image's ONIE step (first line of start_sonic.sh) reads the EEPROM and
  picks the platform, hwsku and BSP, so both files must be in place before the gate.
- port_config.ini.orig goes to the MirLab hwsku dir, not the kvm one: start.sh filters it by
  the present eth* lanes and mirsw-ifmap maps veths to ports through it. With it go the
  switch's own hwsku.json (its breakout modes) and lanemap.ini (one eth line per port or
  breakout subport, in veth order): the image's list the default-mode ports only.
- The system MAC. SONiC does not take it from the EEPROM at this pin: start.sh renders
  init_cfg.json with system_mac from `ip link show eth0`, and a --network none container
  has no eth0, so DEVICE_METADATA.mac would be empty (configgen writes none for mir). So,
  inside the container, after the ONIE step and right before supervisord, MAC_SCRIPT sets
  DEVICE_METADATA.localhost.mac in config_db.json from `decode-syseeprom -m` (the BSP's
  EEPROM read). The EEPROM stays the only source; a bad or missing MAC stops the boot.
"""
from __future__ import annotations

import json

from mirswitch import devicegen
from mirswitch.env import eeprom, hwstate
from mirswitch.env.platforms import PLATFORMS
from mlab import _sh
from mlab.configgen import lanemap_ini, port_config_ini
from mlab.runtime import base
from mlab.runtime.vpp import STAGED_CONFIG, VppRuntime, gated_entrypoint
from mlab.topo import Hardware, Switch, TopologyError

# SAI-VPP patched by patches/sairedis/series (the semantic adaptor); VPP patched by
# patches/vpp/series (eVPP). Built by
# build/sonic/build-mir.sh (the debs, then lab/images/mirswitch/build.sh); see build/sonic/PINNED.
IMAGE = "mlab-mirswitch:m5"
BUILD_SCRIPT = "build/sonic/build-mir.sh"
HW_STATE_PATH = "/etc/mirswitch/hw-state.json"  # the BSP's mirstate reads it
DEVICE_ROOT = "/usr/share/sonic/device"
CONFIG_DB = "/etc/sonic/config_db.json"
MAC_SCRIPT = "/etc/mirswitch/mlab-set-mac.sh"
# EEPROM fields besides the topology's: the values a vendor burns in for every unit.
MAC_COUNT = 64
DEVICE_VERSION = 1
ONIE_VERSION = "2024.08-mirlab"

def mac_script(config_db: str = CONFIG_DB) -> str:
    """sh script run inside the container between the staged config copy and
    `exec supervisord`: sets DEVICE_METADATA.localhost.mac in `config_db` from
    `decode-syseeprom -m`. Exits non-zero (stopping the boot) if that fails or gives no MAC."""
    return f"""#!/bin/sh
# mlab (mir): DEVICE_METADATA.localhost.mac from the system EEPROM's base MAC. Runs after
# the ONIE step (the BSP is active, $PLATFORM exported) and before supervisord starts.
mac=$(decode-syseeprom -m) || {{ echo "mlab-set-mac: decode-syseeprom -m failed" >&2; exit 1; }}
python3 -c '
import json, re, sys
mac = sys.argv[1].strip().lower()
if not re.fullmatch(r"[0-9a-f]{{2}}(:[0-9a-f]{{2}}){{5}}", mac):
    sys.exit("mlab-set-mac: decode-syseeprom -m gave %r, not a MAC" % mac)
with open("{config_db}") as f:
    c = json.load(f)
c.setdefault("DEVICE_METADATA", {{}}).setdefault("localhost", {{}})["mac"] = mac
with open("{config_db}.mlab-tmp", "w") as f:
    json.dump(c, f, indent=2)
' "$mac" && mv "{config_db}.mlab-tmp" "{config_db}"
"""


def eeprom_fields(hw: Hardware) -> dict:
    """The switch's EEPROM TLVs: the topology's hardware block plus the platform's product data."""
    p = PLATFORMS[hw.platform]
    return {
        "product_name": p.product_name,
        "part_number": p.hwsku,
        "serial_number": hw.serial,
        "base_mac": hw.base_mac,
        "device_version": DEVICE_VERSION,
        "platform_name": hw.platform,
        "onie_version": ONIE_VERSION,
        "mac_count": MAC_COUNT,
        "manufacturer": p.manufacturer,
        "vendor": p.manufacturer,
    }


def hwsku_dir(hw: Hardware) -> str:
    return f"{DEVICE_ROOT}/{hw.platform}/{PLATFORMS[hw.platform].hwsku}"


class MirRuntime(VppRuntime):
    platform = "mir"
    image = IMAGE
    hardware_from_eeprom = True  # configgen: platform/hwsku from `hardware`, no mac
    # vpp_based, mem_estimate_mb and default_poll_sleep_usec are VppRuntime's.

    def check_image(self) -> None:
        """The image is built by BUILD_SCRIPT (it needs the pinned sonic-buildimage tree for
        the pmon daemons and the patched SAI-VPP debs), not on deploy; only check that it is
        there. deploy calls this before it tears anything down."""
        try:
            base.docker("image", "inspect", "-f", "{{.Id}}", self.image)
        except _sh.ShellError as e:
            # docker 29: "Error response from daemon: No such image: <ref>". Not just "no
            # such": a missing daemon socket says "... connect: no such file or directory".
            if "no such image" not in str(e).lower():
                raise  # docker itself failed: keep its message
            raise FileNotFoundError(f"image {self.image} not found: build it with "
                                    f"{BUILD_SCRIPT} on the lab VM") from None

    def prepare(self) -> None:
        self.check_image()

    def entrypoint(self) -> list[str]:
        return gated_entrypoint(f"/bin/sh {MAC_SCRIPT}")

    def check_switch(self, sw: Switch) -> None:
        if sw.hardware is None:
            raise TopologyError(f"switch {sw.name}: platform {self.platform} needs a hardware "
                                "block {platform, serial, base_mac}")

    def stage(self, name: str, sw: Switch, ifaces: list[str], config: dict) -> None:
        hw = sw.hardware
        assert hw is not None  # check_switch
        base.copy_bytes(name, eeprom.encode(eeprom_fields(hw)), eeprom.EEPROM_PATH)
        # one hw-state entry per physical port in use (a split port's subports share it)
        used = sorted({int(p["index"]) for p in config["PORT"].values()})
        state = hwstate.defaults(PLATFORMS[hw.platform], used)
        base.copy_text(name, json.dumps(state), HW_STATE_PATH)
        base.copy_text(name, mac_script(), MAC_SCRIPT)
        # The image's hwsku files list the default-mode ports. This switch's own: its
        # breakout modes (hwsku.json), one eth line per (sub)port in veth order (lanemap.ini,
        # which start.sh filters and mirsw-ifmap maps veths through) and its ports.
        modes = {p: m for p, m in sw.breakout}
        base.copy_text(name, json.dumps(devicegen.hwsku_json(PLATFORMS[hw.platform], modes),
                                        indent=4) + "\n", f"{hwsku_dir(hw)}/hwsku.json")
        base.copy_text(name, lanemap_ini(config["PORT"]), f"{hwsku_dir(hw)}/lanemap.ini")
        base.copy_text(name, port_config_ini(config["PORT"]),
                       f"{hwsku_dir(hw)}/port_config.ini.orig")
        base.copy_config(name, config, STAGED_CONFIG)
