"""Lab API (topologies, status, links, deploy/reset jobs), mlab faked."""
import json
import threading
import time

import pytest

from mirweb import jobs, lab, limits
from mlab import _sh, cli
from tests.web.conftest import UNSAFE


def _wait(client, job_id, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        j = client.get(f"/api/jobs/{job_id}").json()
        if j["state"] != "running":
            return j
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} still running")


def _post(client, what, topo="fabric", platform="vs"):
    return client.post(f"/api/lab/{what}", json={"topo": topo, "platform": platform}, headers=UNSAFE)


def test_topologies_allowlist(client):
    got = {t["name"]: t["platforms"] for t in client.get("/api/topologies").json()}
    assert got["fabric"] == ["vs", "vpp"] and got["fabric-b"] == ["vs", "vpp"]
    assert got["fabric-mir"] == ["mir"] and got["production-ref"] == ["mir"]
    assert set(got) >= {"fabric", "fabric-b", "fabric-mir", "production-ref"}
    assert all("/" not in n and not n.endswith(".yml") for n in got)  # stems, never paths


def test_lab_lock_serialises(client, monkeypatch):
    gate, running, peak = threading.Event(), [0], [0]
    mu = threading.Lock()

    def deploy(topo, platform, **kw):
        with mu:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        gate.wait(5)
        with mu:
            running[0] -= 1
        return {"total_s": 1.0}
    monkeypatch.setattr(cli, "deploy", deploy)
    monkeypatch.setattr(cli, "destroy", lambda topo, platform=None: None)
    r1 = _post(client, "deploy")
    assert r1.status_code == 202
    first = r1.json()["job"]
    # a second user presses Reset, then Deploy, while it runs: 409 naming the running job
    for what, topo in (("reset", "fabric"), ("deploy", "fabric-b"), ("deploy", "fabric")):
        r = _post(client, what, topo)
        assert r.status_code == 409 and r.json() == {"busy": first}
    gate.set()
    j = _wait(client, first)
    assert j["state"] == "done" and j["result"] == {"timings": {"total_s": 1.0}}
    r3 = _post(client, "deploy", "fabric-b")
    assert r3.status_code == 202
    assert _wait(client, r3.json()["job"])["state"] == "done"
    assert peak[0] == 1  # nothing interleaved


def test_job_failure_releases_lock(client, monkeypatch):
    def deploy(topo, platform, **kw):
        raise SystemExit("not enough RAM: need 9000 MB, have 100 MB available")
    monkeypatch.setattr(cli, "deploy", deploy)
    j = _wait(client, _post(client, "deploy").json()["job"])
    assert j["state"] == "failed" and "not enough RAM" in j["log_tail"][-1]
    assert _post(client, "deploy").status_code == 202  # lock released


def test_unknown_topology_404(client):
    for topo in ("nosuch", "../lab/topo/fabric", "fabric.yml", "lab/topo/fabric.yml", ""):
        assert _post(client, "deploy", topo).status_code in (404, 422), topo
        assert _post(client, "reset", topo).status_code in (404, 422), topo
    assert _post(client, "deploy", "nosuch").status_code == 404
    assert client.get("/api/topology/nosuch").status_code == 404
    assert client.get("/api/links/nosuch/vs").status_code == 404
    assert client.get("/api/jobs/nosuch").status_code == 404


def test_platform_not_allowed_for_topology_400(client):
    assert _post(client, "deploy", "fabric-mir", "vs").status_code == 400
    assert _post(client, "deploy", "production-ref", "vpp").status_code == 400
    assert _post(client, "reset", "fabric", "mir").status_code == 400
    assert _post(client, "deploy", "fabric", "bogus").status_code == 400
    assert client.get("/api/links/fabric/mir").status_code == 400


def test_status_when_lab_down(client, monkeypatch):
    monkeypatch.setattr(cli, "labelled_containers", lambda: [])
    r = client.get("/api/lab")
    assert r.status_code == 200 and r.json() == {"state": "down", "deployed": [], "clean": True,
                                                 "containers": 0}

    def broken():
        raise _sh.ShellError(["docker", "ps"], 1, "", "Cannot connect to the Docker daemon")
    monkeypatch.setattr(cli, "labelled_containers", broken)
    r = client.get("/api/lab")
    assert r.status_code == 200
    assert r.json()["state"] == "down" and "Docker daemon" in r.json()["error"]
    assert r.json()["clean"] is None  # unknown, not "clean"


