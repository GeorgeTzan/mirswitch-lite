"""mlab-mirswitch (mir.IMAGE), the all-BSP image: one image, platform picked by the EEPROM (Fig. 7c).

Run on the lab VM after build/sonic/build-mir.sh:
    .venv/bin/pytest -m integration tests/integration/test_mir_env.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import pytest

from mirswitch import devicegen
from mirswitch.env import eeprom, hwstate
from mirswitch.env.platforms import PLATFORMS
from mlab.runtime import base, mir, vpp

pytestmark = pytest.mark.integration

IMAGE = mir.IMAGE  # the image platform mir deploys (mlab-mirswitch:m5)
ALPHA = "x86_64-mirlab_alpha32-r0"
BETA = "x86_64-mirlab_beta16-r0"
MAC = "52:54:00:12:34:01"
REPO = Path(__file__).resolve().parents[2]
VENV_SITE = Path(sys.prefix) / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "site-packages"
CHASSIS_MODEL = ("from sonic_platform.platform import Platform; "
                 "print(Platform().get_chassis().get_model())")


def fields(name, serial="MLB16-0001"):
    p = PLATFORMS[name]
    return {"product_name": p.product_name, "part_number": p.hwsku, "serial_number": serial,
            "base_mac": MAC, "platform_name": name, "manufacturer": p.manufacturer,
            "vendor": p.manufacturer, "mac_count": 64}


@pytest.fixture(scope="module")
def tmpdir_mod():
    with tempfile.TemporaryDirectory(prefix="mirsw-t4-") as d:
        yield Path(d)


def eeprom_file(d: Path, name: str, blob: bytes | None = None) -> Path:
    f = d / f"{name}.eeprom.bin"
    f.write_bytes(blob if blob is not None else eeprom.encode(fields(name)))
    os.chmod(f, 0o644)
    return f


def run_in_image(eeprom_path: Path, script: str) -> str:
    """bash -c script in a throwaway container with that EEPROM; returns stdout."""
    return base.docker("run", "--rm", "--entrypoint", "/bin/bash",
                       "-v", f"{eeprom_path}:{eeprom.EEPROM_PATH}:ro", IMAGE, "-c", script)


def test_image_exists():
    assert base.docker("image", "inspect", "-f", "{{.Id}}", IMAGE).startswith("sha256:")


def test_bsp_imports_in_image(tmpdir_mod):
    out = run_in_image(eeprom_file(tmpdir_mod, BETA),
                       f'python3 -m mirswitch.env.onie >/dev/null && python3 -c "{CHASSIS_MODEL}"')
    assert out.strip() == "MirLab-Beta16"


def test_same_image_both_platforms(tmpdir_mod):
    """The same image with an Alpha32 EEPROM is an Alpha32: the EEPROM picks the BSP."""
    out = run_in_image(eeprom_file(tmpdir_mod, ALPHA),
                       f'python3 -m mirswitch.env.onie && python3 -c "{CHASSIS_MODEL}" '
                       '&& readlink /usr/share/sonic/platform && cat /host/machine.conf')
    lines = out.split()
    assert lines[:3] == [ALPHA, "MirLab-Alpha32", f"/usr/share/sonic/device/{ALPHA}"]
    assert f"onie_platform={ALPHA}" in lines


def test_bsp_unit_tests_in_image():
    """tests/unit/test_bsp.py (plus onie/devicegen) inside the image, against the
    image's own mirswitch install, so the platform-API tests cannot hide behind
    importorskip. pytest comes from the VM venv (mounted read-only); nothing is installed."""
    import subprocess
    from mlab import _sh
    p = subprocess.run(_sh.priv([
        "docker", "run", "--rm", "--entrypoint", "python3", "-w", "/tmp",
        "-v", f"{REPO}:/repo:ro", "-v", f"{VENV_SITE}:/venv-site:ro",
        "-e", "PYTHONPATH=/venv-site", IMAGE,
        "-c", "import mirswitch, sys, pytest; print('MIRSWITCH', mirswitch.__file__); "
              "sys.exit(pytest.main(['-p', 'no:cacheprovider', '-c', '/repo/pytest.ini', "
              "'--rootdir', '/repo', '-o', 'pythonpath=', '-o', 'addopts=', '-q', '-rs', "
              "'/repo/tests/unit/test_bsp.py', '/repo/tests/unit/test_onie.py', "
              "'/repo/tests/unit/test_devicegen.py']))"]),
        capture_output=True, text=True, timeout=300)
    out = p.stdout + p.stderr
    assert p.returncode == 0, out  # pytest's own verdict: failures, errors, nothing collected
    assert "MIRSWITCH /usr/share/mirswitch/src/mirswitch/__init__.py" in out, out
    summary = out.strip().splitlines()[-1]
    assert " passed" in summary, out
    for bad in ("skipped", "failed", "error", "xfail", "xpass", "deselected"):
        assert bad not in summary, out


def test_onie_failure_stops_boot(tmpdir_mod):
    """A bad-CRC EEPROM: the gated boot stops at the ONIE step with one mirsw-onie line,
    and SONiC (supervisord) never starts on a fallback platform."""
    blob = bytearray(eeprom.encode(fields(BETA)))
    blob[-1] ^= 0xFF
    bad = eeprom_file(tmpdir_mod, "bad", bytes(blob))
    name = f"mirsw-t4-bad-{os.getpid()}"
    try:
        base.docker("run", "-d", "--init", "--privileged", "--name", name, "--network", "none",
                    *[a for k, v in vpp.env(["eth1"]).items() for a in ("-e", f"{k}={v}")],
                    "-v", f"{bad}:{eeprom.EEPROM_PATH}:ro",
                    "--entrypoint", "/bin/sh", IMAGE, *vpp.gated_entrypoint())
        base.docker("exec", name, "touch", vpp.GATE)
        for _ in range(30):
            if base.docker("inspect", "-f", "{{.State.Running}}", name).strip() == "false":
                break
            time.sleep(1)
        assert base.docker("inspect", "-f", "{{.State.Running}}", name).strip() == "false"
        assert base.docker("inspect", "-f", "{{.State.ExitCode}}", name).strip() != "0"
        logs = _sh_logs(name)
        onie = [l for l in logs.splitlines() if "mirsw-onie" in l]
        assert len(onie) == 1 and onie[0].startswith("mirsw-onie: bad EEPROM") and "CRC" in onie[0], logs
        assert "supervisord" not in logs
    finally:
        base.docker("rm", "-f", name, check=False)


def _sh_logs(name: str) -> str:
    from mlab import _sh
    import subprocess
    p = subprocess.run(_sh.priv(["docker", "logs", name]), capture_output=True, text=True)
    return p.stdout + p.stderr


# --- a booted Beta16 switch -------------------------------------------------

PORTS = ("Ethernet0", "Ethernet8")


def staged_config(name: str) -> dict:
    p = PLATFORMS[name]
    rows = [l.split() for l in devicegen.port_config_ini(p).splitlines()[1:]]
    port = {r[0]: {"lanes": r[1], "alias": r[2], "index": r[3], "speed": r[4],
                   "admin_status": "up", "mtu": "9100"} for r in rows if r[0] in PORTS}
    return {
        "DEVICE_METADATA": {"localhost": {
            "hostname": "mirsw-t4", "hwsku": p.hwsku, "platform": name, "mac": MAC,
            "bgp_asn": "65100", "type": "LeafRouter"}},
        "PORT": port,
    }


@pytest.fixture(scope="module")
def booted(tmpdir_mod):
    name = f"mirsw-t4-boot-{os.getpid()}"
    ports = [f"eth{i + 1}" for i in range(len(PORTS))]
    hw = tmpdir_mod / "hw-state.json"
    hwstate.save(str(hw), hwstate.defaults(PLATFORMS[BETA], (0, 1)))
    try:
        base.docker("run", "-d", "--init", "--privileged", "--name", name, "--hostname", "mirsw-t4",
                    "--network", "none",
                    *[a for k, v in vpp.env(ports).items() for a in ("-e", f"{k}={v}")],
                    "--entrypoint", "/bin/sh", IMAGE, *vpp.gated_entrypoint())
        for i, p in enumerate(ports):
            base.docker("exec", name, "sh", "-c",
                        f"ip link add {p} type veth peer name peer{i + 1} && "
                        f"ip link set {p} up && ip link set peer{i + 1} up")
        base.docker("cp", str(eeprom_file(tmpdir_mod, BETA)), f"{name}:{eeprom.EEPROM_PATH}")
        base.docker("cp", str(hw), f"{name}:/etc/mirswitch/hw-state.json")
        base.copy_config(name, staged_config(BETA), vpp.STAGED_CONFIG)
        base.docker("exec", name, "touch", vpp.GATE)
        base.wait_config_db(name)
        yield name
    finally:
        base.docker("rm", "-f", name, check=False)


def sh(name: str, cmd: str, check: bool = True) -> str:
    return base.docker("exec", name, "sh", "-c", cmd, check=check)


def wait_for(pred, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = pred()
        except Exception as e:  # noqa: BLE001
            last = e
        if last and not isinstance(last, Exception):
            return last
        time.sleep(2)
    pytest.fail(f"timed out waiting for {what}; last: {last!r}")


def test_boot_ran_onie_step(booted):
    assert sh(booted, "cat /etc/mirswitch/platform").strip() == BETA
    assert f"onie_platform={BETA}" in sh(booted, "cat /host/machine.conf")
    assert sh(booted, "readlink /usr/share/sonic/platform").strip() == f"/usr/share/sonic/device/{BETA}"
    # No stray link inside the device dir, and the platform's own port list is untouched.
    assert sh(booted, f"test -e /usr/share/sonic/device/{BETA}/{BETA} && echo bad || echo ok").strip() == "ok"
    pj = json.loads(sh(booted, "cat /usr/share/sonic/platform/platform.json"))
    assert len(pj["interfaces"]) == 16


def test_device_info_reports_our_platform(booted):
    out = sh(booted, "python3 -c 'from sonic_py_common import device_info as d; "
                     "print(d.get_platform(), d.get_hwsku())'")
    assert out.split() == [BETA, "MirLab-Beta16"]
    # and in supervisord's children, which inherit the exported PLATFORM/HWSKU (orchagent:
    # redis-server rewrites its environ block with its process title)
    env = wait_for(lambda: sh(booted, "xargs -0 -n1 echo < /proc/$(pgrep -o -x orchagent)/environ"),
                   120, "orchagent running")
    assert f"PLATFORM={BETA}" in env.split() and "HWSKU=MirLab-Beta16" in env.split()


def test_decode_syseeprom_reads_our_eeprom(booted):
    out = sh(booted, "decode-syseeprom")
    assert "MirLab-Beta16" in out and BETA in out and "MLB16-0001" in out
    assert sh(booted, "decode-syseeprom -m").strip().lower() == MAC


def test_pmon_daemons_running(booted):
    def running():
        out = sh(booted, "supervisorctl status psud thermalctld syseepromd", check=False)
        return out if out.count("RUNNING") == 3 else None
    wait_for(running, 120, "psud/thermalctld/syseepromd RUNNING")
    wait_for(lambda: sh(booted, "sonic-db-cli STATE_DB HGET 'PSU_INFO|PSU 1' presence").strip() == "true",
             90, "psud PSU_INFO")
    wait_for(lambda: sh(booted, "sonic-db-cli STATE_DB KEYS 'TEMPERATURE_INFO|*'").strip(),
             120, "thermalctld TEMPERATURE_INFO")
    wait_for(lambda: sh(booted, "sonic-db-cli STATE_DB KEYS 'FAN_INFO|*'").strip(),
             120, "thermalctld FAN_INFO")
    wait_for(lambda: "MLB16-0001" in sh(booted, "sonic-db-cli STATE_DB HGETALL 'EEPROM_INFO|0x23'"),
             90, "syseepromd EEPROM_INFO")


def test_transceiver_dom_in_state_db(booted):
    """xcvrd against the BSP's Sfp API publishes TRANSCEIVER_INFO / _DOM_SENSOR (dBm)."""
    wait_for(lambda: "RUNNING" in sh(booted, "supervisorctl status xcvrd", check=False),
             120, "xcvrd RUNNING")
    wait_for(lambda: "MirLab-QSFP" in sh(booted, "sonic-db-cli STATE_DB HGETALL 'TRANSCEIVER_INFO|Ethernet0'"),
             180, "TRANSCEIVER_INFO|Ethernet0")
    wait_for(lambda: sh(booted, "sonic-db-cli STATE_DB HGET 'TRANSCEIVER_DOM_SENSOR|Ethernet8' rx1power").strip() == "-2.1",
             180, "TRANSCEIVER_DOM_SENSOR|Ethernet8 rx1power")
    time.sleep(15)  # past supervisord's startsecs and a few DOM update cycles
    assert "RUNNING" in sh(booted, "supervisorctl status xcvrd", check=False)  # still up


