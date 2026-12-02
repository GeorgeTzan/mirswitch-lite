"""mlab hw get|set: peripheral event injection into a mir switch's hw-state.json."""
import copy
import json
import os
import threading
import time
from unittest import mock

import pytest

from mirswitch.env import hwstate
from mirswitch.env.platforms import PLATFORMS
from mlab import _sh, cli, hw
from mlab.topo import load_topology

TOPO = "lab/topo/fabric-mir.yml"
ALPHA = "x86_64-mirlab_alpha32-r0"
STATE = "/etc/mirswitch/hw-state.json"


def state():
    return hwstate.defaults(PLATFORMS[ALPHA], (0, 1))


@pytest.mark.parametrize("path,value,expected", [
    ("fans.1.rpm", "-1", "0..12000"),
    ("fans.1.rpm", "12001", "0..12000"),
    ("fans.1.rpm", "abc", "0..12000"),
    ("fans.1.rpm", "10.5", "0..12000"),
    ("fans.1.status", "broken", "ok|fail"),
    ("psus.0.status", "broken", "ok|fail"),
    ("sfps.0.rx_power_dbm", "9", "-40..5"),
    ("sfps.0.rx_power_dbm", "nan", "-40..5"),
    ("sfps.0.tx_power_dbm", "-41", "-40..5"),
    ("thermals.0.temp_c", "121", "-10..120"),
    ("thermals.0.temp_c", "-11", "-10..120"),
    ("sfps.0.present", "yes", "true|false"),
    ("sfps.0.rx_power_dbm", "flicker:-50:-3:2", "-40..5"),
    ("sfps.0.rx_power_dbm", "flicker:-20:9:2", "-40..5"),
    ("sfps.0.rx_power_dbm", "flicker:-20:-3:0", "period_s"),
    ("sfps.0.rx_power_dbm", "flicker:-20:-3:inf", "period_s"),
    ("sfps.0.rx_power_dbm", "flicker:-20:-3", "flicker:<low>:<high>:<period_s>"),
    ("fans.1.status", "flicker:0:1:2", "ok|fail"),
])
def test_hw_set_validates(path, value, expected):
    s = state()
    before = copy.deepcopy(s)
    with pytest.raises(ValueError) as e:
        hw.set_path(s, path, value)
    assert expected in str(e.value)
    assert s == before


@pytest.mark.parametrize("path", [
    "fans.9.status", "psus.2.status", "sfps.7.present", "sfps.0.vendor", "flicker",
    "fans.-1.status", "fans.1", "fans.1.status.x", "__class__", "psus.0.voltage",
    "sfps.0.rx_power_dbm;reboot", "fans.1.status\n",
])
def test_hw_set_rejects_paths_outside_the_whitelist(path):
    with pytest.raises(ValueError):
        hw.set_path(state(), path, "ok")


# --- hostile input before the web app sends any ---

@pytest.mark.parametrize("path", [
    "fans.01.rpm", "fans.00.status", "sfps.00.present", "thermals.007.temp_c",
    "fans.١.rpm", "fans.１.rpm", "sfps.٠.present",  # non-ASCII digits
    "fans.1.rpm\x00", "fans..rpm", "FANS.1.rpm", "fans.1.rpm ", " fans.1.rpm",
    "fans.+1.rpm", "fans.1_0.rpm", "sfps.0.rx_power_dbm.0", "fans." + "9" * 500 + ".rpm",
])
def test_hw_rejects_non_canonical_paths(path):
    with pytest.raises(hw.HwError):
        hw.set_path(state(), path, "100")


@pytest.mark.parametrize("path", ["fans.1.status", "psus.0.status", "sfps.0.present"])
def test_hw_steady_refused_on_status_and_bool_paths(path):
    with pytest.raises(hw.HwError) as e:
        hw.set_path(state(), path, "steady")
    assert "steady" in str(e.value)


