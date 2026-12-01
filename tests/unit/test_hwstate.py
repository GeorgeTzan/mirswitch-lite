import json
import os

from mirswitch.env import hwstate
from mirswitch.env.platforms import PLATFORMS

P = PLATFORMS["x86_64-mirlab_beta16-r0"]


def test_hwstate_atomic_write(tmp_path, monkeypatch):
    calls = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda s, d: (calls.append((s, d)), real(s, d)))
    path = tmp_path / "hw.json"
    hwstate.save(str(path), {"fans": []})
    assert len(calls) == 1
    src, dst = calls[0]
    assert os.path.dirname(os.path.abspath(src)) == str(tmp_path)
    assert os.path.abspath(dst) == str(path)
    assert hwstate.load(str(path)) == {"fans": []}
    assert os.listdir(tmp_path) == ["hw.json"]


def test_load_retries_once_on_decode_error(tmp_path, monkeypatch):
    path = tmp_path / "hw.json"
    path.write_text('{"fans": [')
    real = json.load
    n = {"c": 0}

    def flaky(f):
        n["c"] += 1
        if n["c"] == 2:
            return {"ok": 1}
        return real(f)

    monkeypatch.setattr(json, "load", flaky)
    assert hwstate.load(str(path)) == {"ok": 1}
    assert n["c"] == 2


def test_load_raises_after_second_failure(tmp_path):
    path = tmp_path / "hw.json"
    path.write_text("{bad")
    try:
        hwstate.load(str(path))
    except json.JSONDecodeError:
        return
    raise AssertionError("expected JSONDecodeError")


def test_defaults_cover_used_ports():
    st = hwstate.defaults(P, [0, 5])
    assert set(st["sfps"]) == {"0", "5"}
    assert st["sfps"]["0"]["present"] is True
    assert len(st["fans"]) == 6 and len(st["psus"]) == 2 and len(st["thermals"]) == 3
    assert len(st["sfps"]["0"]["rx_power_dbm"]) == 8
    assert st["flicker"] == {}


def test_flicker_square_wave():
    st = hwstate.defaults(P, [0])
    st["flicker"] = {"sfps.0.rx_power_dbm": {"low": -20.0, "high": -3.0, "period_s": 1.0}}
    assert hwstate.effective(st, 0.2)["sfps"]["0"]["rx_power_dbm"] == [-3.0] * 8
    assert hwstate.effective(st, 0.7)["sfps"]["0"]["rx_power_dbm"] == [-20.0] * 8
    assert st["sfps"]["0"]["rx_power_dbm"] != [-3.0] * 8  # input not mutated


def _with_flicker(spec):
    st = hwstate.defaults(P, [0])
    st["flicker"] = {"sfps.0.rx_power_dbm": spec}
    return st


def test_flicker_bad_entries_are_skipped():
    steady = [-2.1] * 8
    bad = [
        {"low": -20.0, "high": -3.0, "period_s": 0},
        {"low": -20.0, "high": -3.0, "period_s": -1.0},
        {"low": -20.0, "high": -3.0},
        {"high": -3.0, "period_s": 1.0},
        {"low": "x", "high": -3.0, "period_s": 1.0},
        {"low": -20.0, "high": None, "period_s": 1.0},
        {"low": -20.0, "high": -3.0, "period_s": "fast"},
        "notadict",
    ]
    for spec in bad:
        st = _with_flicker(spec)
        assert hwstate.effective(st, 0.2)["sfps"]["0"]["rx_power_dbm"] == steady, spec