def test_vpp_dataplane_ports(booted):
    """saivpp on our hwsku: the ifmap follows lanes, and orchagent creates both ports."""
    ifmap = sh(booted, "cat /usr/share/sonic/hwsku/sonic_vpp_ifmap.ini").split("\n")
    assert [l for l in ifmap if l] == ["Ethernet0 host-eth1", "Ethernet8 host-eth2"]
    for p in PORTS:
        wait_for(lambda p=p: sh(booted, f"sonic-db-cli STATE_DB HGET 'PORT_TABLE|{p}' state").strip() == "ok",
                 240, f"PORT_TABLE|{p} state ok")
    wait_for(lambda: "host-eth2" in sh(booted, "vppctl show interface", check=False), 60, "vpp host-eth2")


# --- mlab's mir platform: fabric-mir.yml deployed by `mlab deploy --platform mir` ---

FABRIC_MIR = REPO / "lab" / "topo" / "fabric-mir.yml"


def _mlab(*args: str):
    import subprocess
    return subprocess.run([sys.executable, "-m", "mlab", *args, "--topo", str(FABRIC_MIR)],
                          capture_output=True, text=True, check=False, cwd=REPO)


@pytest.fixture(scope="module")
def mir_fabric():
    from mlab.topo import load_topology
    topo = load_topology(str(FABRIC_MIR))
    try:
        p = _mlab("deploy", "--platform", "mir")
        assert p.returncode == 0, f"deploy failed:\n{p.stdout}\n{p.stderr}"
        yield topo
    finally:
        _mlab("destroy", "--platform", "mir")


