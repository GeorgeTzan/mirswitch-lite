"""Every summary has a top-level status and a quick flag;
charts and "supersedes" ignore quick runs and status "error" runs."""
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from mlab import cli
from mlab.exp import charts, common, e2_pps, e3_scale, e6_bfd, vpp_txoff


def _write(root, exp, platform, run_id, **summary):
    d = root / exp / platform / run_id
    d.mkdir(parents=True)
    s = {"platform": platform, "run_id": run_id, "complete": True, **summary}
    (d / "summary.json").write_text(json.dumps(s), encoding="utf-8")
    return d


# ---------------------------------------------------------------- write_summary / run_status
def test_write_summary_records_status_and_quick(tmp_path):
    d = tmp_path / "e2_pps" / "vs" / "20260101T000000Z"
    d.mkdir(parents=True)
    with mock.patch.object(common, "git_rev", return_value="abc"):
        common.write_summary(d, {"x": 1, "status": "ignored", "quick": "ignored"},
                             status="partial", quick=True)
    s = json.loads((d / "summary.json").read_text())
    assert s["status"] == "partial" and s["quick"] is True and s["complete"] is True


def test_write_summary_rejects_unknown_status(tmp_path):
    with pytest.raises(ValueError):
        common.write_summary(tmp_path, {}, status="bfd_not_up", quick=False)
    with pytest.raises(TypeError):  # status and quick are required
        common.write_summary(tmp_path, {})  # type: ignore[call-arg]


def test_run_status_missing_reads_ok_and_legacy_values_map():
    assert common.run_status({}) == "ok"  # pre-contract summaries (R16)
    assert common.run_status({"status": "partial"}) == "partial"
    assert common.run_status({"status": "tcp_not_carried"}) == "ok"  # committed vpp-txoff/vs
    assert common.run_status({"status": "bfd_not_up"}) == "error"
    assert common.run_status({"status": "something new"}) == "error"


# ---------------------------------------------------------------- load_runs / select
def test_load_runs_skips_quick_and_error_runs_and_says_so(tmp_path):
    _write(tmp_path, "e6_bfd", "vpp", "20260101T000000Z")  # pre-contract, no status: ok
    _write(tmp_path, "e6_bfd", "vpp", "20260101T000001Z", status="error", error="bfd_not_up")
    _write(tmp_path, "e6_bfd", "vpp", "20260101T000002Z", status="ok", quick=True)
    _write(tmp_path, "e6_bfd", "vpp", "20260101T000003Z", status="bfd_not_up")  # legacy failure
    skipped = []
    runs = charts.load_runs("e6_bfd", root=tmp_path, skipped=skipped)
    assert [r["run_id"] for r in runs] == ["20260101T000000Z"]
    assert sorted(why for _, why in skipped) == ["quick", "status error", "status error"]
    # a newer failed run must not replace the good one in the figure
    assert [r["run_id"] for r in charts.select(runs)] == ["20260101T000000Z"]
    every = charts.load_runs("e6_bfd", root=tmp_path, include_quick=True, include_errors=True)
    assert len(every) == 4


def test_quick_run_supersedes_is_ignored(tmp_path):
    """A quick run's "supersedes" must not hide the full run, even if one was written."""
    _write(tmp_path, "e3_scale", "vpp", "20260101T000000Z", poll_sleep_usec=100, sizes=[])
    _write(tmp_path, "e3_scale", "vpp", "20260101T000001Z", poll_sleep_usec=100, sizes=[],
           quick=True, supersedes="e3_scale/vpp/20260101T000000Z")
    sel = charts.select(charts.load_runs("e3_scale", root=tmp_path))
    assert [r["run_id"] for r in sel] == ["20260101T000000Z"]


def test_charts_main_lists_skipped_runs(tmp_path, capsys):
    _write(tmp_path, "e6_bfd", "vs", "20260101T000001Z", status="error", error="x")
    assert charts.main(["--root", str(tmp_path), "--out", str(tmp_path / "fig")]) == 0
    err = capsys.readouterr().err
    assert "charts: skipped" in err and "20260101T000001Z" in err and "(status error)" in err


# ---------------------------------------------------------------- E3 supersedes / status
def test_superseded_run_same_series_full_non_error_only(tmp_path):
    _write(tmp_path, "e3_scale", "vpp", "20260101T000000Z", poll_sleep_usec=100)
    _write(tmp_path, "e3_scale", "vpp", "20260101T000001Z", poll_sleep_usec=None)  # other series
    _write(tmp_path, "e3_scale", "vpp", "20260101T000002Z", poll_sleep_usec=100, quick=True)
    _write(tmp_path, "e3_scale", "vpp", "20260101T000003Z", poll_sleep_usec=100, status="error")
    (tmp_path / "e3_scale" / "vpp" / "20260101T000004Z").mkdir()  # incomplete
    with mock.patch.object(common, "RESULTS", tmp_path):
        assert e3_scale.superseded_run("vpp", {"poll_sleep_usec": 100}) == "e3_scale/vpp/20260101T000000Z"
        assert e3_scale.superseded_run("vpp", {"poll_sleep_usec": None}) == "e3_scale/vpp/20260101T000001Z"
        assert e3_scale.superseded_run("vpp", {"poll_sleep_usec": 10}) is None
        assert e3_scale.superseded_run("vs", {}) is None