@pytest.mark.parametrize("path,value", [
    ("fans.1.rpm", "１２"),  # fullwidth digits: int() would take them
    ("fans.1.rpm", "١٠"),  # Arabic-Indic digits
    ("fans.1.rpm", "1_000"),  # int() takes underscores
    ("fans.1.rpm", " 500"), ("fans.1.rpm", "500 "), ("fans.1.rpm", "500\n"),
    ("fans.1.rpm", "+500"), ("fans.1.rpm", "0x10"), ("fans.1.rpm", "1e3"),
    ("thermals.0.temp_c", "1e1"), ("thermals.0.temp_c", "inf"), ("thermals.0.temp_c", "-nan"),
    ("thermals.0.temp_c", "4_0"), ("thermals.0.temp_c", ".5"), ("thermals.0.temp_c", "40."),
    ("sfps.0.rx_power_dbm", "-3;reboot"), ("sfps.0.rx_power_dbm", "$(id)"),
    ("fans.1.status", "ok\n"), ("fans.1.status", "OK"), ("fans.1.status", "ok;reboot"),
    ("sfps.0.present", "True"), ("sfps.0.present", "1"),
    ("sfps.0.rx_power_dbm", "flicker:-2_0:-3:2"), ("sfps.0.rx_power_dbm", "flicker:-20:-3:1e9"),
    ("sfps.0.rx_power_dbm", "flicker:-20:-3:2;x"), ("sfps.0.rx_power_dbm", "flicker:-20:-3:2:9"),
    ("sfps.0.rx_power_dbm", "flicker:-20:-3:２"),
    ("fans.1.rpm", "x" * 10000),
])
def test_hw_rejects_hostile_values(path, value):
    s = state()
    before = copy.deepcopy(s)
    with pytest.raises(hw.HwError):
        hw.set_path(s, path, value)
    assert s == before


def test_hw_canonical_values_still_accepted():
    s = state()
    assert hw.set_path(s, "fans.0.rpm", "0")["fans"][0]["rpm"] == 0
    assert hw.set_path(s, "thermals.0.temp_c", "-2.5")["thermals"][0]["temp_c"] == -2.5
    assert hw.set_path(s, "thermals.0.temp_c", "40")["thermals"][0]["temp_c"] == 40.0
    assert hw.set_path(s, "sfps.0.rx_power_dbm", "flicker:-20:-3:0.5")["flicker"][
        "sfps.0.rx_power_dbm"] == {"low": -20.0, "high": -3.0, "period_s": 0.5}


def test_hw_get_rejects_non_canonical_index():
    fake = Fake()
    with mock.patch("mlab._sh.run", side_effect=fake):
        topo = load_topology(TOPO)
        assert hw.get(topo, "mir", "leaf1", "fans.1.status") == "ok"
        for path in ("fans.01.status", "fans.١.status", "fans.1.status\n"):
            with pytest.raises(hw.HwError):
                hw.get(topo, "mir", "leaf1", path)


class SlowSwitch:
    """A switch whose hw-state.json read takes a while: two unlocked applies would both
    read the old state and the second rename would drop the first change."""

    def __init__(self):
        self.state, self.pending = state(), {}
        self.mu = threading.Lock()

    def __call__(self, argv, check=True):
        argv = list(argv[1:] if argv[0] == "sudo" else argv)
        if argv[:2] == ["docker", "exec"] and argv[3] == "cat":
            with self.mu:
                text = json.dumps(self.state)
            time.sleep(0.2)
            return text
        if argv[:2] == ["docker", "cp"]:
            with open(argv[2], encoding="utf-8") as f:
                self.pending[argv[3].split(":", 1)[1]] = json.load(f)
        if argv[:2] == ["docker", "exec"] and argv[3] == "mv":
            with self.mu:
                self.state = self.pending.pop(argv[5])
        return ""