def test_system_mac_from_eeprom(mir_fabric):
    """Each switch's system MAC is its EEPROM's base MAC (the topology's hardware.base_mac):
    in CONFIG_DB, in `show platform syseeprom`, and on Ethernet0."""
    for s in mir_fabric.switches:
        name = f"{mir_fabric.name}-mir-{s.name}"
        mac = s.hardware.base_mac
        assert sh(name, "sonic-cfggen -d -v DEVICE_METADATA.localhost.mac").strip().lower() == mac
        eeprom_out = wait_for(
            lambda: (lambda o: o if "Base MAC Address" in o else None)(
                sh(name, "show platform syseeprom", check=False)),
            120, f"{s.name}: show platform syseeprom")
        line = next(l for l in eeprom_out.splitlines() if "Base MAC Address" in l)
        assert mac in line.lower(), eeprom_out
        link = wait_for(lambda: (lambda o: o if "link/ether" in o else None)(
            sh(name, "ip link show Ethernet0", check=False)), 180, f"{s.name}: Ethernet0")
        assert f"link/ether {mac} " in link, link


# --- peripheral event injection: `mlab hw set` seen by SONiC's pmon daemons ---

HW_LIMIT_S = 60  # an injected event must be visible within this


def _hw_set(switch: str, path: str, value: str):
    p = _mlab("hw", "set", switch, path, value, "--platform", "mir")
    assert p.returncode == 0, f"hw set {path} {value} failed:\n{p.stdout}\n{p.stderr}"


