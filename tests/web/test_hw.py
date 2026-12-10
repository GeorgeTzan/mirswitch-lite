"""The Chassis room's hardware API (mir only), mlab's docker calls faked."""
import copy
import json

import pytest

from mirweb import console, hw
from mlab import hw as mhw
from tests.web.conftest import UNSAFE

STATE = {"fans": [{"rpm": 9000, "status": "ok"} for _ in range(6)],
         "psus": [{"status": "ok", "voltage": 12.0, "power_w": 180.0} for _ in range(2)],
         "thermals": [{"temp_c": 38.0, "high_c": 80.0} for _ in range(3)],
         "sfps": {"0": {"present": True, "vendor": "MirLab", "rx_power_dbm": [-2.1] * 8,
                        "tx_power_dbm": [-1.0] * 8}},
         "flicker": {}}


@pytest.fixture
def fake_hw(monkeypatch, tmp_path):
    """One stored hw-state per container; apply() runs for real (validation, lock, write)
    against it."""
    files = {}
    writes = []

    def read(name):
        return copy.deepcopy(files.setdefault(name, copy.deepcopy(STATE)))

    def copy_text(name, text, path):
        writes.append((name, path))
        files[name] = json.loads(text)

    def docker(*args, check=True):
        return ""
    lockdir = tmp_path / "locks"
    lockdir.mkdir(mode=0o700)
    monkeypatch.setattr(mhw, "LOCK_DIR", str(lockdir))
    monkeypatch.setattr(mhw, "_read", read)
    monkeypatch.setattr(mhw.base, "copy_text", copy_text)
    monkeypatch.setattr(mhw.base, "docker", docker)
    return {"files": files, "writes": writes}


def _set(client, switch="spine1", **body):
    return client.post(f"/api/hw/{switch}", json=body, headers=UNSAFE)


def test_hw_mir_only(client, deployed, fake_hw):
    deployed([("fbb", "vs")])
    r = client.get("/api/hw/spine1")
    assert r.status_code == 409 and "mir only" in r.json()["detail"]
    assert _set(client, path="fans.0.status", value="fail").status_code == 409
    for topo in ("fabric-b", "fabric"):  # vs/vpp topologies have no hardware
        r = client.get(f"/api/hw/spine1?topo={topo}")
        assert r.status_code == 400 and "mir only" in r.json()["detail"]
        assert _set(client, path="fans.0.status", value="fail", topo=topo).status_code == 400
    assert client.get("/api/hw/spine1?topo=nosuch").status_code == 404
    assert client.get("/api/hw/spine1/reaction").status_code == 409
    deployed([("fab", "mir")])
    assert client.get("/api/hw/h1").status_code == 404     # a host has no chassis
    assert client.get("/api/hw/nosuch").status_code == 404
    r = client.get("/api/hw/spine1")
    assert r.status_code == 200
    v = r.json()
    assert v["topo"] == "fabric-mir" and v["switch"] == "spine1"
    assert v["state"]["fans"][0] == {"rpm": 9000, "status": "ok"}
    assert v["effective"]["fans"][0]["rpm"] == 9000
    assert v["platform"]["name"] == "x86_64-mirlab_beta16-r0" and v["platform"]["n_fans"] == 6
    ports = v["platform"]["ports"]
    assert len(ports) == 16 and ports[0]["breakout_modes"] == ["1x200G", "2x100G"]
    assert ports[0]["names"] == ["Ethernet0"] and ports[0]["link"] == {"peer": "leaf1", "peer_port": "Ethernet0"}
    assert ports[5]["link"] is None
    assert v["hardware"] == {"platform": "x86_64-mirlab_beta16-r0", "serial": "MLB16-0001",
                             "base_mac": "52:54:00:aa:00:01"}
    deployed([("fab", "mir"), ("fbb", "vs")])  # the vs fabric beside it changes nothing
    assert client.get("/api/hw/leaf1").json()["platform"]["n_fans"] == 4