def test_concurrent_applies_on_one_switch_both_survive(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "LOCK_DIR", str(tmp_path / "locks"))
    sw = SlowSwitch()
    topo = load_topology(TOPO)
    errors = []

    def apply(path, value):
        try:
            hw.apply(topo, "mir", "leaf1", path, value)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)
    with mock.patch("mlab._sh.run", side_effect=sw):
        threads = [threading.Thread(target=apply, args=a)
                   for a in (("fans.1.status", "fail"), ("psus.0.status", "fail"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []
    assert sw.state["fans"][1]["status"] == "fail" and sw.state["psus"][0]["status"] == "fail"
    assert os.listdir(tmp_path / "locks") == ["hw-fab-mir-leaf1.lock"]


def test_hw_set_values():
    s = state()
    out = hw.set_path(s, "fans.1.status", "fail")
    assert out["fans"][1]["status"] == "fail" and s["fans"][1]["status"] == "ok"  # a copy
    assert hw.set_path(s, "fans.0.rpm", "12000")["fans"][0]["rpm"] == 12000
    assert hw.set_path(s, "psus.0.status", "fail")["psus"][0]["status"] == "fail"
    assert hw.set_path(s, "thermals.2.temp_c", "-10")["thermals"][2]["temp_c"] == -10.0
    assert hw.set_path(s, "sfps.0.present", "false")["sfps"]["0"]["present"] is False
    # one power value applies to every lane
    assert hw.set_path(s, "sfps.0.rx_power_dbm", "-40")["sfps"]["0"]["rx_power_dbm"] == [-40.0] * 4
    assert hw.set_path(s, "sfps.1.tx_power_dbm", "5")["sfps"]["1"]["tx_power_dbm"] == [5.0] * 4


def test_flicker_entry():
    s = hw.set_path(state(), "sfps.0.rx_power_dbm", "flicker:-20:-3:2")
    assert s["flicker"] == {"sfps.0.rx_power_dbm": {"low": -20.0, "high": -3.0, "period_s": 2.0}}
    assert hwstate.effective(s, 0.0)["sfps"]["0"]["rx_power_dbm"] == [-3.0] * 4
    assert hwstate.effective(s, 1.5)["sfps"]["0"]["rx_power_dbm"] == [-20.0] * 4
    steady = hw.set_path(s, "sfps.0.rx_power_dbm", "steady")
    assert steady["flicker"] == {}
    assert steady["sfps"]["0"]["rx_power_dbm"] == [-2.1] * 4
    assert hw.set_path(steady, "sfps.0.rx_power_dbm", "steady") == steady
    # a plain value ends the flicker too, or it would stay masked
    assert hw.set_path(s, "sfps.0.rx_power_dbm", "-5")["flicker"] == {}


class Fake:
    def __init__(self, fail_mv=False):
        self.calls, self.written, self.fail_mv = [], {}, fail_mv

    def __call__(self, argv, check=True):
        argv = list(argv[1:] if argv[0] == "sudo" else argv)
        self.calls.append(argv)
        if argv[:2] == ["docker", "exec"] and argv[3] == "cat":
            return json.dumps(state())
        if argv[:2] == ["docker", "cp"]:
            with open(argv[2], encoding="utf-8") as f:
                self.written[argv[3]] = json.load(f)
        if self.fail_mv and "mv" in argv:
            raise _sh.ShellError(argv, 1, "", "boom")
        return ""


def test_apply_writes_temp_file_then_renames():
    fake = Fake()
    with mock.patch("mlab._sh.run", side_effect=fake):
        hw.apply(load_topology(TOPO), "mir", "leaf1", "fans.1.status", "fail")
    cat, cp, mv = fake.calls
    assert cat == ["docker", "exec", "fab-mir-leaf1", "cat", STATE]
    name, tmp = cp[3].split(":", 1)
    assert name == "fab-mir-leaf1" and tmp != STATE and tmp.startswith(STATE)
    assert mv == ["docker", "exec", "fab-mir-leaf1", "mv", "-f", tmp, STATE]
    assert fake.written[cp[3]]["fans"][1]["status"] == "fail"


def test_apply_removes_the_temp_file_when_the_rename_fails():
    fake = Fake(fail_mv=True)
    with mock.patch("mlab._sh.run", side_effect=fake), pytest.raises(_sh.ShellError):
        hw.apply(load_topology(TOPO), "mir", "leaf1", "fans.1.status", "fail")
    assert fake.calls[-1][:5] == ["docker", "exec", "fab-mir-leaf1", "rm", "-f"]


def test_apply_writes_nothing_on_a_bad_value():
    fake = Fake()
    with mock.patch("mlab._sh.run", side_effect=fake), pytest.raises(ValueError):
        hw.apply(load_topology(TOPO), "mir", "leaf1", "fans.1.rpm", "-1")
    assert not any(c[1] == "cp" for c in fake.calls)


def test_hw_refused_on_vs(capsys):
    with mock.patch("mlab._sh.run") as run:
        for argv in (["set", "leaf1", "fans.1.status", "fail"], ["get", "leaf1"]):
            rc = cli.main(["hw", *argv, "--topo", "lab/topo/fabric.yml", "--platform", "vs"])
            assert rc == 2
            assert capsys.readouterr().err == "mlab: no hardware on vs\n"
    run.assert_not_called()


def test_cli_get_and_set(capsys):
    fake = Fake()
    base = ["--topo", TOPO]  # --platform defaults to mir
    with mock.patch("mlab._sh.run", side_effect=fake):
        assert cli.main(["hw", "get", "leaf1", "psus.0.status", *base]) == 0
        assert json.loads(capsys.readouterr().out) == "ok"
        assert cli.main(["hw", "get", "leaf1", *base]) == 0
        assert json.loads(capsys.readouterr().out) == state()
        assert cli.main(["hw", "set", "leaf1", "sfps.0.rx_power_dbm", "-7.5", *base]) == 0
    assert list(fake.written.values())[-1]["sfps"]["0"]["rx_power_dbm"] == [-7.5] * 4


@pytest.mark.parametrize("argv,expected", [
    (["set", "leaf1", "fans.1.rpm", "-1"], "0..12000"),
    (["set", "nosuch", "fans.1.status", "ok"], "no switch 'nosuch'"),
    (["set", "leaf1", "fans.1.status"], "needs <path> and <value>"),
    (["get", "leaf1", "fans.1.status", "ok"], "takes no value"),
    (["get", "leaf1", "fans.7.status"], "no such path"),
])
def test_cli_errors_are_one_line(capsys, argv, expected):
    with mock.patch("mlab._sh.run", side_effect=Fake()):
        assert cli.main(["hw", *argv, "--topo", TOPO]) == 2
    err = capsys.readouterr().err
    assert expected in err and err.startswith("mlab: ") and err.count("\n") == 1


def test_lock_dir_must_be_private(tmp_path, monkeypatch):
    d = tmp_path / "locks"
    d.mkdir(mode=0o777)
    os.chmod(d, 0o777)
    monkeypatch.setattr(hw, "LOCK_DIR", str(d))
    with pytest.raises(hw.HwError, match="mode 0700"):
        with hw.switch_lock("fab-mir-leaf1"):
            pass
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    (tmp_path / "elsewhere").mkdir(mode=0o700)
    monkeypatch.setattr(hw, "LOCK_DIR", str(link))
    with pytest.raises(hw.HwError):
        with hw.switch_lock("fab-mir-leaf1"):
            pass


def test_lock_wait_is_bounded(tmp_path, monkeypatch):
    import fcntl
    monkeypatch.setattr(hw, "LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setattr(hw, "LOCK_WAIT_S", 0.2)
    with hw.switch_lock("fab-mir-leaf1"):
        fd = os.open(tmp_path / "locks" / "hw-fab-mir-leaf1.lock", os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        t0 = time.monotonic()
        result = []
        th = threading.Thread(target=lambda: result.append(_try_lock()))
        th.start()
        th.join(5)
    assert isinstance(result[0], hw.HwError) and "still running" in str(result[0])
    assert time.monotonic() - t0 < 2


def _try_lock():
    try:
        with hw.switch_lock("fab-mir-leaf1"):
            return None
    except hw.HwError as e:
        return e