def _row(name: str, cmd: str, label: str) -> str:
    """The line of a `show` table that has `label` as a column ('' if none)."""
    out = sh(name, cmd, check=False)
    return next((l for l in out.splitlines() if re.search(rf"(^|\s){label}\s\s", l)), "")


def _syslog(name: str, daemon: str, text: str) -> str:
    return sh(name, f"grep -a '{daemon}' /var/log/syslog | grep -a -F '{text}' || true").strip()


def _event_seen(name, switch, path, show, label, daemon, message):
    """Healthy row first, inject `path` fail, then the row says Not OK and the daemon logs
    it, both within HW_LIMIT_S of the injection. Restores ok."""
    ok = lambda: (lambda r: r if re.search(r"\sOK(\s|$)", r) and "NOT OK" not in r.upper() else None)(
        _row(name, show, label))
    wait_for(ok, 240, f"{label} OK before the injection")
    try:
        t0 = time.monotonic()
        _hw_set(switch, path, "fail")
        row = wait_for(lambda: (lambda r: r if "NOT OK" in r.upper() else None)(_row(name, show, label)),
                       HW_LIMIT_S, f"{label} Not OK in `{show}`")
        t_show = time.monotonic() - t0
        line = wait_for(lambda: _syslog(name, daemon, message),
                        HW_LIMIT_S - t_show, f"{daemon} syslog line {message!r}")
        print(f"\n{path} fail: `{show}` after {t_show:.1f}s, syslog after "
              f"{time.monotonic() - t0:.1f}s\n{row}\n{line}")
    finally:
        _hw_set(switch, path, "ok")
    wait_for(ok, HW_LIMIT_S, f"{label} OK again")