def test_status_says_not_clean_for_leftovers_the_experiments_refuse(client, monkeypatch):
    """Stopped switches and host-only leftovers make no deployed fabric that
    is not "down", yet an experiment refuses to start next to them; the status says so with
    the experiments' own check, so the Lab room can offer "Clear the lab"."""
    rows = [{"name": "fab-vs-spine1", "state": "exited", "topo": "fab", "platform": "vs", "role": "switch"},
            {"name": "star-vs-h1", "state": "running", "topo": "star", "platform": "vs", "role": "host"}]
    monkeypatch.setattr(cli, "labelled_containers", lambda: rows)
    monkeypatch.setattr(cli, "status", lambda topo, platform=None: {
        "switches": {s.name: "exited" if s.name == "spine1" else "missing" for s in topo.switches},
        "hosts": {}})
    body = client.get("/api/lab").json()
    assert all(d["state"] == "down" for d in body["deployed"])
    assert body["clean"] is False and body["containers"] == 2


def test_lab_status_is_cached_and_refreshed_once_at_a_time(client, monkeypatch):
    """Every tab polls GET /api/lab every 4 s; it used the uncached status()
    (docker per fabric), so slow reads piled up. It shares one read per STATUS_CACHE_S, and
    while one refresh runs the others get the last value."""
    calls, gate, started = [0], threading.Event(), threading.Event()

    def rows():
        calls[0] += 1
        if calls[0] == 2:
            started.set()
            gate.wait(5)
        return []
    monkeypatch.setattr(cli, "labelled_containers", rows)
    monkeypatch.setattr(lab, "STATUS_CACHE_S", 2.0)
    t = [100.0]
    monkeypatch.setattr(lab, "now", lambda: t[0])
    for _ in range(5):
        assert client.get("/api/lab").json()["clean"] is True
    assert calls[0] == 1
    t[0] += 3  # stale: the next read refreshes, and blocks in docker
    th = threading.Thread(target=client.get, args=("/api/lab",))
    th.start()
    assert started.wait(5)
    for _ in range(3):  # meanwhile: the last value, no new docker call
        assert client.get("/api/lab").status_code == 200
    assert calls[0] == 2
    gate.set()
    th.join(5)


def test_status_partial_and_up(client, monkeypatch):
    rows = [{"name": f"fab-vs-{n}", "state": "running", "topo": "fab", "platform": "vs",
             "role": "switch"} for n in ("spine1", "spine2", "leaf1")]
    rows.append({"name": "fbb-vpp-spine1", "state": "running", "topo": "fbb", "platform": "vpp",
                 "role": "switch"})
    monkeypatch.setattr(cli, "labelled_containers", lambda: rows)

    def status(topo, platform=None):
        up = {r["name"] for r in rows}
        return {"switches": {s.name: "running" if cli.cname(topo, platform, s.name) in up
                             else "missing" for s in topo.switches}, "hosts": {}}
    monkeypatch.setattr(cli, "status", status)
    body = client.get("/api/lab").json()
    assert body["state"] == "partial"
    fab = next(d for d in body["deployed"] if d["topo"] == "fabric")
    assert fab["platform"] == "vs" and fab["state"] == "partial"
    assert fab["switches"] == {"spine1": "up", "spine2": "up", "leaf1": "up", "leaf2": "down"}
    rows.append({"name": "fab-vs-leaf2", "state": "running", "topo": "fab", "platform": "vs",
                 "role": "switch"})
    rows.pop(3)  # fbb gone
    body = client.get("/api/lab").json()
    assert body["state"] == "up" and [(d["topo"], d["state"]) for d in body["deployed"]] == [("fabric", "up")]


