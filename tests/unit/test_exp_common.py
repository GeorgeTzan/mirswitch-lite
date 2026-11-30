import json
from datetime import datetime, timezone
from unittest import mock

import pytest

from mlab.exp import common


@pytest.fixture
def results(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    return tmp_path


def test_run_dir_never_reused(results):
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    d = common.new_run_dir("e2_pps", "vs", now)
    assert d == results / "e2_pps" / "vs" / "20260102T030405Z" and d.is_dir()
    with pytest.raises(FileExistsError):
        common.new_run_dir("e2_pps", "vs", now)


def test_docker_stats_parses():
    out = ('{"Name":"fab-vpp-spine1","CPUPerc":"79.12%","MemUsage":"778.1MiB / 15GiB"}\n'
           '{"Name":"b","CPUPerc":"0.00%","MemUsage":"1.2GiB / 15GiB"}\n')
    with mock.patch("mlab._sh.run", return_value=out):
        st = common.docker_stats(["fab-vpp-spine1", "b"])
    assert st["fab-vpp-spine1"] == {"cpu_pct": 79.12, "mem_mib": 778.1}
    assert st["b"]["mem_mib"] == 1228.8


def test_iperf_failure_recorded_not_zero():
    with mock.patch("mlab._sh.run", return_value="iperf3: error - unable to connect"):
        res = common.iperf3("fab-vs-h1", "192.168.12.10", udp=True, length=64, seconds=1)
    assert "error" in res and "end" not in res


def test_iperf_json_error_and_success_passthrough():
    with mock.patch("mlab._sh.run", return_value='{"error": "unable to connect"}'):
        assert "error" in common.iperf3("c", "1.2.3.4", udp=False, length=None, seconds=1)
    with mock.patch("mlab._sh.run", return_value='{"end": {"x": 1}}') as run:
        res = common.iperf3("c", "1.2.3.4", udp=True, length=64, seconds=2, bitrate="10M")
    assert res == {"end": {"x": 1}}
    argv = run.call_args[0][0]
    assert "-u" in argv and argv[argv.index("-l") + 1] == "64" and "-J" in argv


def test_summary_has_provenance(results):
    d = common.new_run_dir("e2_pps", "vpp", datetime(2026, 1, 2, tzinfo=timezone.utc))
    common.write_summary(d, {"poll_sleep_usec": 0, "pps": 5}, status="ok", quick=False)
    s = json.loads((d / "summary.json").read_text())
    for k in ("exp", "platform", "run_id", "git_rev", "started", "finished"):
        assert k in s
    assert s["complete"] is True and s["exp"] == "e2_pps" and s["platform"] == "vpp"
    assert s["status"] == "ok" and s["quick"] is False
    assert s["poll_sleep_usec"] == 0


def test_free_mib_keys():
    assert {"total", "available"} <= set(common.free_mib())


def test_iperf_shellerror_keeps_stderr_and_timeout():
    from mlab import _sh
    err = _sh.ShellError(["docker"], 1, "", "Error: No such container: fab-vs-h1")
    with mock.patch("mlab._sh.run", side_effect=err) as run:
        res = common.iperf3("fab-vs-h1", "1.2.3.4", udp=False, length=None, seconds=100)
    assert "No such container" in res["stderr"] and "error" in res and "end" not in res
    assert run.call_args.kwargs["timeout"] == 160


def test_iperf_shellerror_stdout_json_error_preferred():
    from mlab import _sh
    err = _sh.ShellError(["docker"], 1, '{"error": "unable to connect"}', "x")
    with mock.patch("mlab._sh.run", side_effect=err):
        res = common.iperf3("c", "1.2.3.4", udp=False, length=None, seconds=1)
    assert res["error"] == "unable to connect"


def test_vpp_idle_helpers():
    from mlab.exp import vpp_idle
    assert vpp_idle.parse_value("unset") is None and vpp_idle.parse_value("100") == 100
    udp = {"end": {"sum": {"packets": 1000, "lost_packets": 100, "seconds": 30.0}}}
    assert vpp_idle.udp_pps(udp) == 30.0
    tcp = {"end": {"sum_received": {"bytes": 125_000_000, "seconds": 10.0}}}
    assert vpp_idle.tcp_mbps(tcp) == 100.0


def test_git_rev_falls_back_to_bare_repo(monkeypatch):
    from unittest import mock
    from mlab.exp import common
    calls = []

    def fake(argv, **kw):
        calls.append(argv)
        if "--git-dir" in argv:
            return mock.Mock(returncode=0, stdout="abc1234\n")
        return mock.Mock(returncode=128, stdout="")

    monkeypatch.setattr(common.subprocess, "run", fake)
    assert common.git_rev() == "abc1234"
    assert calls[1][1] == "--git-dir" and calls[1][-1] == "main"
    monkeypatch.setattr(common.subprocess, "run", lambda a, **k: mock.Mock(returncode=128, stdout=""))
    assert common.git_rev() == "unknown"


def test_vpp_idle_run_leaves_no_dir_on_failure_and_uses_explicit_runtime(tmp_path):
    from unittest import mock
    import pytest
    from mlab.exp import vpp_idle
    final = tmp_path / "100"
    with mock.patch("mlab.exp.vpp_idle.load_topology"), \
            mock.patch("mlab.exp.vpp_idle.cli.deploy", side_effect=RuntimeError("boom")) as dep:
        with pytest.raises(RuntimeError):
            vpp_idle.run("100", final, "t.yml")
        rt = dep.call_args.kwargs["runtime"]
        assert rt.poll_sleep_usec == 100
        assert not final.exists()  # only <final>.partial, which a rerun removes
        with pytest.raises(RuntimeError):  # rerun is not blocked
            vpp_idle.run("100", final, "t.yml")
    final.mkdir()
    with pytest.raises(FileExistsError):
        vpp_idle.run("100", final, "t.yml")


def test_git_dirty_repo_then_bare(monkeypatch):
    from unittest import mock
    from mlab.exp import common
    monkeypatch.setattr(common.subprocess, "run",
                        lambda a, **k: mock.Mock(returncode=0, stdout=" M mlab/cli.py\n"))
    assert common.git_dirty() is True
    monkeypatch.setattr(common.subprocess, "run", lambda a, **k: mock.Mock(returncode=0, stdout=""))
    assert common.git_dirty() is False

    def bare(rc):
        def fake(argv, **kw):
            if "--git-dir" in argv:
                assert argv[-3:] == ["--quiet", "main", "--"]
                return mock.Mock(returncode=rc, stdout="")
            return mock.Mock(returncode=128, stdout="")
        return fake
    for rc, want in ((0, False), (1, True), (128, None)):
        monkeypatch.setattr(common.subprocess, "run", bare(rc))
        assert common.git_dirty() is want