def test_fan_failure_seen_by_sonic(mir_fabric):
    _event_seen(f"{mir_fabric.name}-mir-leaf1", "leaf1", "fans.1.status", "show platform fan",
                "Fan2", "thermalctld", "Fan fault warning: Fan2 is broken")


def test_psu_failure_seen_by_sonic(mir_fabric):
    _event_seen(f"{mir_fabric.name}-mir-leaf1", "leaf1", "psus.0.status", "show platform psustatus",
                "PSU 1", "psud", "Power absence warning: PSU 1 is out of power")


def test_optic_flicker_logged(mir_fabric):
    """A flickering optic: both power levels are in the DOM table within 6 s, and
    `show interfaces transceiver eeprom --dom` shows them too."""
    name = f"{mir_fabric.name}-mir-leaf1"
    db = "sonic-db-cli STATE_DB HGET 'TRANSCEIVER_DOM_SENSOR|Ethernet0' rx1power"
    show = "show interfaces transceiver eeprom --dom Ethernet0"

    def shown():
        m = re.search(r"RX1Power\s*:\s*(-?[\d.]+)", sh(name, show, check=False))
        return float(m.group(1)) if m else None

    wait_for(lambda: sh(name, db).strip() == "-2.1", 240, "DOM rx1power before the injection")
    try:
        _hw_set("leaf1", "sfps.0.rx_power_dbm", "flicker:-20:-3:2")
        t0 = time.monotonic()
        seen = {}  # value -> seconds after the injection it was first read
        while time.monotonic() - t0 < 6 and not {-20.0, -3.0} <= set(seen):
            v = sh(name, db, check=False).strip()
            if v:
                seen.setdefault(float(v), round(time.monotonic() - t0, 1))
            time.sleep(0.3)
        assert {-20.0, -3.0} <= set(seen), f"DOM table values within 6s: {seen}"
        # the CLI shows both too: reads 1 s apart (half the period, so they alternate)
        cli_seen = {}
        t1 = next_read = time.monotonic()
        while time.monotonic() - t1 < 6 and not {-20.0, -3.0} <= set(cli_seen):
            time.sleep(max(0.0, next_read - time.monotonic()))
            next_read = time.monotonic() + 1.0
            v = shown()
            if v is not None:
                cli_seen.setdefault(v, round(time.monotonic() - t1, 1))
        assert {-20.0, -3.0} <= set(cli_seen), f"`{show}` within 6s: {cli_seen}"
        print(f"\nflicker: STATE_DB {seen}; show {cli_seen}\n{sh(name, show)}")
    finally:
        _hw_set("leaf1", "sfps.0.rx_power_dbm", "steady")
    wait_for(lambda: sh(name, db).strip() == "-2.1", HW_LIMIT_S, "DOM rx1power steady again")


# --- port breakout: production-ref.yml, spines split 2x100G (Fig. 11) ---

PROD = REPO / "lab" / "topo" / "production-ref.yml"


def _mlab_topo(topo: Path, *args: str):
    import subprocess
    return subprocess.run([sys.executable, "-m", "mlab", *args, "--topo", str(topo)],
                          capture_output=True, text=True, check=False, cwd=REPO)


