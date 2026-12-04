import json

import pytest

from mlab.exp import charts


def _write(root, exp, platform, run_id, summary):
    d = root / exp / platform / run_id
    d.mkdir(parents=True)
    if summary is not None:
        (d / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    return d


def _e2_summary(platform, run_id, poll=None, rx=(100.0, 110.0)):
    s = {"exp": "e2_pps", "platform": platform, "run_id": run_id, "complete": True,
         "e2a": [{"length": 64, "trials": [{"rx_pps": rx[0], "lost_pct": 1.0, "cpu_busy_pct": 50.0}]},
                 {"length": 128, "trials": [{"rx_pps": rx[1], "lost_pct": 2.0, "cpu_busy_pct": 50.0}]}],
         "e2b": [{"ports": 2, "pairs": 1, "rx_pps_total": rx[0], "cpu_busy_pct": 40.0,
                  "per_pair": [{"rx_pps": rx[0], "lost_pct": 1.0}]}]}
    if platform == "vpp":
        s["poll_sleep_usec"] = poll
    return s


def test_incomplete_run_is_skipped(tmp_path):
    _write(tmp_path, "e2_pps", "vs", "20260101T000000Z", None)  # no summary.json
    partial = _e2_summary("vs", "20260101T000001Z")
    partial.pop("complete")
    _write(tmp_path, "e2_pps", "vs", "20260101T000001Z", partial)  # no complete: true
    _write(tmp_path, "e2_pps", "vs", "20260101T000003Z", _e2_summary("vs", "20260101T000003Z"))
    _write(tmp_path, "e2_pps", "vpp", "20260101T000002Z", _e2_summary("vpp", "20260101T000002Z", 100))
    runs = charts.load_runs("e2_pps", root=tmp_path)
    assert [r["run_id"] for r in runs] == ["20260101T000002Z", "20260101T000003Z"]  # newest last
    assert [r["run_id"] for r in charts.load_runs("e2_pps", "vs", root=tmp_path)] == ["20260101T000003Z"]


def test_superseded_runs_are_not_charted(tmp_path):
    _write(tmp_path, "e3_scale", "vs", "20260101T000000Z",
           {"platform": "vs", "run_id": "20260101T000000Z", "complete": True, "sizes": []})
    _write(tmp_path, "e3_scale", "vs", "20260101T000001Z",
           {"platform": "vs", "run_id": "20260101T000001Z", "complete": True, "sizes": [],
            "supersedes": "e3_scale/vs/20260101T000000Z"})
    sel = charts.select(charts.load_runs("e3_scale", root=tmp_path))
    assert [r["run_id"] for r in sel] == ["20260101T000001Z"]


def test_chart_labels_name_run(tmp_path):
    _write(tmp_path, "e2_pps", "vs", "20260101T000000Z", _e2_summary("vs", "20260101T000000Z"))
    _write(tmp_path, "e2_pps", "vpp", "20260101T000001Z", _e2_summary("vpp", "20260101T000001Z", None))
    runs = charts.load_runs("e2_pps", root=tmp_path)
    fig = charts.fig_e2a(runs)
    texts = [t.get_text() for ax in fig.axes if ax.get_legend() for t in ax.get_legend().get_texts()]
    assert "vs (20260101T000000Z)" in texts
    assert "vpp (20260101T000001Z, poll-sleep unset)" in texts
    assert "Fig. 8a" in fig._suptitle.get_text()


def _size(size, status, n, total_s=50.0, swap=0):
    return {"size": size, "status": status, "n_switches": n,
            "deploy": {"links_s": 0.5, "nodes_s": total_s - 0.5, "ready_s": total_s - 3, "total_s": total_s},
            "idle_mean": {"cpu_pct": 1.0, "mem_mib": 235.0},
            "load_mean_path": {"cpu_pct": 70.0, "mem_mib": 235.0},
            "host_used_mib": {"idle_median_delta": 300 * n},
            "swap_growth_mib": swap,
            "flow": {"lost_pct": 0.0, "rx_pps": 19530.0}}


def test_e3_and_e8_label_stopped_sizes(tmp_path):
    sizes = [_size([2, 2], "ok", 4), _size([4, 6], "swap_pressure", 10, 182.0, 1068),
             {"size": [4, 8], "status": "refused_ram", "need_mb": 9, "have_mb": 1}]
    _write(tmp_path, "e3_scale", "vpp", "20260101T000000Z",
           {"platform": "vpp", "run_id": "20260101T000000Z", "complete": True,
            "poll_sleep_usec": 100, "sizes": sizes})
    runs = charts.load_runs("e3_scale", root=tmp_path)
    for fig in (charts.fig_e3(runs), charts.fig_e8(runs)):
        texts = [t.get_text() for ax in fig.axes for t in ax.texts]
        assert any("stopped: swap" in t for t in texts), texts
        assert any("stopped: RAM" in t for t in texts), texts
    # the swap size is plotted, not filtered out: E8 uses links_s + nodes_s (= total_s)
    fig = charts.fig_e8(runs)
    ys = [y for line in fig.axes[0].get_lines() for y in line.get_ydata()]
    assert 182.0 in [round(y, 1) for y in ys]


def _e2_with_failures(run_id):
    s = _e2_summary("vpp", run_id, 100)
    s["e2a"][0]["trials"].append({"error": "iperf3 failed (rc=1)", "cpu_busy_pct": 50.0})  # 1/2 ok
    s["e2a"].append({"length": 256, "trials": [{"error": "unable to connect", "cpu_busy_pct": None}]})
    s["e2b"] = [s["e2b"][0],
                {"ports": 4, "pairs": 2, "n_ok": 1, "rx_pps_total": None, "cpu_busy_pct": 50.0,
                 "per_pair": [{"rx_pps": 90.0, "lost_pct": 3.0}, {"error": "iperf3 failed (rc=1)"}]},
                {"ports": 8, "pairs": 4, "n_ok": 0, "rx_pps_total": None,
                 "error": "TimeoutError: no ping"}]
    s["status"] = "partial"
    return s


def test_e2_charts_tolerate_error_trials(tmp_path):
    """Recorded iperf3 failures and None totals are drawn as marked gaps, not a crash."""
    _write(tmp_path, "e2_pps", "vpp", "20260101T000000Z", _e2_with_failures("20260101T000000Z"))
    runs = charts.load_runs("e2_pps", root=tmp_path)
    assert len(runs) == 1  # partial runs are charted
    a = charts.fig_e2a(runs)
    texts = [t.get_text() for ax in a.axes for t in ax.texts]
    assert "1/2 ok" in texts and "0/1 ok" in texts
    b = charts.fig_e2b(runs)
    texts = [t.get_text() for ax in b.axes for t in ax.texts]
    assert "1/2 pairs ok" in texts and "0/4 pairs ok" in texts and "1/2 ok" in texts
    # the aggregate line has gaps (NaN) where the total is None, and keeps the good point
    ys = list(b.axes[0].get_lines()[0].get_ydata())
    assert ys[0] == pytest.approx(0.1) and all(y != y for y in ys[1:])
    charts.e2a(runs, tmp_path / "fig")
    charts.e2b(runs, tmp_path / "fig")


def test_platform_colours_match_e5_e7():
    """vs grey, vpp blue, mir orange, the same in the baseline charts as in E5/E7."""
    from mirswitch.exp import e5_paths
    from mlab.exp import charts
    for plat, poll in (("vs", None), ("vpp", 100), ("mir", 100)):
        run = {"platform": plat, **({} if poll is None else {"poll_sleep_usec": poll})}
        assert charts._color(run, 0) == e5_paths.COLORS[plat]


def test_pick_names_runs_and_refuses_unknown():
    runs = [{"platform": "vpp", "run_id": "A"}, {"platform": "mir", "run_id": "B"},
            {"platform": "vpp", "run_id": "C"}]
    assert charts.pick(runs, ["vpp/A", "mir/B/"]) == runs[:2]
    with pytest.raises(SystemExit, match="vs/Z"):
        charts.pick(runs, ["vpp/A", "vs/Z"])