@pytest.fixture
def e3_env(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    monkeypatch.setattr(common, "git_rev", lambda: "abc")
    monkeypatch.setattr(common, "require_clean_lab", lambda: None)
    results = {}
    monkeypatch.setattr(e3_scale, "_size",
                        lambda topo_dir, platform, size, quick, poll, out:
                        results.get(tuple(size), {"size": list(size), "status": "ok"}))
    return SimpleNamespace(root=tmp_path, results=results)


def test_e3_quick_run_never_supersedes(e3_env):
    _write(e3_env.root, "e3_scale", "vs", "20200101T000000Z")
    out = e3_scale.run("vs", None, True)
    s = json.loads((out / "summary.json").read_text())
    assert s["quick"] is True and "supersedes" not in s and s["status"] == "ok"


def test_e3_full_run_supersedes_previous_full_run(e3_env):
    _write(e3_env.root, "e3_scale", "vs", "20200101T000000Z")
    _write(e3_env.root, "e3_scale", "vs", "20200101T000001Z", quick=True)
    out = e3_scale.run("vs", None, False)
    s = json.loads((out / "summary.json").read_text())
    assert s["supersedes"] == "e3_scale/vs/20200101T000000Z" and s["quick"] is False


def test_e3_error_run_supersedes_nothing(e3_env):
    _write(e3_env.root, "e3_scale", "vs", "20200101T000000Z")
    for size in e3_scale.SIZES:  # nothing measured
        e3_env.results[size] = {"size": list(size), "status": "error", "error": "x"}
    out = e3_scale.run("vs", None, False)
    s = json.loads((out / "summary.json").read_text())
    assert s["status"] == "error" and "supersedes" not in s


def test_e3_summary_status():
    ok, err = {"status": "ok"}, {"status": "error"}
    assert e3_scale.summary_status([ok, {"status": "swap_pressure"}]) == "ok"
    assert e3_scale.summary_status([ok, {"status": "refused_ram"}]) == "ok"
    assert e3_scale.summary_status([ok, err]) == "partial"
    assert e3_scale.summary_status([err]) == "error"
    assert e3_scale.summary_status([{"status": "refused_ram"}]) == "error"


# ---------------------------------------------------------------- E2 partial (M-2), E6, txoff
def test_e2_failed_e2b_size_keeps_e2a_and_is_partial(tmp_path, monkeypatch):
    good = {"end": {"sum_received": {"packets": 10, "lost_packets": 0, "seconds": 1.0}}}
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    monkeypatch.setattr(common, "require_clean_lab", lambda: None)
    monkeypatch.setattr(common, "git_rev", lambda: "abc")
    monkeypatch.setattr(e2_pps.time, "sleep", lambda s: None)
    monkeypatch.setattr(e2_pps, "_cpu", lambda: [0] * 8)
    monkeypatch.setattr(e2_pps, "docker", lambda *a, **k: "")
    monkeypatch.setattr(common, "start_server", lambda s: None)
    monkeypatch.setattr(common, "iperf3", lambda *a, **k: good)
    monkeypatch.setattr(cli, "destroy", lambda t, p=None: None)
    monkeypatch.setattr(cli, "deploy", lambda topo, p, runtime=None, **kw: {})

    def ping(src, ip, timeout=300):
        if "-s1" in src:
            raise TimeoutError("no ping")
        return 0.0
    monkeypatch.setattr(common, "wait_ping", ping)
    out = e2_pps.run("vs", None, True)
    s = json.loads((out / "summary.json").read_text())
    assert s["status"] == "partial" and s["e2a"][0]["trials"][0]["rx_pps"] == 10.0
    assert s["e2b"] == [{"ports": 2, "pairs": 1, "n_ok": 0, "rx_pps_total": None,
                         "error": "TimeoutError: no ping"}]


def test_e6_failure_is_status_error_with_quick(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    monkeypatch.setattr(common, "require_clean_lab", lambda: None)
    monkeypatch.setattr(common, "git_rev", lambda: "abc")
    monkeypatch.setattr(e6_bfd, "_measure", mock.Mock(side_effect=SystemExit("not enough RAM: x")))
    s = json.loads((e6_bfd.run("vs", None, True) / "summary.json").read_text())
    assert s["status"] == "error" and s["quick"] is True and "not enough RAM" in s["error"]


def test_txoff_deploy_failure_is_recorded_as_error(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    monkeypatch.setattr(common, "require_clean_lab", lambda: None)
    monkeypatch.setattr(common, "git_rev", lambda: "abc")
    monkeypatch.setattr(cli, "deploy", mock.Mock(side_effect=RuntimeError("boom")))
    destroyed = []
    monkeypatch.setattr(cli, "destroy", lambda t, p=None: destroyed.append(t.name))
    s = json.loads((vpp_txoff.run("vs", None, False) / "summary.json").read_text())
    assert s["status"] == "error" and s["error"] == "RuntimeError: boom" and s["result"] is None
    assert destroyed == ["fab"] and s["quick"] is False


def test_cli_exp_exit_code_follows_status(monkeypatch, tmp_path, capsys):
    d = tmp_path / "run"
    d.mkdir()

    class Mod:
        @staticmethod
        def run(platform, topo_path, quick, **kw):
            (d / "summary.json").write_text(json.dumps({"status": status, "error": "why"}))
            return d

    monkeypatch.setattr("mlab.exp.REGISTRY", {"demo": Mod})
    status = "error"
    assert cli.main(["exp", "demo", "--platform", "vs"]) == 1
    assert "run failed: why" in capsys.readouterr().err
    status = "partial"
    assert cli.main(["exp", "demo", "--platform", "vs"]) == 0
    status = "ok"
    assert cli.main(["exp", "demo", "--platform", "vs"]) == 0
