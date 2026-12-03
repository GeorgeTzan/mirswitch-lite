"""Quick runs of the baseline experiments on a real platform (lab VM):
    .venv/bin/pytest -m integration tests/integration/test_experiments.py --platform vs -v
"""
from __future__ import annotations

import json
import shutil

import pytest

from mlab import cli
from mirswitch.exp import e1_features, e5_paths, e7_util
from mlab.exp import common, e2_pps, e3_scale, e4_ged, e6_bfd

pytestmark = pytest.mark.integration


def test_e1_quick(request, tmp_path, monkeypatch):
    """Quick E1: the fabric rows run (the VLAN row is skipped). Every platform must pass BGP,
    BFD and IPv4/IPv6; mir must also pass the platform rows (summary, syseeprom, SFP,
    fan/PSU, breakout)."""
    platform = request.config.getoption("--platform")
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    out = e1_features.run(platform, None, True)
    s = json.loads((out / "summary.json").read_text())
    assert s["complete"] and s["platform"] == platform and s["quick"] is True
    assert s["status"] == "ok", s.get("error")
    rows = {r["name"]: r for r in s["features"]}
    assert set(rows) == {f.name for f in e1_features.FEATURES}
    assert rows["VLAN/VLANIF"]["pass"] is None and rows["Warm reboot"]["pass"] is None
    for n in ("BGP", "BFD", "IPv4/IPv6"):
        assert rows[n]["pass"] is True, rows[n]["evidence"]
    if platform == "mir":
        for n in ("Platform-specific commands", "Syseeprom", "SFP utilities", "Fan/PSU status",
                  "Port breakout"):
            assert rows[n]["pass"] is True, rows[n]["evidence"]
    assert (out / "raw.txt").stat().st_size > 0
    assert cli.labelled_containers() == []
    shutil.rmtree(out)


def test_e5_quick(request, tmp_path, monkeypatch):
    platform = request.config.getoption("--platform")
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    out = e5_paths.run(platform, None, True)
    s = json.loads((out / "summary.json").read_text())
    assert s["complete"] and s["platform"] == platform and s["quick"] is True
    assert s["status"] == "ok", s.get("error")
    assert s["n"] == 10 and s["unattributed"] == 0
    assert s["idle_delta_max"] < e5_paths.THRESHOLD // 10
    assert s["hash_platform"] == "x86_64-mirlab_alpha32-r0"
    assert sorted(s["members"]) == ["10.0.0.0", "10.0.0.4"]
    flows = json.loads((out / "flows.json").read_text())
    assert len(flows) == 10 and all(max(f["delta"].values()) >= e5_paths.THRESHOLD for f in flows)
    if platform == "mir":
        assert s["rate"] == 1.0 and s["consistent"] == 10
    assert cli.labelled_containers() == []
    shutil.rmtree(out)


def test_e7_quick(request, tmp_path, monkeypatch):
    platform = request.config.getoption("--platform")
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    out = e7_util.run(platform, None, True)
    s = json.loads((out / "summary.json").read_text())
    assert s["complete"] and s["platform"] == platform and s["quick"] is True
    assert s["status"] == "ok", s.get("error")
    assert s["flows_per_direction"] == e7_util.QUICK_F
    assert sorted(s["links"]) == ["leaf1-spine1", "leaf1-spine2", "leaf2-spine1", "leaf2-spine2"]
    for part in (s, *s["directions"].values()):
        assert sum(v["meas"] for v in part["links"].values()) == pytest.approx(100, abs=0.01)
        assert sum(v["pred"] for v in part["links"].values()) == pytest.approx(100, abs=0.01)
    assert set(s["hash_platforms"].values()) == {"x86_64-mirlab_alpha32-r0"}
    assert len(json.loads((out / "flows.json").read_text())) == 2 * e7_util.QUICK_F
    if platform == "mir":
        assert s["std_dev_pp"] < 1.0
    assert cli.labelled_containers() == []
    shutil.rmtree(out)


def test_e2_quick(request, tmp_path, monkeypatch):
    platform = request.config.getoption("--platform")
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    out = e2_pps.run(platform, None, True)
    s = json.loads((out / "summary.json").read_text())
    assert s["complete"] and s["platform"] == platform
    assert s["status"] == "ok" and s["quick"] is True
    assert len(s["e2a"]) == 1
    trial = s["e2a"][0]["trials"][0]
    assert "error" not in trial and trial["rx_pps"] > 0
    assert s["e2b"][0]["ports"] == 2 and s["e2b"][0]["rx_pps_total"] > 0
    assert cli.existing_containers(cli.load_topology(e2_pps.TOPO)) == []
    assert cli.labelled_containers() == []
    shutil.rmtree(out)


