"""One rule decides the runtime and poll-sleep for a platform (common.runtime_for), backed
by the runtime class's `vpp_based` attribute, so mir (a VppRuntime subclass) needs no
name checks anywhere."""
import json

import pytest

from mlab import cli, runtime
from mlab.exp import common
from mlab.runtime import vpp
from mlab.runtime.vpp import VppRuntime
from mlab.runtime.vs import VsRuntime


class FakeMir(VppRuntime):
    """Stands in for MirRuntime: VPP-based by inheritance, nothing else declared."""
    platform = "mir"


class FakeOther:
    """A platform that is not VPP-based."""
    platform = "other"
    vpp_based = False
    mem_estimate_mb = 1
    image = "x"

    def __init__(self, topo_name="fab"):
        self.topo_name = topo_name


@pytest.fixture
def mir(monkeypatch):
    monkeypatch.setitem(runtime.RUNTIMES, "mir", FakeMir)
    monkeypatch.setitem(runtime.RUNTIMES, "other", FakeOther)


def test_runtime_for_vs():
    rt = common.runtime_for("vs", "fab")
    assert isinstance(rt, VsRuntime) and rt.topo_name == "fab"
    assert common.poll_sleep_for("vs") is None and common.poll_sleep_for("vs", 50) is None
    assert common.platform_fields("vs", 50) == {}
    assert not runtime.is_vpp_based("vs")


def test_runtime_for_vpp_default_explicit_and_unset(monkeypatch):
    monkeypatch.setattr(vpp, "DEFAULT_POLL_SLEEP_USEC", 100)
    assert common.runtime_for("vpp", "fab").poll_sleep_usec == 100
    assert common.runtime_for("vpp", "fab", 50).poll_sleep_usec == 50
    assert common.runtime_for("vpp", "fab", None).poll_sleep_usec is None  # stock VPP
    assert common.poll_sleep_for("vpp") == 100 and common.poll_sleep_for("vpp", None) is None
    assert common.platform_fields("vpp", None) == {"poll_sleep_usec": None}
    assert common.platform_fields("vpp", common.DEFAULT_POLL) == {"poll_sleep_usec": 100}
    assert runtime.is_vpp_based("vpp")


def test_runtime_for_fake_vpp_based_platform(mir, monkeypatch):
    monkeypatch.setattr(vpp, "DEFAULT_POLL_SLEEP_USEC", 100)
    assert runtime.is_vpp_based("mir")  # inherited, not a name check
    rt = common.runtime_for("mir", "fab")
    assert isinstance(rt, FakeMir) and rt.poll_sleep_usec == 100
    assert common.runtime_for("mir", "fab", 7).poll_sleep_usec == 7
    assert common.platform_fields("mir", 7) == {"poll_sleep_usec": 7}
    assert common.poll_sleep_for("other", 7) is None
    assert isinstance(common.runtime_for("other", "fab", 7), FakeOther)


def test_unknown_platform_raises():
    with pytest.raises(ValueError, match="unknown platform"):
        common.runtime_for("nope")


def test_cli_passes_poll_sleep_to_any_vpp_based_platform(mir, monkeypatch, tmp_path, capsys):
    seen = []

    class Mod:
        @staticmethod
        def run(platform, topo_path, quick, **kw):
            seen.append((platform, kw))
            return tmp_path

    monkeypatch.setattr("mlab.exp.REGISTRY", {"demo": Mod})
    assert cli.main(["exp", "demo", "--platform", "mir", "--vpp-poll-sleep", "50"]) == 0
    assert seen == [("mir", {"poll_sleep_usec": 50})]
    assert "ignored" not in capsys.readouterr().err
    assert cli.main(["exp", "demo", "--platform", "other", "--vpp-poll-sleep", "50"]) == 0
    assert seen[-1] == ("other", {})
    assert "ignored on other (not VPP-based)" in capsys.readouterr().err


def test_cli_host_tx_offload_on_experiment_without_it_is_one_line(monkeypatch, tmp_path, capsys):
    class Mod:
        @staticmethod
        def run(platform, topo_path, quick, poll_sleep_usec=None):
            return tmp_path

    monkeypatch.setattr("mlab.exp.REGISTRY", {"demo": Mod})
    assert cli.main(["exp", "demo", "--platform", "vs", "--host-tx-offload"]) == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert err == ["mlab: --host-tx-offload is not an option of demo"]


def test_e2_on_vpp_based_platform_records_poll_sleep(mir, monkeypatch, tmp_path):
    from mlab.exp import e2_pps
    good = {"end": {"sum_received": {"packets": 10, "lost_packets": 0, "seconds": 1.0}}}
    rts = []
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    monkeypatch.setattr(common, "require_clean_lab", lambda: None)
    monkeypatch.setattr(e2_pps.time, "sleep", lambda s: None)
    monkeypatch.setattr(e2_pps, "_cpu", lambda: [0] * 8)
    monkeypatch.setattr(e2_pps, "docker", lambda *a, **k: "")
    monkeypatch.setattr(common, "start_server", lambda s: None)
    monkeypatch.setattr(common, "wait_ping", lambda *a, **k: 0.0)
    monkeypatch.setattr(common, "iperf3", lambda *a, **k: good)
    monkeypatch.setattr(common, "git_rev", lambda: "abc")
    monkeypatch.setattr(cli, "deploy", lambda topo, p, runtime=None, **kw: rts.append(runtime) or {})
    monkeypatch.setattr(cli, "destroy", lambda t, p=None: None)
    out = e2_pps.run("mir", None, True, poll_sleep_usec=100)
    s = json.loads((out / "summary.json").read_text())
    assert s["poll_sleep_usec"] == 100
    assert all(isinstance(r, FakeMir) and r.poll_sleep_usec == 100 for r in rts)


def test_chart_series_and_label_follow_recorded_poll_sleep():
    from mlab.exp import charts
    mir = {"platform": "mir", "run_id": "r1", "poll_sleep_usec": 100}
    assert charts.series_key(mir) == ("mir", 100)
    assert charts.label(mir) == "mir (r1, poll-sleep 100)"
    vs = {"platform": "vs", "run_id": "r0"}
    assert charts.series_key(vs) == ("vs", None) and charts.label(vs) == "vs (r0)"
    assert charts.label({"platform": "vpp", "run_id": "r2", "poll_sleep_usec": None}) == \
        "vpp (r2, poll-sleep unset)"


def test_no_platform_name_checks_left_in_experiments():
    """The rule lives in runtime_for/is_vpp_based only."""
    from pathlib import Path
    root = Path(common.__file__).resolve().parents[1]
    files = [*root.joinpath("exp").glob("*.py"), root / "cli.py", root / "configgen.py"]
    bad = [f"{f.name}:{i}" for f in files if f.name != "vpp_idle.py"
           for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1)
           if '== "vpp"' in line or '!= "vpp"' in line or "== 'vpp'" in line]
    assert bad == []
