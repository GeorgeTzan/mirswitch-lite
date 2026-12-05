"""The E3 swap guard also covers sizes that fail, and the vpp RAM estimate follows the
host-level E3 measurement."""
import json
from pathlib import Path
from unittest import mock

import pytest

from mlab import cli
from mlab.exp import common, e3_scale
from mlab.runtime import get_runtime, vpp


def _mem(swap, avail=8000, used=7000):
    return {"mem_total_mib": 15757, "mem_available_mib": avail, "swap_used_mib": swap,
            "host_used_mib": used}


@pytest.fixture
def fake_deploy(monkeypatch):
    """_measure up to wait_bgp, which fails (the scenario: a timeout under memory pressure)."""
    monkeypatch.setattr(cli, "ram_check", lambda topo, p, rt=None: (True, 1, 2))
    monkeypatch.setattr(cli, "deploy", lambda topo, p, runtime=None: {"total_s": 1.0})
    destroyed = []
    monkeypatch.setattr(cli, "destroy", lambda t, p=None: destroyed.append(t.name))
    monkeypatch.setattr(common, "free_mib", lambda: {"total": 1, "free": 1, "available": 1})
    monkeypatch.setattr(common, "wait_bgp", mock.Mock(side_effect=TimeoutError("vtysh hung")))
    return destroyed


def test_error_size_records_memory_and_trips_swap_guard(fake_deploy, monkeypatch, tmp_path):
    # before deploy, after deploy (swap already +954), at failure (+1100 > SWAP_LIMIT_MIB)
    mems = iter([_mem(40), _mem(994, avail=900), _mem(1140, avail=500)])
    monkeypatch.setattr(e3_scale, "host_mem", lambda: next(mems))
    r = e3_scale._size(tmp_path, "vpp", (4, 6), False, 100, tmp_path)
    assert r["status"] == "error" and "TimeoutError: vtysh hung" in r["error"]
    assert r["swap_used_mib_before"] == 40 and r["swap_growth_mib"] == 1100
    assert r["swap_pressure"] is True and r["mem_available_mib_min"] == 500
    assert r["host_at_failure"]["swap_used_mib"] == 1140
    assert fake_deploy == ["fab"]  # torn down after the failure sample


def test_error_size_without_pressure_does_not_trip(fake_deploy, monkeypatch, tmp_path):
    mems = iter([_mem(40), _mem(60), _mem(70)])
    monkeypatch.setattr(e3_scale, "host_mem", lambda: next(mems))
    r = e3_scale._size(tmp_path, "vs", (2, 2), False, None, tmp_path)
    assert r["status"] == "error" and r["swap_pressure"] is False and r["swap_growth_mib"] == 30


def test_failure_before_deploy_has_no_memory_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(e3_scale, "_measure", mock.Mock(side_effect=ValueError("bad topo")))
    r = e3_scale._size(tmp_path, "vs", (2, 2), False, None, tmp_path)
    assert r == {"size": [2, 2], "status": "error", "error": "ValueError: bad topo"}


def test_sweep_stops_after_error_under_swap_pressure():
    seen = []

    def step(size):
        seen.append(size)
        if size == (4, 6):
            return {"size": list(size), "status": "error", "error": "x", "swap_pressure": True}
        if size == (2, 3):
            return {"size": list(size), "status": "error", "error": "x", "swap_pressure": False}
        return {"size": list(size), "status": "ok"}

    out = e3_scale.sweep(e3_scale.SIZES, step)
    assert seen == [(2, 2), (2, 3), (2, 4), (3, 4), (4, 4), (4, 6)]  # 4x8 never deployed
    assert out[-1]["swap_pressure"] is True


def test_vpp_ram_estimate_is_the_host_level_e3_measurement():
    assert vpp.MEM_ESTIMATE_MB == 1450 and vpp.VppRuntime.mem_estimate_mb == 1450
    assert get_runtime("vpp").mem_estimate_mb == 1450
    # the cited data: the largest per-switch idle host delta measured, rounded up
    f = Path(__file__).resolve().parents[2] / "docs/results/e3_scale/vpp/20261203T014636Z/summary.json"
    s = json.loads(f.read_text(encoding="utf-8"))
    per_sw = [z["host_used_mib"]["idle_median_delta"] / z["n_switches"]
              for z in s["sizes"] if z.get("host_used_mib")]
    assert max(per_sw) <= vpp.MEM_ESTIMATE_MB < max(per_sw) * 1.05
    # 4x8 (12 switches) on the 15.4 GiB lab VM is refused up front now
    assert 12 * vpp.MEM_ESTIMATE_MB > 15757


SEM_OUT = ("VARRUN_FS tmpfs\nTABLEFULL 0\nLOG_BYTES 1234\nMOUNT tmpfs /run tmpfs rw 0 0;\nTABLES\n"
           + json.dumps({"prefixes": [], "nexthops": [], "groups": [], "parked": 0, "used": 9,
                         "capacity": 4096}))


def test_parse_semantic_reads_counts_and_fs():
    r = e3_scale.parse_semantic(SEM_OUT)
    assert r["parked"] == 0 and r["used"] == 9 and r["capacity"] == 4096
    assert r["tablefull_lines"] == 0 and r["log_bytes"] == 1234
    assert r["var_run_fs"] == "tmpfs" and r["var_run_tmpfs"] is True
    assert "/run" in r["mounts"]
    assert e3_scale.parse_semantic("NOADAPTOR\n") is None
    ext = e3_scale.parse_semantic(SEM_OUT.replace("tmpfs\nTABLEFULL 0", "overlayfs\nTABLEFULL 0"))
    assert ext["var_run_tmpfs"] is False


def test_semantic_check_flags_churn(monkeypatch):
    outs = {"a": SEM_OUT, "b": SEM_OUT.replace("TABLEFULL 0", "TABLEFULL 14"), "vs": "NOADAPTOR\n"}
    monkeypatch.setattr(e3_scale, "docker", lambda *a, check=True: outs[a[1]])
    r = e3_scale.semantic_check(["a", "b", "vs"])
    assert r["clean"] is False and set(r["switches"]) == {"a", "b"}
    assert r["switches"]["b"]["tablefull_lines"] == 14
    assert e3_scale.semantic_check(["a"])["clean"] is True
    assert e3_scale.semantic_check(["vs"]) is None  # stock platforms: no adaptor, nothing recorded
    # the script greps the adaptor's JSON log for the TableFull status (nlohmann dumps without spaces)
    assert "TableFull" in e3_scale.SEMANTIC_SCRIPT and "stat -f -L -c %T" in e3_scale.SEMANTIC_SCRIPT
