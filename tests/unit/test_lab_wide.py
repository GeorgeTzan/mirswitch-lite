"""Containers carry mlab labels; `mlab destroy --all` and a
topology-less `mlab status` work by label; experiments refuse to start on a dirty lab;
`python -m mlab.exp` and --out."""
import json
import runpy
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from mlab import cli
from mlab.configgen import config_db
from mlab.exp import common
from mlab.runtime import vpp, vs
from mlab.topo import load_topology

ROOT = Path(__file__).resolve().parents[2]
TOPO = str(ROOT / "lab" / "topo" / "fabric.yml")


def _recorder(ps_out="", links=()):
    calls = []

    def fake(argv, check=True, **kw):
        if argv and argv[0] == "sudo":
            argv = argv[1:]
        calls.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            return ps_out
        if argv[:3] == ["ip", "-o", "link"]:
            return "".join(f"{i}: {n}@if3: <BROADCAST>\n" for i, n in enumerate(links, 2))
        if argv[:2] == ["docker", "inspect"] and "{{.State.Pid}}" in argv:
            return "4242\n"
        if "sonic-db-cli" in argv:
            return "1\n"
        return ""
    return calls, fake


def _labels(argv):
    return {argv[i + 1] for i, a in enumerate(argv) if a == "--label"}


@pytest.mark.parametrize("rt", [vs.VsRuntime("fab"), vpp.VppRuntime("fab", 100)])
def test_switch_containers_are_labelled(rt):
    topo = load_topology(TOPO)
    sw = next(s for s in topo.switches if s.name == "leaf1")
    calls, fake = _recorder()
    with mock.patch("mlab._sh.run", side_effect=fake), mock.patch("mlab.runtime.base.time.sleep"):
        rt.start_switch(sw, ["fab00b", "fab02b", "fab04a"], config_db(topo, "leaf1", rt.platform))
    run = next(c for c in calls if c[:3] == ["docker", "run", "-d"])
    assert _labels(run) == {"mlab.topo=fab", f"mlab.platform={rt.platform}", "mlab.role=switch"}
    assert run.index("--label") < run.index(rt.image)  # options, not entrypoint arguments


def test_host_containers_are_labelled():
    calls, fake = _recorder()
    with mock.patch("mlab._sh.run", side_effect=fake), mock.patch("mlab._sh.priv", side_effect=list), \
            mock.patch("mlab.runtime.base.time.sleep"), mock.patch("mlab.cli._available_mb", return_value=10 ** 6):
        cli.deploy(load_topology(TOPO), "vs")
    runs = [c for c in calls if c[:3] == ["docker", "run", "-d"] and "mlab-host" in c]
    assert len(runs) == 2
    assert all(_labels(r) == {"mlab.topo=fab", "mlab.platform=vs", "mlab.role=host"} for r in runs)


PS = ("e3-vpp-spine3\trunning\tfab\tvpp\tswitch\n"
      "fab-vpp-h7\texited\tfab\tvpp\thost\n"
      "star-vs-leaf1\trunning\tstar\tvs\tswitch\n")


def test_labelled_containers_parses_docker_ps():
    calls, fake = _recorder(PS)
    with mock.patch("mlab._sh.run", side_effect=fake):
        rows = cli.labelled_containers()
    ps = calls[0]
    assert ps[:5] == ["docker", "ps", "-a", "--filter", "label=mlab.topo"]
    assert '{{.Label "mlab.platform"}}' in ps[-1]
    assert rows[1] == {"name": "fab-vpp-h7", "state": "exited", "topo": "fab", "platform": "vpp",
                       "role": "host"}


def test_destroy_all_removes_labelled_containers_and_known_veths(capsys):
    links = ("fab07a", "fab07b", "sta00a", "fbb01a", "eth0", "docker0", "fabric0")
    calls, fake = _recorder(PS, links)
    with mock.patch("mlab._sh.run", side_effect=fake), mock.patch("mlab._sh.priv", side_effect=list):
        assert cli.main(["destroy", "--all"]) == 0
    rm = [c[3] for c in calls if c[:3] == ["docker", "rm", "-f"]]
    assert rm == ["e3-vpp-spine3", "fab-vpp-h7", "star-vs-leaf1"]
    deleted = {c[3] for c in calls if c[:3] == ["ip", "link", "del"]}
    assert deleted == {"fab07a", "fab07b", "sta00a", "fbb01a"}  # fbb: lab/topo/fabric-b.yml
    err = capsys.readouterr().err
    assert "e3-vpp-spine3" in err and "sta00a" in err


