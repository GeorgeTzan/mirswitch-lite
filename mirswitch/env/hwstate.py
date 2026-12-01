"""Hardware-state model shared by the BSP, mlab and the web app (stdlib only).

Writers may run at any time, so save() is atomic and load() retries once.
"""
import copy
import json
import os
import tempfile


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except json.JSONDecodeError:
        with open(path) as f:
            return json.load(f)


def save(path, state):
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".hwstate.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def defaults(platform, used_ports):
    lanes = {p.index: len(p.lanes) for p in platform.ports}
    return {
        "fans": [{"rpm": 9000, "status": "ok"} for _ in range(platform.n_fans)],
        "psus": [
            {"status": "ok", "voltage": 12.0, "power_w": 180.0}
            for _ in range(platform.n_psus)
        ],
        "thermals": [{"temp_c": 38.0, "high_c": 80.0} for _ in range(platform.n_thermals)],
        "sfps": {
            str(i): {
                "present": True,
                "vendor": platform.manufacturer,
                "rx_power_dbm": [-2.1] * lanes[i],
                "tx_power_dbm": [-1.0] * lanes[i],
            }
            for i in used_ports
        },
        "flicker": {},
    }


def _set_path(state, path, value):
    parts = path.split(".")
    node = state
    for p in parts[:-1]:
        node = node[int(p)] if isinstance(node, list) else node[p]
    last = parts[-1]
    if isinstance(node, list):
        last = int(last)
    cur = node[last]
    node[last] = [value] * len(cur) if isinstance(cur, list) else value


def effective(state, now):
    out = copy.deepcopy(state)
    for path, spec in state.get("flicker", {}).items():
        try:
            period = float(spec["period_s"])
            lo = float(spec["low"])
            hi = float(spec["high"])
            if not period > 0 or period == float("inf"):
                continue
            high = (now % period) < period / 2
            _set_path(out, path, hi if high else lo)
        except (KeyError, IndexError, ValueError, TypeError, ZeroDivisionError):
            continue
    return out