@pytest.fixture(scope="module")
def prod_fabric():
    """production-ref on mir. One topology at a time: the module's earlier fixtures (fab,
    the booted test switch) are module-scoped and still up, so they are removed first."""
    from mlab.topo import load_topology
    _mlab_topo(FABRIC_MIR, "destroy", "--platform", "mir")
    base.docker("rm", "-f", f"mirsw-t4-boot-{os.getpid()}", check=False)
    topo = load_topology(str(PROD))
    try:
        p = _mlab_topo(PROD, "deploy", "--platform", "mir")
        assert p.returncode == 0, f"deploy failed:\n{p.stdout}\n{p.stderr}"
        yield topo
    finally:
        _mlab_topo(PROD, "destroy", "--platform", "mir")


def _bgp_established(name: str) -> set[str]:
    s = json.loads(sh(name, 'vtysh -c "show bgp summary json"'))
    peers = s.get("ipv4Unicast", {}).get("peers", {})
    return {ip for ip, p in peers.items() if p.get("state") == "Established"}


def test_split_ports_forward(prod_fabric):
    """Every spine subport is its own VPP af_packet port with its own BGP session, and every
    host reaches every other host across the split ports."""
    from mlab.configgen import config_db
    topo = prod_fabric
    c = {s.name: f"{topo.name}-mir-{s.name}" for s in (*topo.switches, *topo.hosts)}
    for spine in ("spine1", "spine2"):
        ifmap = [l for l in sh(c[spine], "cat /usr/share/sonic/hwsku/sonic_vpp_ifmap.ini").split("\n") if l]
        assert ifmap == ["Ethernet0 host-eth1", "Ethernet4 host-eth2",
                         "Ethernet8 host-eth3", "Ethernet12 host-eth4"], ifmap
        for p in ("Ethernet0", "Ethernet4", "Ethernet8", "Ethernet12"):
            wait_for(lambda p=p: sh(c[spine], f"sonic-db-cli STATE_DB HGET 'PORT_TABLE|{p}' state").strip() == "ok",
                     240, f"{spine} PORT_TABLE|{p} state ok")
            assert sh(c[spine], f"sonic-db-cli APPL_DB HGET 'PORT_TABLE:{p}' speed").strip() == "100000"
        vpp_if = sh(c[spine], "vppctl show interface", check=False)
        assert all(f"host-eth{i}" in vpp_if for i in range(1, 5)), vpp_if
    # BGP on every link, subport links included: 4 sessions per spine, 2 per leaf
    for s in topo.switches:
        want = set(config_db(topo, s.name, "mir")["BGP_NEIGHBOR"])
        assert len(want) == (4 if s.role == "spine" else 2)
        wait_for(lambda s=s, want=want: _bgp_established(c[s.name]) == want, 240,
                 f"{s.name}: BGP Established with {sorted(want)}")
    # all-pairs reachability
    for a in topo.hosts:
        for b in topo.hosts:
            if a is b:
                continue
            dst = b.ip.split("/")[0]
            wait_for(lambda a=a, dst=dst: " 0% packet loss" in base.docker(
                "exec", c[a.name], "ping", "-c", "3", "-W", "2", dst, check=False),
                90, f"{a.name} -> {b.name} ({dst}) ping 0% loss")


def test_runtime_breakout_rejected(prod_fabric):
    """§4.2.2: a breakout mode the platform does not have is refused at runtime, from the
    platform's own platform.json, and the switch's ports are left as they were."""
    import subprocess
    from mlab import _sh
    name = f"{prod_fabric.name}-mir-spine1"
    before = sh(name, "sonic-db-cli CONFIG_DB KEYS 'PORT|*' | sort")
    p = subprocess.run(_sh.priv(["docker", "exec", name, "config", "interface", "breakout",
                                 "Ethernet0", "4x50G", "-y", "-f"]),
                       capture_output=True, text=True, timeout=300)
    out = p.stdout + p.stderr
    print(f"\n--- config interface breakout Ethernet0 4x50G -y -f: rc={p.returncode}\n{out}---")
    assert p.returncode != 0, out
    assert "4x50G" in out and "not available" in out, out
    assert sh(name, "sonic-db-cli CONFIG_DB HGET 'BREAKOUT_CFG|Ethernet0' brkout_mode").strip() == "2x100G"
    assert sh(name, "sonic-db-cli CONFIG_DB KEYS 'PORT|*' | sort") == before