def test_hw_validation_passthrough(client, deployed, fake_hw):
    deployed([("fab", "mir")])
    r = _set(client, path="fans.1.status", value="fail")
    assert r.status_code == 200 and r.json()["state"]["fans"][1]["status"] == "fail"
    assert fake_hw["files"]["fab-mir-spine1"]["fans"][1]["status"] == "fail"
    r = _set(client, path="sfps.0.rx_power_dbm", value="flicker:-30:-2:2")
    assert r.status_code == 200
    assert fake_hw["files"]["fab-mir-spine1"]["flicker"]["sfps.0.rx_power_dbm"]["period_s"] == 2.0
    n = len(fake_hw["writes"])
    # mlab.hw's own refusals come back as 400 with its reason; nothing is written
    for path, value, why in (("fans.0.rpm", "+5", "is not an integer"),
                             ("fans.0.rpm", "99999", "is not an integer"),
                             ("fans.9.status", "fail", "no such path"),
                             ("fans.0.status", "broken", "is not one of"),
                             ("eeprom.serial", "x", "cannot be set"),
                             ("fans.0.rpm;reboot", "1", "cannot be set"),
                             ("sfps.0.rx_power_dbm", "41", "is not a number")):
        r = _set(client, path=path, value=value)
        assert r.status_code == 400 and why in r.json()["detail"], (path, value, r.json())
    assert len(fake_hw["writes"]) == n
    for body in ({"path": "fans.0.rpm"}, {"path": 1, "value": "1"}, {"path": "x" * 200, "value": "1"}):
        assert client.post("/api/hw/spine1", json=body, headers=UNSAFE).status_code == 422


def test_hw_set_rate_limited(client, deployed, fake_hw):
    deployed([("fab", "mir")])
    codes = [_set(client, path="fans.0.rpm", value=str(5000 + i)).status_code for i in range(31)]
    assert codes[:30] == [200] * 30 and codes[30] == 429


def test_reaction_runs_fixed_commands(client, deployed, fake_hw, monkeypatch):
    ran = []

    def run(topo, platform, switch, argv, timeout=30):
        ran.append((topo.name, platform, switch, tuple(argv)))
        return {"rc": 0, "stdout": f"out of {argv[0]}", "stderr": "", "truncated": False}
    monkeypatch.setattr(console, "run", run)
    deployed([("fab", "mir")])
    r = client.get("/api/hw/leaf1/reaction?port=Ethernet8")
    assert r.status_code == 200
    v = r.json()
    assert set(v) >= {"fan", "psu", "dom", "syslog"}
    argvs = {a for *_, a in ran}
    assert ("show", "platform", "fan") in argvs and ("show", "platform", "psustatus") in argvs
    assert ("show", "interfaces", "transceiver", "eeprom", "--dom", "Ethernet8") in argvs
    assert ("sh", "-c", hw.SYSLOG_SCRIPT) in argvs
    assert all(r[:3] == ("fab", "mir", "leaf1") for r in ran)
    # the port is one of the switch's own; anything else is refused before running
    n = len(ran)
    for port in ("Ethernet8;reboot", "Ethernet999", "eth0", "Ethernet01"):
        assert client.get(f"/api/hw/leaf1/reaction?port={port}").status_code == 400, port
    assert len(ran) == n
    assert "thermalctld|psud|xcvrd|mirsw" in hw.SYSLOG_SCRIPT and "tail -n 20" in hw.SYSLOG_SCRIPT


def test_hw_change_refused_while_a_lab_job_or_experiment_runs(client, deployed, fake_hw):
    """A deploy/reset or an experiment (it holds the lab lock and deploys its own fab on mir)
    must not have its hardware changed underneath it; reads stay allowed."""
    deployed([("fab", "mir")])
    client.app.state.lab_lock.acquire("expjob")
    try:
        r = _set(client, path="fans.0.status", value="fail")
        assert r.status_code == 409 and r.json() == {"busy": "expjob"}
        assert fake_hw["writes"] == []
        assert client.get("/api/hw/spine1").status_code == 200
    finally:
        client.app.state.lab_lock.release()
    assert _set(client, path="fans.0.status", value="fail").status_code == 200


def test_hw_change_refused_during_a_cut_window_or_a_volley(client, deployed, fake_hw):
    """An optic flicker or a fan failure during a cable-cut window or an
    Oracle volley would skew that measurement."""
    deployed([("fab", "mir")])
    st = client.app.state
    for lock, kind in ((st.fault_lock, "faults"), (st.flows_lock, "flows")):
        lock.acquire("measuring")
        try:
            r = _set(client, path="sfps.0.rx_power_dbm", value="flicker:-30:-2:2")
            assert r.status_code == 409 and r.json() == {"busy": "measuring", "kind": kind}
            assert fake_hw["writes"] == []
            assert client.get("/api/hw/spine1").status_code == 200
        finally:
            lock.release()
    assert _set(client, path="fans.0.status", value="fail").status_code == 200