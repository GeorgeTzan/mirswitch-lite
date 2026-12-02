"""The fake ONIE step: eeprom.bin -> machine.conf, platform link, BSP .pth (tmp dir tree)."""
import subprocess
import sys

import pytest

from mirswitch import bsp, devicegen
from mirswitch.env import eeprom, onie
from mirswitch.env.platforms import PLATFORMS

ALPHA = "x86_64-mirlab_alpha32-r0"
BETA = "x86_64-mirlab_beta16-r0"


def _fields(name):
    p = PLATFORMS.get(name)
    return {
        "product_name": p.product_name if p else "Some Switch",
        "part_number": p.hwsku if p else "Some-SKU",
        "serial_number": "MLB16-0001",
        "base_mac": "52:54:00:12:34:01",
        "platform_name": name,
        "manufacturer": "MirLab",
        "mac_count": 64,
    }


@pytest.fixture
def tree(tmp_path):
    """A tmp root shaped like the image: device dirs, assembled BSPs, an EEPROM."""
    class Tree:
        root = tmp_path
        devices = tmp_path / "usr/share/sonic/device"
        link = tmp_path / "usr/share/sonic/platform"
        bsps = tmp_path / "usr/share/mirswitch/bsp"
        site = tmp_path / "dist-packages"
        host = tmp_path / "host"
        etc = tmp_path / "etc/mirswitch"
        eeprom = tmp_path / "etc/mirswitch/eeprom.bin"

        def write(self, blob):
            self.eeprom.write_bytes(blob)

        def run(self, _run=onie.run):
            return _run(eeprom_path=str(self.eeprom), host_dir=str(self.host),
                            device_root=str(self.devices), platform_link=str(self.link),
                            bsp_root=str(self.bsps), site_dir=str(self.site),
                            platform_file=str(self.etc / "platform"))

        def nothing_written(self):
            return (not self.host.exists() and not self.link.is_symlink()
                    and not self.site.exists() and not (self.etc / "platform").exists())

    t = Tree()
    for p in PLATFORMS.values():
        devicegen.write_device_dir(p, t.devices)
        bsp.assemble(p.name, t.bsps / p.name)
    t.etc.mkdir(parents=True)
    return t


def test_onie_writes_machine_conf(tree):
    tree.write(eeprom.encode(_fields(BETA)))
    assert tree.run() == BETA
    assert (tree.host / "machine.conf").read_text() == (
        f"onie_platform={BETA}\n"
        "onie_machine=mirlab\n"
        "onie_arch=x86_64\n"
        "onie_switch_asic=vpp\n")
    assert (tree.etc / "platform").read_text() == BETA + "\n"


def test_onie_links_platform(tree):
    tree.write(eeprom.encode(_fields(ALPHA)))
    tree.run()
    assert tree.link.is_symlink()
    assert tree.link.resolve() == (tree.devices / ALPHA).resolve()
    assert (tree.link / "platform.json").is_file()
    # BSP goes first on sys.path through a .pth in dist-packages
    pth = list(tree.site.glob("*.pth"))
    assert len(pth) == 1
    assert str(tree.bsps / ALPHA) in pth[0].read_text()
    # The same container re-booting with another EEPROM relinks cleanly (one image, Fig. 7c)
    tree.write(eeprom.encode(_fields(BETA)))
    assert tree.run() == BETA
    assert tree.link.resolve() == (tree.devices / BETA).resolve()
    assert list(tree.site.glob("*.pth")) == pth
    assert str(tree.bsps / BETA) in pth[0].read_text()
    assert str(tree.bsps / ALPHA) not in pth[0].read_text()


def test_onie_pth_puts_bsp_first(tree):
    tree.write(eeprom.encode(_fields(BETA)))
    tree.run()
    code = ("import site, sys; site.addsitedir(sys.argv[1]); "
            "import importlib.util as u; print(sys.path[0]); "
            "print(u.find_spec('sonic_platform').submodule_search_locations[0])")
    out = subprocess.run([sys.executable, "-c", code, str(tree.site)],
                         capture_output=True, text=True, check=True).stdout.split()
    assert out == [str(tree.bsps / BETA), str(tree.bsps / BETA / "sonic_platform")]


def test_onie_rejects_bad_crc(tree):
    blob = bytearray(eeprom.encode(_fields(BETA)))
    blob[-1] ^= 0xFF
    tree.write(bytes(blob))
    with pytest.raises(SystemExit) as e:
        tree.run()
    msg = str(e.value.code)
    assert msg.startswith("mirsw-onie: ") and "CRC" in msg
    assert "\n" not in msg
    assert tree.nothing_written()


def test_onie_rejects_unknown_platform(tree):
    tree.write(eeprom.encode(_fields("x86_64-kvm_x86_64-r0")))
    with pytest.raises(SystemExit) as e:
        tree.run()
    msg = str(e.value.code)
    assert msg.startswith("mirsw-onie: ") and "x86_64-kvm_x86_64-r0" in msg
    assert tree.nothing_written()


def test_onie_rejects_missing_eeprom(tree):
    with pytest.raises(SystemExit) as e:
        tree.run()
    assert str(e.value.code).startswith("mirsw-onie: ") and "eeprom.bin" in str(e.value.code)
    assert tree.nothing_written()


def test_onie_rejects_eeprom_without_platform_name(tree):
    f = _fields(BETA)
    del f["platform_name"]
    tree.write(eeprom.encode(f))
    with pytest.raises(SystemExit) as e:
        tree.run()
    assert str(e.value.code).startswith("mirsw-onie: ") and "platform_name" in str(e.value.code)


def test_onie_rejects_platform_without_device_dir(tree):
    import shutil
    shutil.rmtree(tree.devices / BETA)
    tree.write(eeprom.encode(_fields(BETA)))
    with pytest.raises(SystemExit) as e:
        tree.run()
    assert str(e.value.code).startswith("mirsw-onie: ") and BETA in str(e.value.code)
    assert tree.nothing_written()


def test_onie_cli_prints_platform(tree, capsys, monkeypatch):
    tree.write(eeprom.encode(_fields(BETA)))
    monkeypatch.setattr(onie, "run", lambda: tree.run())
    assert onie.main([]) == 0
    assert capsys.readouterr().out == BETA + "\n"


def test_onie_cli_failure_is_one_line(tree):
    tree.write(b"garbage")
    code = ("import sys; from mirswitch.env import onie; "
            "onie.run = lambda f=onie.run: f(eeprom_path=sys.argv[1], host_dir=sys.argv[2]); "
            "sys.exit(onie.main([]))")
    p = subprocess.run([sys.executable, "-c", code, str(tree.eeprom), str(tree.host)],
                       capture_output=True, text=True)
    assert p.returncode == 1 and p.stdout == ""
    assert p.stderr.startswith("mirsw-onie: ") and p.stderr.count("\n") == 1


def test_eeprom_path_is_shared():
    """One EEPROM path for the ONIE step, the devicegen plugin and the BSP."""
    assert onie.EEPROM_PATH == devicegen.EEPROM_PATH == eeprom.EEPROM_PATH == "/etc/mirswitch/eeprom.bin"
    src = (bsp.COMMON / "mirstate.py").read_text()
    assert "EEPROM_PATH = _eeprom.EEPROM_PATH" in src and "eeprom.bin" not in src


def test_onie_checks_platform_link_before_writing(tree):
    tree.link.mkdir(parents=True)  # a real directory where the symlink should go
    tree.write(eeprom.encode(_fields(BETA)))
    with pytest.raises(SystemExit) as e:
        tree.run()
    assert "not a symlink" in str(e.value.code)
    assert tree.nothing_written()