def test_topology_nodes_links_and_port_names(client):
    t = client.get("/api/topology/fabric").json()
    assert t["name"] == "fabric" and t["platforms"] == ["vs", "vpp"]
    kinds = {n["name"]: n["kind"] for n in t["nodes"]}
    assert kinds == {"spine1": "switch", "spine2": "switch", "leaf1": "switch", "leaf2": "switch",
                     "h1": "host", "h2": "host"}
    l0 = t["links"][0]
    assert (l0["a"], l0["b"]) == ("spine1", "leaf1")
    assert l0["ports"]["vs"] == {"a": "Ethernet0", "b": "Ethernet0"}
    l2 = t["links"][2]  # spine2:0 - leaf1:1
    assert l2["ports"]["vs"] == {"a": "Ethernet0", "b": "Ethernet4"}
    assert l2["ports"]["vpp"] == {"a": "Ethernet0", "b": "Ethernet1"}
    host = next(l for l in t["links"] if l["b"] == "h1" or l["a"] == "h1")
    assert "eth0" in host["ports"]["vs"].values()
    pr = client.get("/api/topology/production-ref").json()
    assert pr["platforms"] == ["mir"] and all("mir" in l["ports"] for l in pr["links"])


def _portstat_json(counters):
    return json.dumps({i: {"STATE": st, "RX_OK": f"{rx:,}", "TX_OK": f"{tx:,}",
                           "RX_BPS": "N/A", "TX_BPS": "1.50 KB/s"}
                       for i, (st, rx, tx) in counters.items()})


