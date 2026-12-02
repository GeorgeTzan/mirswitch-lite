"""The fake ONIE step (paper §3.4, Fig. 7c): pick the platform from the switch's EEPROM.

Runs inside an mlab-mirswitch container before SONiC starts. One image carries every
platform's device dir and BSP; this step reads the system EEPROM and wires up the
one it names:

  1. decode the ONIE TlvInfo EEPROM (eeprom_path)
  2. write <host_dir>/machine.conf (onie_platform=<name>, ..., onie_switch_asic=vpp),
     which sonic_py_common.device_info reads for the platform
  3. symlink /usr/share/sonic/platform -> <device_root>/<name>
  4. write a .pth in dist-packages that puts <bsp_root>/<name> first on sys.path,
     so `import sonic_platform` loads that platform's BSP
  5. write /etc/mirswitch/platform (the name)

A missing or corrupt EEPROM, a missing platform name, or a platform the image has no
device dir / BSP for raises SystemExit("mirsw-onie: <reason>") before anything is
written: the boot stops with that one line and never falls back to the kvm platform.

CLI: python3 -m mirswitch.env.onie   (prints the platform name)
"""
import os
import site
import sys

from mirswitch.env import eeprom
from mirswitch.env.eeprom import EEPROM_PATH
from mirswitch.env.platforms import PLATFORMS

HOST_DIR = "/host"
DEVICE_ROOT = "/usr/share/sonic/device"
PLATFORM_LINK = "/usr/share/sonic/platform"
BSP_ROOT = "/usr/share/mirswitch/bsp"
PLATFORM_FILE = "/etc/mirswitch/platform"
PTH_NAME = "mirswitch-bsp.pth"
MACHINE = "mirlab"
ARCH = "x86_64"
SWITCH_ASIC = "vpp"


def _fail(reason):
    return SystemExit(f"mirsw-onie: {reason}")


def _write(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _link(target, link):
    os.makedirs(os.path.dirname(link), exist_ok=True)
    tmp = f"{link}.tmp"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(target, tmp)
    os.replace(tmp, link)


def _site_dir():
    return site.getsitepackages()[0]


def read_platform(eeprom_path=EEPROM_PATH):
    """The platform name the EEPROM carries. SystemExit("mirsw-onie: ...") if unusable."""
    try:
        with open(eeprom_path, "rb") as f:
            blob = f.read()
    except OSError as e:
        raise _fail(f"cannot read EEPROM {eeprom_path}: {e.strerror or e}") from None
    try:
        fields = eeprom.decode(blob)
    except eeprom.EepromError as e:
        raise _fail(f"bad EEPROM {eeprom_path}: {e}") from None
    name = fields.get("platform_name")
    if not name:
        raise _fail(f"EEPROM {eeprom_path} has no platform_name TLV")
    if name not in PLATFORMS:
        raise _fail(f"unknown platform {name!r} in EEPROM {eeprom_path}")
    return name


def run(eeprom_path=EEPROM_PATH, host_dir=HOST_DIR, device_root=DEVICE_ROOT, *,
        platform_link=PLATFORM_LINK, bsp_root=BSP_ROOT, site_dir=None,
        platform_file=PLATFORM_FILE):
    """Run the ONIE step; return the platform name."""
    name = read_platform(eeprom_path)
    device_dir = os.path.join(device_root, name)
    bsp_dir = os.path.join(bsp_root, name)
    if not os.path.isfile(os.path.join(device_dir, "platform.json")):
        raise _fail(f"platform {name!r} has no device dir {device_dir}")
    if not os.path.isfile(os.path.join(bsp_dir, "sonic_platform", "__init__.py")):
        raise _fail(f"platform {name!r} has no BSP {bsp_dir}")
    if os.path.lexists(platform_link) and not os.path.islink(platform_link):
        raise _fail(f"{platform_link} exists and is not a symlink")

    _write(os.path.join(host_dir, "machine.conf"),
           f"onie_platform={name}\n"
           f"onie_machine={MACHINE}\n"
           f"onie_arch={ARCH}\n"
           f"onie_switch_asic={SWITCH_ASIC}\n")
    _link(device_dir, platform_link)
    # A plain .pth path line is appended to sys.path; an import line runs, so the BSP
    # goes first and shadows any other sonic_platform.
    _write(os.path.join(site_dir or _site_dir(), PTH_NAME),
           f"import sys; sys.path.insert(0, {bsp_dir!r})\n")
    _write(platform_file, name + "\n")
    return name


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv:
        print("usage: python3 -m mirswitch.env.onie", file=sys.stderr)
        return 2
    try:
        name = run()
    except OSError as e:
        raise _fail(str(e)) from None
    print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
