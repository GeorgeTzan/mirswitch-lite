"""Cut a cable (config interface shutdown|startup) and the measured detection timeline."""
import threading
import time

import pytest

from mirweb import console, faults
from tests.web.conftest import COOKIE, ORIGIN, UNSAFE, ws_headers


_h = ws_headers


def _post(client, **kw):
    body = {"topo": "fabric", "platform": "vs", "switch": "spine1", "port": "Ethernet0",
            "action": "down", **kw}
    return client.post("/api/faults/link", json=body, headers=UNSAFE)


def _wait(client, job, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        t = client.get(f"/api/faults/{job}").json()
        if t["state"] != "running":
            return t
        time.sleep(0.02)
    raise AssertionError("fault job still running")


def _line(t, oper, bgp, bfd=""):
    return f"{t:.3f} o={oper} g={bgp} b={bfd}"


@pytest.fixture
def fake_lab(monkeypatch):
    """Fake pollers (per container: a list of sample lines) and a fake console runner."""
    T0 = 1000.0
    ran, scripts = [], {}
    lines = {
        # spine1: port down 12 ms after the command, BGP to leaf1 (10.0.0.1) Idle at 840 ms
        "fab-vs-spine1": [_line(999.9, "up", "Established"), _line(1000.012, "down", "Established"),
                          _line(1000.110, "down", "Established"), _line(1000.840, "down", "Idle")],
        # leaf1 (Ethernet0, peer 10.0.0.0): its port follows 30 ms later, BGP at 900 ms
        "fab-vs-leaf1": [_line(999.95, "up", "Established"), _line(1000.030, "down", "Established"),
                         _line(1000.900, "down", "Active")],
    }

    def poll(container, script):
        scripts[container] = script
        return iter(lines[container])
    monkeypatch.setattr(faults, "_poll_lines", poll)
    monkeypatch.setattr(faults, "clock", lambda: T0)
    monkeypatch.setattr(faults, "WINDOW_S", 0.3)

    def run(topo, platform, switch, argv, timeout=30):
        ran.append((topo.name, platform, switch, argv))
        return {"rc": 0, "stdout": "", "stderr": "", "truncated": False}
    monkeypatch.setattr(console, "run", run)
    return {"ran": ran, "scripts": scripts}


def test_only_switch_switch_ports(client, fake_lab):
    for kw in ({"switch": "leaf1", "port": "Ethernet8"},   # leaf1 -> h1: a host port
               {"switch": "spine1", "port": "Ethernet12"},  # no link
               {"switch": "h1", "port": "eth0"},            # a host
               {"switch": "spine1", "port": "Ethernet0;reboot"},
               {"switch": "nosuch", "port": "Ethernet0"}):
        r = _post(client, **kw)
        assert r.status_code == 400, kw
    assert _post(client, action="reboot").status_code == 422
    assert _post(client, topo="nosuch").status_code == 404
    assert _post(client, platform="mir").status_code == 400
    assert fake_lab["ran"] == []
    # vpp names the same port differently: leaf1:1 is Ethernet4 on vs, Ethernet1 on vpp
    assert _post(client, switch="leaf1", port="Ethernet1", platform="vs").status_code == 400
    r = _post(client, switch="leaf1", port="Ethernet1", platform="vpp")
    assert r.status_code == 202


def test_timeline_from_fake_polls(client, fake_lab):
    r = _post(client)
    assert r.status_code == 202
    body = r.json()
    assert body["link"] == {"a": "spine1", "a_port": "Ethernet0", "b": "leaf1", "b_port": "Ethernet0"}
    t = _wait(client, body["job"])
    assert t["state"] == "done", t
    assert fake_lab["ran"] == [("fab", "vs", "spine1", ["config", "interface", "shutdown", "Ethernet0"])]
    ev = [(e["what"], e.get("switch"), e.get("to"), e["t_ms"]) for e in t["events"]]
    assert ev[0] == ("command", "spine1", None, 0.0)
    assert ("returned", "spine1", None, 0.0) in ev
    measured = [e for e in ev if e[0] in ("port", "bgp", "bfd")]
    assert measured == [("port", "spine1", "down", 12.0), ("port", "leaf1", "down", 30.0),
                        ("bgp", "spine1", "Idle", 840.0), ("bgp", "leaf1", "Active", 900.0)]
    port_ev = next(e for e in t["events"] if e["what"] == "port")
    assert port_ev["from"] == "up" and port_ev["sample_gap_ms"] == pytest.approx(112.0)
    assert t["bfd"] is False  # fabric.yml has no bfd block: not polled, said so
    assert set(t["poll_period_ms"]) == {"spine1", "leaf1"}
    # each poller reads its own port and the far end's address as BGP peer
    s1, l1 = fake_lab["scripts"]["fab-vs-spine1"], fake_lab["scripts"]["fab-vs-leaf1"]
    assert "PORT_TABLE:Ethernet0 " in s1 and "neighbors 10.0.0.1 json" in s1
    assert "PORT_TABLE:Ethernet0 " in l1 and "neighbors 10.0.0.0 json" in l1
    assert "bfd" not in s1


def test_fault_ws_streams_events(client, fake_lab):
    job = _post(client).json()["job"]
    got = []
    with client.websocket_connect(f"/ws/faults/{job}", headers=_h(client)) as ws:
        while True:
            m = ws.receive_json()
            got.append(m)
            if "done" in m:
                break
    events = [m["event"] for m in got if "event" in m]
    assert [e["what"] for e in events][:1] == ["command"]
    assert got[-1]["done"]["state"] == "done"
    assert len([e for e in events if e["what"] == "port"]) == 2


def test_fault_ws_unknown_job(client):
    with client.websocket_connect("/ws/faults/nosuch", headers=_h(client)) as ws:
        assert ws.receive_json()["code"] == 404


def test_one_fault_at_a_time_and_not_during_lab_job(client, fake_lab, monkeypatch):
    monkeypatch.setattr(faults, "WINDOW_S", 5.0)
    gate = threading.Event()

    def slow(container, script):  # one baseline sample, then quiet until the gate opens
        yield _line(999.9, "up", "Established")
        gate.wait(5)
    monkeypatch.setattr(faults, "_poll_lines", slow)
    first = _post(client).json()["job"]
    r = _post(client, switch="spine2")
    assert r.status_code == 409 and r.json() == {"busy": first}
    gate.set()
    _wait(client, first)
    client.app.state.lab_lock.acquire("deployjob")
    try:
        r = _post(client)
        assert r.status_code == 409 and r.json() == {"busy": "deployjob", "kind": "lab"}
    finally:
        client.app.state.lab_lock.release()


def test_failed_command_is_on_the_timeline(client, fake_lab, monkeypatch):
    monkeypatch.setattr(console, "run", lambda *a, **k: {"rc": 1, "stdout": "",
                                                         "stderr": "Error: no such port", "truncated": False})
    t = _wait(client, _post(client).json()["job"])
    ret = next(e for e in t["events"] if e["what"] == "returned")
    assert ret["rc"] == 1 and "no such port" in ret["detail"]


def test_parse_sample():
    assert faults.parse_sample("1000.5 o=up g=Established b=") == (1000.5, {"port": "up", "bgp": "Established", "bfd": None})
    assert faults.parse_sample("garbage") is None
    assert faults.parse_sample("1000.5 o= g= b=down") == (1000.5, {"port": None, "bgp": None, "bfd": "down"})


def test_fault_ws_closes_after_logout(client, fake_lab, monkeypatch):
    monkeypatch.setattr(faults, "WINDOW_S", 5.0)
    gate = threading.Event()

    def slow(container, script):
        yield _line(999.9, "up", "Established")
        gate.wait(5)
    monkeypatch.setattr(faults, "_poll_lines", slow)
    job = _post(client).json()["job"]
    try:
        with client.websocket_connect(f"/ws/faults/{job}", headers=_h(client)) as ws:
            assert "event" in ws.receive_json()
            assert client.post("/api/logout", headers=UNSAFE).status_code == 204
            while True:
                m = ws.receive_json()
                if "error" in m:
                    break
            assert m == {"error": "login required", "code": 401}
    finally:
        gate.set()


def test_fault_refused_while_deploy_runs_and_lock_given_back(client, fake_lab):
    client.app.state.lab_lock.acquire("deployjob")
    try:
        r = _post(client)
        assert r.status_code == 409 and r.json() == {"busy": "deployjob", "kind": "lab"}
        assert client.app.state.fault_lock.owner is None
    finally:
        client.app.state.lab_lock.release()


def test_cut_refused_while_a_volley_runs(client, fake_lab):
    """A cable cut during an Oracle volley would skew the volley (and the
    volley the cut's timeline): each refuses while the other runs."""
    client.app.state.flows_lock.acquire("flowsjob")
    try:
        r = _post(client)
        assert r.status_code == 409 and r.json() == {"busy": "flowsjob", "kind": "flows"}
        assert client.app.state.fault_lock.owner is None
    finally:
        client.app.state.flows_lock.release()
    assert _post(client).status_code == 202