"""The Oracle's flows job (ECMP prediction vs the path the counters show), mlab faked."""
import time

import pytest

from mirswitch.exp import e5_paths
from mirswitch.hwmodel import ecmp
from mirweb import flows
from tests.web.conftest import UNSAFE

MEMBERS = {"10.0.0.0": "Ethernet0", "10.0.0.4": "Ethernet4"}


def _wait(client, job, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = client.get(f"/api/flows/{job}").json()
        if v["state"] != "running":
            return v
        time.sleep(0.02)
    raise AssertionError("flows job still running")


@pytest.fixture
def fake_fabric(monkeypatch):
    """prepare() gives fixed members; send() puts the flow on the model's spine, except
    on vs, where the flows with an odd source port go the other way; the 3rd flow is
    unattributed on mir."""
    sent = []

    def prepare(topo, platform):
        return {"leaf": f"{topo.name}-{platform}-leaf1", "members": dict(MEMBERS),
                "ifaces": ["Ethernet0", "Ethernet4"], "hash_platform": "x86_64-mirlab_alpha32-r0",
                "hash_platform_source": "test", "prefix": "192.168.12.0/24",
                "spine_of": {"10.0.0.0": "spine1", "10.0.0.4": "spine2"},
                "hash_loaded": True if platform == "mir" else None,
                "src": "192.168.11.10", "dst": "192.168.12.10", "platform": platform}

    def send(prep, flow):
        sent.append((prep["platform"], flow.src_port, flow.dst_port))
        want = ecmp.select(prep["hash_platform"], flow, list(prep["members"]))
        nh = want
        if prep["platform"] == "vs" and flow.src_port % 2:
            nh = next(m for m in prep["members"] if m != want)
        if prep["platform"] == "mir" and len([s for s in sent if s[0] == "mir"]) == 3:
            return {"nh": None, "iface": None, "delta": {"Ethernet0": 3, "Ethernet4": 2},
                    "reason": "none_reached_threshold"}
        iface = prep["members"][nh]
        return {"nh": nh, "iface": iface, "delta": {i: (200 if i == iface else 2) for i in prep["ifaces"]},
                "reason": None}
    monkeypatch.setattr(flows, "prepare", prepare)
    monkeypatch.setattr(flows, "send", send)
    return sent


def _post(client, **kw):
    return client.post("/api/flows", json={"n": 5, "seed": 7, **kw}, headers=UNSAFE)


def test_flows_job_shape(client, deployed, fake_fabric):
    deployed([("fab", "mir"), ("fbb", "vs")])
    r = _post(client)
    assert r.status_code == 202
    v = _wait(client, r.json()["job"])
    assert v["state"] == "done"
    assert v["fabrics"]["mir"]["topo"] == "fabric-mir" and v["fabrics"]["vs"]["topo"] == "fabric-b"
    assert v["fabrics"]["mir"]["hash_loaded"] is True
    assert len(v["flows"]) == 5
    want = e5_paths.flows(5, "192.168.11.10", "192.168.12.10", seed=7)
    for rec, f in zip(v["flows"], want):
        assert set(rec) >= {"flow", "mir_path", "vs_path", "model_path", "mir_match", "vs_match"}
        assert (rec["flow"]["src_port"], rec["flow"]["dst_port"]) == (f.src_port, f.dst_port)
        nh = ecmp.select("x86_64-mirlab_alpha32-r0", f, list(MEMBERS))
        assert rec["model_path"] == {"nh": nh, "spine": {"10.0.0.0": "spine1", "10.0.0.4": "spine2"}[nh]}
        assert rec["vs_match"] is (f.src_port % 2 == 0)
        assert rec["vs_path"]["spine"] in ("spine1", "spine2")
    third = v["flows"][2]
    assert third["mir_path"] == {"nh": None, "spine": None, "unattributed": "none_reached_threshold",
                                 "delta": {"Ethernet0": 3, "Ethernet4": 2}}
    assert third["mir_match"] is None  # not measured: not scored
    assert all(r["mir_match"] is True for i, r in enumerate(v["flows"]) if i != 2)
    # the seed picks the flows: the same seed, the same flows
    assert e5_paths.flows(5, "a", "b", seed=7) == e5_paths.flows(5, "a", "b", seed=7)
    assert e5_paths.flows(3, "a", "b") == e5_paths.flows(3, "a", "b", seed=e5_paths.SEED)


def test_missing_fabric_marked_not_deployed(client, deployed, fake_fabric):
    deployed([("fab", "mir")])
    v = _wait(client, _post(client, n=2).json()["job"])
    assert v["state"] == "done"
    assert v["fabrics"]["vs"] == {"state": "not deployed", "wants": ["fabric-b on vs", "fabric on vs"]}
    for rec in v["flows"]:
        assert rec["vs_path"] == "not deployed" and rec["vs_match"] is None
        assert rec["mir_match"] is True
    assert {s[0] for s in fake_fabric} == {"mir"}
    deployed([])
    r = _post(client, n=1)
    assert r.status_code == 409 and "not deployed" in r.json()["detail"]


def test_vs_column_falls_back_to_fab_on_vs(client, deployed, fake_fabric):
    deployed([("fab", "vs")])
    v = _wait(client, _post(client, n=1).json()["job"])
    assert v["fabrics"]["vs"]["topo"] == "fabric" and v["fabrics"]["mir"]["state"] == "not deployed"


def test_flows_rate_limited(client, deployed, fake_fabric):
    deployed([("fab", "mir")])
    codes = []
    for _ in range(11):
        r = _post(client, n=1)
        codes.append(r.status_code)
        if r.status_code == 202:
            _wait(client, r.json()["job"])
    assert codes[:10] == [202] * 10 and codes[10] == 429


def test_body_validated(client, deployed, fake_fabric):
    deployed([("fab", "mir")])
    for body in ({"n": 0, "seed": 1}, {"n": 21, "seed": 1}, {"n": 1, "seed": -1},
                 {"n": 1, "seed": 2**31}, {"n": "5", "seed": 1}, {"n": 2, "seed": 1, "sport": 5000, "dport": 80},
                 {"n": 1, "seed": 1, "sport": 0, "dport": 80}, {"n": 1, "seed": 1, "sport": 5000},
                 {"n": 1, "seed": 1, "sport": 70000, "dport": 80}):
        assert client.post("/api/flows", json=body, headers=UNSAFE).status_code == 422, body
    v = _wait(client, _post(client, n=1, sport=40001, dport=443).json()["job"])
    assert (v["flows"][0]["flow"]["src_port"], v["flows"][0]["flow"]["dst_port"]) == (40001, 443)


def test_one_flows_job_at_a_time_and_not_during_deploy(client, deployed, fake_fabric, monkeypatch):
    import threading
    gate = threading.Event()
    real = flows.send

    def slow(prep, flow):
        gate.wait(5)
        return real(prep, flow)
    monkeypatch.setattr(flows, "send", slow)
    deployed([("fab", "mir")])
    first = _post(client, n=1).json()["job"]
    r = _post(client, n=1)
    assert r.status_code == 409 and r.json()["busy"] == first
    # a deploy waits for the flows job too
    d = client.post("/api/lab/deploy", json={"topo": "fabric-b", "platform": "vs"}, headers=UNSAFE)
    assert d.status_code == 409 and d.json() == {"busy": first, "kind": "flows"}
    gate.set()
    assert _wait(client, first)["state"] == "done"


def test_prepare_errors_are_reported_per_fabric(client, deployed, fake_fabric, monkeypatch):
    real = flows.prepare

    def prepare(topo, platform):
        if platform == "vs":
            raise TimeoutError("leaf1: port counters still N/A")
        return real(topo, platform)
    monkeypatch.setattr(flows, "prepare", prepare)
    deployed([("fab", "mir"), ("fbb", "vs")])
    v = _wait(client, _post(client, n=1).json()["job"])
    assert v["fabrics"]["vs"]["state"] == "error" and "N/A" in v["fabrics"]["vs"]["error"]
    assert v["flows"][0]["vs_path"] == "error" and v["flows"][0]["vs_match"] is None
    assert v["flows"][0]["mir_match"] is True


def test_volley_refused_while_a_cut_window_is_open(client, deployed, fake_fabric):
    deployed([("fab", "mir")])
    client.app.state.fault_lock.acquire("faultjob")
    try:
        r = _post(client, n=1)
        assert r.status_code == 409 and r.json() == {"busy": "faultjob", "kind": "faults"}
        assert client.app.state.flows_lock.owner is None
    finally:
        client.app.state.fault_lock.release()
    assert _wait(client, _post(client, n=1).json()["job"])["state"] == "done"

def test_fabrics_written_under_the_run_lock(fake_fabric, monkeypatch):
    """_measure wrote run.fabrics without run._mu while view() serialises
    it under the lock, so a poll during prepare could hit "dictionary changed size"."""
    from mlab.topo import load_topology
    from tests.web.conftest import REPO
    run = flows.FlowRun("j1", flows.FlowsBody(n=1, seed=1))
    unlocked = []

    class Checked(dict):
        def __setitem__(self, k, v):
            if not run._mu.locked():
                unlocked.append(k)
            super().__setitem__(k, v)
    run.fabrics = Checked()
    topo = load_topology(f"{REPO}/lab/topo/fabric-mir.yml")

    def boom(topo, platform):
        raise RuntimeError("leaf1 not converged")
    flows._measure(run, {"mir": ("fabric-mir", "mir", topo), "vs": None},
                   flows.FlowsBody(n=1, seed=1), lambda line: None)
    monkeypatch.setattr(flows, "prepare", boom)
    with pytest.raises(RuntimeError):
        flows._measure(run, {"mir": ("fabric-mir", "mir", topo), "vs": None},
                       flows.FlowsBody(n=1, seed=1), lambda line: None)
    assert run.fabrics["mir"]["state"] == "error" and run.fabrics["vs"]["state"] == "not deployed"
    assert unlocked == []
