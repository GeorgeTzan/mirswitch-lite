import json
from types import SimpleNamespace
from unittest import mock

import pytest

from mlab.exp import common, e2_pps

GOOD = {"end": {"sum_received": {"packets": 1000, "lost_packets": 100, "seconds": 10.0}}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Everything touching docker/cli/iperf3/time patched; returns call recorders."""
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    monkeypatch.setattr(common, "require_clean_lab", lambda: None)
    monkeypatch.setattr(e2_pps.time, "sleep", lambda s: None)
    monkeypatch.setattr(e2_pps, "_cpu", lambda: [0] * 8)
    monkeypatch.setattr(common, "start_server", lambda s: None)
    monkeypatch.setattr(common, "wait_ping", lambda *a, **k: 0.0)
    monkeypatch.setattr(e2_pps, "docker", lambda *a, **k: "")
    rec = SimpleNamespace(deploys=[], destroys=[], runtimes=[], iperf=mock.Mock(return_value=GOOD))

    def deploy(topo, platform, runtime=None):
        rec.deploys.append(topo.name)
        rec.runtimes.append(runtime)
        return {"total_s": 1.0}

    monkeypatch.setattr(e2_pps.cli, "deploy", deploy)
    monkeypatch.setattr(e2_pps.cli, "destroy", lambda t, p=None: rec.destroys.append(t.name))
    monkeypatch.setattr(common, "iperf3", lambda *a, **k: rec.iperf(*a, **k))
    monkeypatch.setattr(common, "git_rev", lambda: "abc")
    return rec


def _summary(tmp_path, platform):
    runs = list((tmp_path / "e2_pps" / platform).iterdir())
    assert len(runs) == 1
    return runs[0], runs[0] / "summary.json"


def test_quick_run_summary_and_poll_recorded(env, tmp_path):
    out = e2_pps.run("vpp", None, True, poll_sleep_usec=None)
    s = json.loads((out / "summary.json").read_text())
    assert s["poll_sleep_usec"] is None and s["complete"]
    assert env.runtimes[0].poll_sleep_usec is None and env.runtimes[0].topo_name == "fab"
    assert s["e2a"][0]["trials"][0]["rx_pps"] == pytest.approx(90.0)
    assert env.destroys == ["fab", "star"]  # one destroy per deploy


def test_poll_sleep_value_and_vs_unset(env):
    out = e2_pps.run("vpp", None, True, poll_sleep_usec=50)
    assert json.loads((out / "summary.json").read_text())["poll_sleep_usec"] == 50
    assert env.runtimes[-1].poll_sleep_usec == 50
    vs = e2_pps.run("vs", None, True)
    s = json.loads((vs / "summary.json").read_text())
    assert "poll_sleep_usec" not in s and env.runtimes[-1].platform == "vs"


@pytest.mark.parametrize("where", ["deploy", "ping", "iperf"])
def test_e2a_failure_is_status_error_and_destroyed(env, tmp_path, monkeypatch, where):
    if where == "deploy":
        monkeypatch.setattr(e2_pps.cli, "deploy", mock.Mock(side_effect=RuntimeError("boom")))
    elif where == "ping":
        monkeypatch.setattr(common, "wait_ping", mock.Mock(side_effect=TimeoutError("x")))
    else:
        monkeypatch.setattr(common, "start_server", mock.Mock(side_effect=TimeoutError("x")))
    out = e2_pps.run("vs", None, True)
    assert env.destroys == ["fab"]  # E2b is not attempted after a failed E2a
    s = json.loads((out / "summary.json").read_text())
    assert s["status"] == "error" and s["error"].startswith("e2a: ") and s["quick"] is True


def test_error_trial_stays_error(env):
    env.iperf.return_value = {"error": "unable to connect", "stderr": ""}
    out = e2_pps.run("vs", None, True)
    s = json.loads((out / "summary.json").read_text())
    t = s["e2a"][0]["trials"][0]
    assert t["error"] == "unable to connect" and "rx_pps" not in t
    assert s["e2b"][0]["rx_pps_total"] is None and s["e2b"][0]["n_ok"] == 0
    assert s["status"] == "partial"


def test_partial_pair_failure_total_none(env, tmp_path):
    env.iperf.side_effect = [GOOD, {"error": "x", "stderr": ""}]
    res = e2_pps._e2b_one("vs", 2, True, None, tmp_path)
    assert res["n_ok"] == 1 and res["rx_pps_total"] is None and res["ports"] == 4
    assert [("error" in e) for e in res["per_pair"]].count(True) == 1


def test_thread_crash_becomes_error(env):
    env.iperf.side_effect = TimeoutError("hung")
    out = e2_pps.run("vs", None, True)
    t = json.loads((out / "summary.json").read_text())["e2a"][0]["trials"][0]
    assert "crashed" in t["error"] and "rx_pps" not in t


def test_start_server_waits_for_listener(monkeypatch):
    outs = iter(["", "", "LISTEN 0 1 0.0.0.0:5201 0.0.0.0:*"])
    monkeypatch.setattr(common, "docker", lambda *a, **k: next(outs) if a[2] == "ss" else "")
    monkeypatch.setattr(common.time, "sleep", lambda s: None)
    common.start_server("c")


def test_start_server_fails_loudly(monkeypatch):
    monkeypatch.setattr(common, "docker", lambda *a, **k: "")
    t = iter(range(0, 1000, 10))
    monkeypatch.setattr(common.time, "monotonic", lambda: next(t))
    monkeypatch.setattr(common.time, "sleep", lambda s: None)
    with pytest.raises(TimeoutError):
        common.start_server("c")


@pytest.mark.parametrize("platform, hw", [("vs", False), ("vpp", False), ("mir", True)])
def test_experiment_topologies_carry_hardware_where_the_platform_needs_it(platform, hw, env,
                                                                          monkeypatch):
    """E2a's fabric and E2b's star must deploy on mir."""
    from mlab import cli
    seen = []
    monkeypatch.setattr(cli, "deploy", lambda topo, p, runtime=None, **kw: seen.append(topo) or {})
    e2_pps.run(platform, None, True)
    assert [t.name for t in seen] == ["fab", "star"]
    assert all((s.hardware is not None) == hw for t in seen for s in t.switches)