def test_e3_quick(request, tmp_path, monkeypatch):
    platform = request.config.getoption("--platform")
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    out = e3_scale.run(platform, None, True)
    s = json.loads((out / "summary.json").read_text())
    assert s["complete"] and s["platform"] == platform
    assert s["status"] == "ok" and s["quick"] is True and "supersedes" not in s
    (r,) = s["sizes"]
    assert r["status"] == "ok" and r["size"] == [2, 2] and r["n_switches"] == 4
    assert r["bgp_timeout"] is False and r["bgp_up_s"] is not None
    d = r["deploy"]
    assert abs(d["total_s"] - (d["links_s"] + d["nodes_s"])) < 1e-6
    assert len(r["idle_stats"]) == 3 and r["idle_mean"]["mem_mib"] > 0
    assert "error" not in r["flow"] and r["flow"]["rx_pps"] > 0
    assert r["load_stats"] and (out / "size-2x2.json").exists()
    assert r["host_used_mib"]["idle_median"] > 0 and "swap_growth_mib" in r
    assert len(r["host"]["idle"]) == 3 and "load" in r["host"]
    assert r["load_mean_path"]["spine_basis"] == "busiest_spine_cpu"
    assert cli.existing_containers(cli.load_topology(str(out / "fab-2x2.yml"))) == []
    assert cli.labelled_containers() == []
    shutil.rmtree(out)


def test_e6_quick(request, tmp_path, monkeypatch):
    platform = request.config.getoption("--platform")
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    out = e6_bfd.run(platform, None, True)
    s = json.loads((out / "summary.json").read_text())
    assert s["complete"] and s["platform"] == platform
    assert s["status"] == "ok", s.get("error") or s.get("bfd_not_up")
    assert s["quick"] is True
    assert s["bfd"] == {"interval_ms": 100, "multiplier": 3, "path": "frr_fragment"}
    assert s["bfd_up_s"] is not None and "bfd_s" in s["deploy"]
    idle = s["phases"]["idle"]
    assert idle["seconds"] == 30 and min(idle["n_samples"].values()) >= 20
    assert idle["counter_events"] is not None and s["phases"]["load"] is None
    (t,) = s["failover"]["trials"]
    assert t["detection_ms"] is not None and 0 < t["detection_ms"] < 2000
    assert t["reroute_status"] == "recovered" and t["reroute_gap_ms"] is not None
    assert t["poll_period_ms"] < 100
    assert t["bfd_up_again_s"] is not None and t["bgp_up_again_s"] is not None
    assert s["failover"]["detection_ms"]["n"] == 1
    for f in ("phase-a-idle.json", "trial-01.json"):
        assert (out / f).exists()
    if platform == "vpp":
        assert s["poll_sleep_usec"] == 100 and s["bfd_offload"]["vpp_bfd_sessions"] is not None
    assert cli.existing_containers(cli.load_topology(e6_bfd.TOPO)) == []
    assert cli.labelled_containers() == []
    shutil.rmtree(out)


def test_e4_quick(request, tmp_path, monkeypatch):
    platform = request.config.getoption("--platform")
    monkeypatch.setattr(common, "RESULTS", tmp_path)
    out = e4_ged.run(platform, None, True)
    s = json.loads((out / "summary.json").read_text())
    assert s["complete"] and s["platform"] == platform
    assert s["status"] == "ok", s.get("error") or s.get("neighbors_missing")
    assert s["quick"] is True and s["timeout_hit"] is False
    assert (s["vp"], s["ep"], s["ve"], s["ee"]) == (6, 8, 6, 8)
    assert s["structure"]["ged"] == 0  # every switch link was observed
    for f in ("topology.yml", "switch-views.json", "graph-reference.json", "graph-observed.json"):
        assert (out / f).exists()
    if platform == "mir":
        assert s["variant"] == "production" and s["similarity"] == 1.0 and s["ged"] == 0
    else:
        assert s["variant"] == "traditional (recabled)" and s["similarity"] < 1.0
        assert s["by_name"]["mac"] == 6 and len(s["random_macs"]) == 6
        d = s["dropped"]
        assert (d["ve"], d["ee"], d["structure"]["ged"]) == (6, 4, 4)
        for f in ("topology.yml", "switch-views.json", "graph-observed.json"):
            assert (out / "dropped" / f).exists()
    pc = s["paper_comparable"]
    assert pc["similarity"] == (1.0 if platform == "mir" else round(1 - 4 / 14, 4))
    assert s.get("poll_sleep_usec") == (100 if platform in ("vpp", "mir") else None)
    assert cli.labelled_containers() == []
    shutil.rmtree(out)
