"""pmon load: CPU and syslog cost of mir's shortened platform-daemon polls.

We shortened two pmon poll intervals in the mir image (lab/images/mirswitch/mirswitch.conf):
xcvrd `--dom_update_interval 1` (stock 60 s) and thermalctld
`--thermal-monitor-update-interval 10` (stock 60 s). Before any mir-vs-vpp performance number
is quoted (E2 on mir), this measures what those polls cost.

Setup: the 2x2 fabric (fabric-mir.yml on mir, fabric.yml elsewhere), deployed, BGP up, then
SETTLE_S idle. Phases (each WINDOW_S of idle, no traffic):
- "shipped": the image as built (mir: the shortened intervals);
- on mir only, "stock": both daemons' supervisord commands rewritten to the stock intervals
  (the interval arguments dropped; `supervisorctl reread` + `update` stops the two programs,
  `start` starts them again: they are autostart=false), RESTART_SETTLE_S, then the same window.

Measured per switch and phase, from inside the container: CPU time (utime + stime from
/proc/<pid>/stat, all threads, every process whose command line names the daemon) of xcvrd,
thermalctld, psud, syseepromd and rsyslogd (a process counts for a daemon when the
basename of its first or second command-line word is the daemon's name: forked workers keep
their parent's command line); syslog growth (/var/log/syslog bytes and lines,
lines per daemon by the syslog tag); xcvrd's "no flags found" lines (what it logs when a flag
method returns None; our BSP returns {}). From the host: the container's cgroup CPU
(cpu.stat usage_usec). CPU is in % of one core over the window.

Also saved (mir): the xcvrd source of post_flag_values_to_db, which shows how it treats {}.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from mlab import cli
from mlab.exp import common
from mlab.runtime import uses_hardware
from mlab.runtime.base import docker
from mlab.topo import load_topology

EXP = "pmon_load"
DAEMONS = ("xcvrd", "thermalctld", "psud", "syseepromd", "rsyslogd")
SETTLE_S, QUICK_SETTLE_S = 60, 10
WINDOW_S, QUICK_WINDOW_S = 180, 20
RESTART_SETTLE_S, QUICK_RESTART_SETTLE_S = 90, 15
SUPERVISOR_CONF = "/etc/supervisor/conf.d/mirswitch.conf"
# the shortened arguments (as shipped) and what stock runs without them
SHORTENED = {"xcvrd": " --dom_update_interval 1", "thermalctld": " --thermal-monitor-update-interval 10"}
NO_FLAGS = "as no flags found"
SYSLOG = "/var/log/syslog"

# Runs inside a switch container (python3 is there): CPU ticks per daemon, syslog size.
SAMPLE_PY = r"""
import json, os, time
names = %r
ticks = dict.fromkeys(names, 0)
for pid in os.listdir('/proc'):
    if not pid.isdigit():
        continue
    try:
        cmd = open('/proc/%%s/cmdline' %% pid, 'rb').read().replace(b'\0', b' ').decode(errors='replace')
        st = open('/proc/%%s/stat' %% pid).read()
    except OSError:
        continue
    f = st[st.rindex(')') + 2:].split()
    heads = [os.path.basename(t) for t in cmd.split()[:2]]
    for n in names:
        if n in heads:
            ticks[n] += int(f[11]) + int(f[12])
            break
size = os.path.getsize(%r) if os.path.exists(%r) else 0
print(json.dumps({"t": time.time(), "ticks": ticks, "clk_tck": os.sysconf('SC_CLK_TCK'),
                  "syslog_bytes": size}))