def test_destroy_needs_topo_or_all(capsys):
    with pytest.raises(SystemExit):
        cli.main(["destroy"])
    with pytest.raises(SystemExit):
        cli.main(["destroy", "--all", "--topo", TOPO])


def test_status_without_topo_lists_everything(capsys):
    calls, fake = _recorder(PS, ("fab07a",))
    with mock.patch("mlab._sh.run", side_effect=fake):
        assert cli.main(["status"]) == 0
        out = capsys.readouterr().out
        assert "switch e3-vpp-spine3: running (topo fab, platform vpp)" in out
        assert "host fab-vpp-h7: exited" in out and "veth fab07a" in out
        assert cli.main(["status", "--json", "--platform", "vs"]) == 0
        st = json.loads(capsys.readouterr().out)
    assert [c["name"] for c in st["containers"]] == ["star-vs-leaf1"] and st["veths"] == ["fab07a"]
    calls, fake = _recorder("", ())
    with mock.patch("mlab._sh.run", side_effect=fake):
        assert cli.main(["status"]) == 0
    assert capsys.readouterr().out.strip() == "nothing deployed"


def test_experiment_refuses_dirty_lab(tmp_path, monkeypatch, capsys):
    from mlab.exp import e2_pps
    calls, fake = _recorder(PS)
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    with mock.patch("mlab._sh.run", side_effect=fake):
        with pytest.raises(cli.LabNotClean, match="3 mlab container"):
            e2_pps.run("vs", None, True)
        assert cli.main(["exp", "e3_scale", "--platform", "vs", "--quick"]) == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "mlab destroy --all" in err[0]
    assert not any(tmp_path.iterdir())  # no run dir was created
    assert not any(c[:3] == ["docker", "run", "-d"] for c in calls)


def test_python_m_mlab_exp_dispatches_to_registry(monkeypatch, tmp_path, capsys):
    seen = []

    class Mod:
        @staticmethod
        def run(platform, topo_path, quick, **kw):
            seen.append((platform, quick, kw))
            return tmp_path

    monkeypatch.setattr("mlab.exp.REGISTRY", {"e2_pps": Mod})
    monkeypatch.setattr(sys, "argv", ["mlab.exp", "e2_pps", "--platform", "vpp", "--quick",
                                      "--out", str(tmp_path / "final")])
    with pytest.raises(SystemExit) as e:
        runpy.run_module("mlab.exp", run_name="__main__")
    assert e.value.code == 0
    assert seen == [("vpp", True, {"results_root": tmp_path / "final"})]
    assert capsys.readouterr().out.strip() == str(tmp_path)


def test_python_m_mlab_exp_real_entry_point():
    p = subprocess.run([sys.executable, "-m", "mlab.exp", "nope", "--platform", "vs"],
                       cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert p.returncode == 2 and "unknown experiment 'nope'" in p.stderr
    assert "e2_pps" in p.stderr and "e3_scale" in p.stderr


def test_out_sets_the_results_root(tmp_path, monkeypatch):
    from mlab.exp import e2_pps
    good = {"end": {"sum_received": {"packets": 10, "lost_packets": 0, "seconds": 1.0}}}
    monkeypatch.setattr(common, "require_clean_lab", lambda: None)
    monkeypatch.setattr(common, "git_rev", lambda: "abc")
    monkeypatch.setattr(e2_pps.time, "sleep", lambda s: None)
    monkeypatch.setattr(e2_pps, "_cpu", lambda: [0] * 8)
    monkeypatch.setattr(e2_pps, "docker", lambda *a, **k: "")
    monkeypatch.setattr(common, "start_server", lambda s: None)
    monkeypatch.setattr(common, "wait_ping", lambda *a, **k: 0.0)
    monkeypatch.setattr(common, "iperf3", lambda *a, **k: good)
    monkeypatch.setattr(cli, "deploy", lambda topo, p, runtime=None, **kw: {})
    monkeypatch.setattr(cli, "destroy", lambda t, p=None: None)
    assert cli.main(["exp", "e2_pps", "--platform", "vs", "--quick", "--out", str(tmp_path / "f")]) == 0
    (run,) = (tmp_path / "f" / "e2_pps" / "vs").iterdir()
    assert (run / "summary.json").is_file()