def test_links_cached_2s(client, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(lab, "now", lambda: t[0])
    calls = {}
    tick = [0]

    def portstat(container):
        calls[container] = calls.get(container, 0) + 1
        n = 100 * tick[0]
        return _portstat_json({f"Ethernet{i}": ("U", 1000 + n, 2000 + 2 * n) for i in (0, 4, 8)})
    monkeypatch.setattr(lab, "_portstat", portstat)
    first = client.get("/api/links/fabric/vs").json()
    t[0] += 1.9
    tick[0] = 1
    assert client.get("/api/links/fabric/vs").json() == first  # cached: no new read
    assert calls == {f"fab-vs-{s}": 1 for s in ("spine1", "spine2", "leaf1", "leaf2")}
    l0 = first[0]
    assert {k: l0[k] for k in ("a", "a_port", "b", "b_port", "oper")} == {
        "a": "spine1", "a_port": "Ethernet0", "b": "leaf1", "b_port": "Ethernet0", "oper": "up"}
    assert l0["rx_pps"] is None  # one read so far: no rate yet, never a placeholder number
    assert l0["rx_bps"] is None and l0["tx_bps"] == 12000.0  # portstat's own rate, B/s * 8
    t[0] += 0.2  # 2.1 s after the first read
    second = client.get("/api/links/fabric/vs").json()
    assert all(v == 2 for v in calls.values())
    assert second[0]["rx_pps"] == pytest.approx(100 / 2.1) and second[0]["tx_pps"] == pytest.approx(200 / 2.1)


def test_links_when_switch_down(client, monkeypatch):
    def portstat(container):
        if container == "fab-vs-leaf2":
            raise _sh.ShellError(["docker"], 1, "", "Error: No such container: fab-vs-leaf2")
        return _portstat_json({f"Ethernet{i}": ("U", 1, 1) for i in (0, 4, 8)})
    monkeypatch.setattr(lab, "_portstat", portstat)
    r = client.get("/api/links/fabric/vs")
    assert r.status_code == 200
    by = {(l["a"], l["b"]): l for l in r.json()}
    assert by[("spine1", "leaf1")]["oper"] == "up"
    down = by[("spine1", "leaf2")]
    assert down["oper"] == "down" and down["rx_pps"] is None and "leaf2" in down["error"]


def test_reset_is_destroy_then_deploy(client, monkeypatch):
    order = []
    monkeypatch.setattr(cli, "destroy", lambda topo, platform=None: order.append(("destroy", topo.name)))
    monkeypatch.setattr(cli, "deploy", lambda topo, platform, **kw: order.append(
        ("deploy", topo.name, platform)) or {"total_s": 2.0})
    r = _post(client, "reset", "fabric-b", "vpp")
    assert r.status_code == 202
    j = _wait(client, r.json()["job"])
    assert j["state"] == "done"
    assert order == [("destroy", "fbb"), ("deploy", "fbb", "vpp")]


def test_runner_keeps_200_log_lines_and_releases_lock():
    runner = jobs.Runner()
    lock = limits.Lock("lab")

    def fn(log):
        for i in range(250):
            log(f"line {i}")
        return {"ok": True}
    jid = runner.submit("test", fn, lock)
    end = time.monotonic() + 5
    while runner.get(jid)["state"] == "running" and time.monotonic() < end:
        time.sleep(0.01)
    j = runner.get(jid)
    assert j["state"] == "done" and j["result"] == {"ok": True}
    assert len(j["log_tail"]) == 200 and j["log_tail"][-1] == "line 249"
    assert lock.owner is None
    lock.acquire("someone")
    with pytest.raises(jobs.Busy) as e:
        runner.submit("test", fn, lock)
    assert e.value.job_id == "someone"


def test_deploy_and_reset_turn_on_port_counters(client, monkeypatch):
    """A web deploy/reset enables port counter polling on every switch, so
    /api/links has rates (the lab configs leave counterpoll off)."""
    polled = []
    monkeypatch.setattr(lab, "_counterpoll", lambda c: polled.append(c))
    monkeypatch.setattr(cli, "deploy", lambda topo, platform, **kw: {"total_s": 1.0})
    monkeypatch.setattr(cli, "destroy", lambda topo, platform=None: None)
    for what in ("deploy", "reset"):
        polled.clear()
        j = _wait(client, _post(client, what).json()["job"])
        assert j["state"] == "done"
        assert sorted(polled) == [f"fab-vs-{s}" for s in ("leaf1", "leaf2", "spine1", "spine2")]
        assert any("counterpoll port enable" in line for line in j["log_tail"])


def test_counterpoll_failure_is_logged_not_fatal(client, monkeypatch):
    def fail(c):
        raise _sh.ShellError(["docker"], 1, "", f"{c}: boom")
    monkeypatch.setattr(lab, "_counterpoll", fail)
    monkeypatch.setattr(cli, "deploy", lambda topo, platform, **kw: {"total_s": 1.0})
    j = _wait(client, _post(client, "deploy").json()["job"])
    assert j["state"] == "done"
    assert any("counters not enabled" in line and "boom" in line for line in j["log_tail"])


def test_deploy_refused_while_fault_window_open(client, monkeypatch):
    monkeypatch.setattr(cli, "deploy", lambda topo, platform, **kw: pytest.fail("must not deploy"))
    monkeypatch.setattr(cli, "destroy", lambda topo, platform=None: pytest.fail("must not destroy"))
    fl = client.app.state.fault_lock
    assert fl.acquire("fault-1")
    try:
        for what in ("deploy", "reset"):
            r = _post(client, what)
            assert r.status_code == 409 and r.json() == {"busy": "fault-1", "kind": "faults"}
        assert client.app.state.lab_lock.owner is None  # taken and given back
    finally:
        fl.release()


def test_links_serve_stale_while_refreshing(client, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(lab, "now", lambda: t[0])
    gate, entered = threading.Event(), threading.Event()
    slow = [False]

    def portstat(container):
        if slow[0]:
            entered.set()
            gate.wait(5)
        return _portstat_json({f"Ethernet{i}": ("U", 1, 1) for i in (0, 4, 8)})
    monkeypatch.setattr(lab, "_portstat", portstat)
    first = client.get("/api/links/fabric/vs").json()
    assert "stale" not in first[0]
    t[0] += 3
    slow[0] = True
    th = threading.Thread(target=lambda: client.get("/api/links/fabric/vs"))
    th.start()
    assert entered.wait(5)
    r = client.get("/api/links/fabric/vs")  # does not wait for the slow refresh
    assert r.status_code == 200 and all(l["stale"] is True for l in r.json())
    gate.set()
    th.join(5)
    assert "stale" not in client.get("/api/links/fabric/vs").json()[0]


def test_memory_headroom_for_the_oracle_pair(client):
    """The Lab room shows whether a second fabric fits: MemAvailable and mlab's estimates."""
    from mlab.runtime import runtime_class
    m = client.get("/api/lab/memory").json()
    assert isinstance(m["available_mb"], int) and m["total_mb"] >= m["available_mb"] > 0
    mir, vs = m["needs"]["fabric-mir/mir"], m["needs"]["fabric-b/vs"]
    assert mir == {"per_switch_mb": runtime_class("mir").mem_estimate_mb,
                   "mb": 4 * runtime_class("mir").mem_estimate_mb}
    assert vs["mb"] == 4 * runtime_class("vs").mem_estimate_mb
    assert "fabric-b/mir" not in m["needs"]