"""


def sample_script() -> str:
    return SAMPLE_PY % (list(DAEMONS), SYSLOG, SYSLOG)


def stock_command(line: str) -> str:
    """A supervisord `command=` line with the shortened interval argument removed."""
    for arg in SHORTENED.values():
        line = line.replace(arg, "")
    return line


def syslog_program(line: str) -> str | None:
    """The tag of a SONiC syslog line, e.g. "Dec  7 10:39:59.09 leaf1 ERR #rsyslogd: ..." ->
    "rsyslogd", "... leaf1 NOTICE pmon#xcvrd[12]: ..." -> "xcvrd"; None if unparseable."""
    parts = line.split(None, 6)
    if len(parts) < 6:
        return None
    tag = parts[5].rstrip(":")
    tag = tag.split("#")[-1] if "#" in tag else tag
    tag = re.sub(r"\[\d+\]$", "", tag)
    return tag or None


def count_lines(text: str) -> dict:
    """{"lines", "by_daemon": {daemon: n}, "no_flags"} of a syslog excerpt."""
    by = dict.fromkeys(DAEMONS, 0)
    lines = [l for l in text.splitlines() if l.strip()]
    for l in lines:
        p = syslog_program(l)
        if p in by:
            by[p] += 1
    return {"lines": len(lines), "by_daemon": by, "no_flags": sum(NO_FLAGS in l for l in lines)}


def window_result(a: dict, b: dict, cg_a: int | None, cg_b: int | None, excerpt: str) -> dict:
    """Per-switch result of one window from two in-container samples (a, b), the container
    cgroup usage_usec at both ends, and the syslog text written in between."""
    dt = b["t"] - a["t"]
    if dt <= 0:
        raise ValueError("window has no length")
    hz = a["clk_tck"]
    cpu = {n: round(100.0 * (b["ticks"][n] - a["ticks"][n]) / hz / dt, 3) for n in DAEMONS}
    c = count_lines(excerpt)
    rotated = b["syslog_bytes"] < a["syslog_bytes"]
    out = {"seconds": round(dt, 1), "cpu_pct": cpu,
           "syslog": {"bytes_per_min": None if rotated else
                      round(60.0 * (b["syslog_bytes"] - a["syslog_bytes"]) / dt, 1),
                      "lines_per_min": round(60.0 * c["lines"] / dt, 2),
                      "lines_per_min_by_daemon": {k: round(60.0 * v / dt, 2)
                                                  for k, v in c["by_daemon"].items()},
                      "no_flags_lines": c["no_flags"], "rotated": rotated}}
    out["container_cpu_pct"] = (None if cg_a is None or cg_b is None else
                                round(100.0 * (cg_b - cg_a) / 1e6 / dt, 3))
    return out


def mean_over(switches: dict, path: tuple) -> float | None:
    vals = []
    for v in switches.values():
        for k in path:
            v = v.get(k) if isinstance(v, dict) else None
        if isinstance(v, (int, float)):
            vals.append(v)
    return round(sum(vals) / len(vals), 3) if vals else None


# ---------------------------------------------------------------- measurement
def _cgroup_usec(container: str) -> int | None:
    cid = docker("inspect", "-f", "{{.Id}}", container, check=False).strip()
    p = Path(f"/sys/fs/cgroup/system.slice/docker-{cid}.scope/cpu.stat")
    try:
        for line in p.read_text().splitlines():
            if line.startswith("usage_usec "):
                return int(line.split()[1])
    except OSError:
        return None
    return None


def _sample(container: str) -> dict:
    return json.loads(docker("exec", container, "python3", "-c", sample_script()).strip())


def _window(names: dict[str, str], seconds: float) -> dict:
    a = {sw: _sample(c) for sw, c in names.items()}
    ca = {sw: _cgroup_usec(c) for sw, c in names.items()}
    time.sleep(seconds)
    b = {sw: _sample(c) for sw, c in names.items()}
    cb = {sw: _cgroup_usec(c) for sw, c in names.items()}
    out = {}
    for sw, c in names.items():
        excerpt = docker("exec", c, "sh", "-c",
                         f"tail -c +{a[sw]['syslog_bytes'] + 1} {SYSLOG} | head -c "
                         f"{max(0, b[sw]['syslog_bytes'] - a[sw]['syslog_bytes'])}", check=False)
        out[sw] = window_result(a[sw], b[sw], ca[sw], cb[sw], excerpt)
    return out


def _phase(names: dict, seconds: float) -> dict:
    sw = _window(names, seconds)
    return {"switches": sw,
            "mean": {"container_cpu_pct": mean_over(sw, ("container_cpu_pct",)),
                     **{f"{d}_cpu_pct": mean_over(sw, ("cpu_pct", d)) for d in DAEMONS},
                     "syslog_lines_per_min": mean_over(sw, ("syslog", "lines_per_min")),
                     "syslog_bytes_per_min": mean_over(sw, ("syslog", "bytes_per_min"))}}


def _to_stock(container: str) -> str:
    """Rewrite the two daemons' commands to stock intervals and restart them; returns the
    new command lines."""
    conf = docker("exec", container, "cat", SUPERVISOR_CONF)
    new = "\n".join(stock_command(l) if l.startswith("command=") else l for l in conf.splitlines()) + "\n"
    docker("exec", container, "sh", "-c", f"cat > {SUPERVISOR_CONF} <<'EOF'\n{new}EOF")
    docker("exec", container, "supervisorctl", "reread")
    docker("exec", container, "supervisorctl", "update")  # stops the changed programs
    docker("exec", container, "supervisorctl", "start", *SHORTENED)  # autostart=false
    return "\n".join(l for l in new.splitlines() if l.startswith("command="))


def _running(container: str) -> dict[str, str]:
    out = docker("exec", container, "supervisorctl", "status", check=False)
    return {l.split()[0]: l.split()[1] for l in out.splitlines()
            if len(l.split()) > 1 and l.split()[0] in DAEMONS}


def _measure(topo, platform: str, quick: bool, poll, out: Path, summary: dict) -> None:
    try:
        summary["deploy"] = common.deploy(topo, platform, poll)
        bgp_s, bad = common.wait_bgp(topo, platform)
        summary["bgp_up_s"] = None if bgp_s is None else round(bgp_s, 1)
        if bgp_s is None:
            summary.update(status="error", error="BGP not up", bgp_unready=bad)
            return
        names = {sw.name: cli.cname(topo, platform, sw.name) for sw in topo.switches}
        win = QUICK_WINDOW_S if quick else WINDOW_S
        time.sleep(QUICK_SETTLE_S if quick else SETTLE_S)
        summary["window_s"] = win
        summary["supervisor_before"] = {sw: _running(c) for sw, c in names.items()}
        phases = {"shipped": _phase(names, win)}
        if uses_hardware(platform):
            leaf = names[sorted(names)[0]]
            src = docker("exec", leaf, "sh", "-c",
                         "f=$(python3 -c 'import xcvrd,os;print(os.path.dirname(xcvrd.__file__))')"
                         "/dom/utilities/db/utils.py; echo \"# $f\"; "
                         "n=$(grep -n 'def post_flag_values_to_db' $f | cut -d: -f1); "
                         "sed -n \"${n},$((n + 50))p\" $f", check=False)
            (out / "xcvrd-post-flag-values.txt").write_text(src, encoding="utf-8")
            summary["commands_shipped"] = docker("exec", leaf, "grep", "^command=", SUPERVISOR_CONF)
            summary["commands_stock"] = {sw: _to_stock(c) for sw, c in names.items()}
            time.sleep(QUICK_RESTART_SETTLE_S if quick else RESTART_SETTLE_S)
            summary["supervisor_stock"] = {sw: _running(c) for sw, c in names.items()}
            down = {sw: d for sw, st in summary["supervisor_stock"].items() for d in SHORTENED
                    if st.get(d) != "RUNNING"}
            if down:
                summary.update(phases=phases, status="error",
                               error=f"not running after the switch to stock: {down}")
                return
            phases["stock"] = _phase(names, win)
            d = {}
            for k in phases["shipped"]["mean"]:
                a, b = phases["shipped"]["mean"][k], phases["stock"]["mean"][k]
                d[k] = None if a is None or b is None else round(a - b, 3)
            summary["shipped_minus_stock"] = d
        summary["phases"] = phases
        summary["status"] = "ok"
    finally:
        cli.destroy(topo, platform)


def run(platform: str, topo_path: str | None, quick: bool,
        poll_sleep_usec=common.DEFAULT_POLL, results_root: Path | None = None) -> Path:
    """Run into <results>/pmon_load/<platform>/<stamp>/ (summary.json last)."""
    common.require_clean_lab()
    poll = common.poll_sleep_for(platform, poll_sleep_usec)
    topo = load_topology(topo_path or common.fabric_topo(platform))
    out = common.new_run_dir(EXP, platform, root=results_root)
    summary: dict = {"topo": topo.name, "status": "error", "daemons": list(DAEMONS)}
    summary.update(common.platform_fields(platform, poll))
    try:
        _measure(topo, platform, quick, poll, out, summary)
    except (Exception, SystemExit) as e:  # noqa: BLE001 - recorded; Ctrl-C aborts
        summary["status"] = "error"
        summary["error"] = f"{type(e).__name__}: {e}"
    status = summary.pop("status")
    common.write_summary(out, summary, status=status, quick=quick)
    return out
