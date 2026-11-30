"""Shared experiment plumbing: run directories, summaries, docker stats, iperf3, the
platform/runtime rule (runtime_for), and helpers every experiment uses (ping, iperf3 server,
BGP wait). Experiments import these from here, never private names from each other."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from mlab import _sh, cli
from mlab.runtime import DEFAULT, get_runtime, is_vpp_based, resolve_poll_sleep, uses_hardware
from mlab.runtime.base import Runtime, docker

REPO_ROOT = Path(__file__).resolve().parents[2]
RESULTS = REPO_ROOT / "docs" / "results"
_STAMP = "%Y%m%dT%H%M%SZ"
_UNITS = {"b": 1 / 1048576, "kib": 1 / 1024, "kb": 1 / 1024, "mib": 1.0, "mb": 1.0,
          "gib": 1024.0, "gb": 1024.0, "tib": 1024.0 ** 2, "tb": 1024.0 ** 2}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def require_clean_lab() -> None:
    """Refuse to start an experiment while any mlab-labelled container exists (an interrupted
    run's leftovers would distort RAM, swap and CPU numbers). LabNotClean names them."""
    found = cli.labelled_containers()
    if found:
        names = ", ".join(c["name"] for c in found[:6]) + (", ..." if len(found) > 6 else "")
        raise cli.LabNotClean(f"lab not clean: {len(found)} mlab container(s) exist ({names}); "
                              "run `mlab destroy --all` first")


def new_run_dir(exp: str, platform: str, now: datetime | None = None,
                root: Path | None = None) -> Path:
    """Create <root>/exp/platform/<stamp>/ (root default RESULTS); FileExistsError if it
    already exists."""
    d = Path(root or RESULTS) / exp / platform / (now or _utcnow()).strftime(_STAMP)
    d.parent.mkdir(parents=True, exist_ok=True)
    d.mkdir()  # not exist_ok: a run dir is never reused
    return d


def _git(args: list[str], **kw) -> str:
    out = subprocess.run(["git", *args], capture_output=True, text=True, timeout=10,
                         check=False, **kw)
    return out.stdout.strip() if out.returncode == 0 else ""


def git_rev() -> str:
    """Short HEAD rev. The lab VM checkout is a post-receive work tree, not a repo,
    so fall back to the bare repo $HOME/mirswitch-lite.git's main."""
    try:
        rev = _git(["rev-parse", "--short", "HEAD"], cwd=REPO_ROOT)
        if not rev:
            bare = os.path.join(os.path.expanduser("~"), "mirswitch-lite.git")
            rev = _git(["--git-dir", bare, "rev-parse", "--short", "main"])
        return rev or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def git_dirty() -> bool | None:
    """Whether tracked files differ from the commit git_rev names (untracked files, e.g. new
    results, do not count). On the lab VM the work tree is compared with the bare repo's
    main. None if it cannot be told."""
    try:
        p = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"],
                           capture_output=True, text=True, timeout=20, check=False, cwd=REPO_ROOT)
        if p.returncode == 0:
            return bool(p.stdout.strip())
        bare = os.path.join(os.path.expanduser("~"), "mirswitch-lite.git")
        p = subprocess.run(["git", "--git-dir", bare, "--work-tree", str(REPO_ROOT), "diff",
                            "--quiet", "main", "--"], capture_output=True, text=True, timeout=20,
                           check=False)
        return {0: False, 1: True}.get(p.returncode)
    except (OSError, subprocess.SubprocessError):
        return None


STATUSES = ("ok", "partial", "error")
# Statuses that summaries written before the contract (older data, not rewritten) may carry.
_LEGACY_STATUS = {"tcp_not_carried": "ok", "bfd_not_up": "error"}


def write_summary(run_dir: Path, summary: dict, *, status: str, quick: bool) -> None:
    """Write summary.json with provenance, the run's `status` (one of STATUSES, see
    mlab.exp) and whether it was a `quick` run. Its existence marks the run complete."""
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}, got {status!r}")
    run_dir = Path(run_dir)
    data = {
        "exp": run_dir.parent.parent.name,
        "platform": run_dir.parent.name,
        "run_id": run_dir.name,
        "git_rev": git_rev(),
        "git_dirty": git_dirty(),
        "started": _stamp_iso(run_dir.name),
        "finished": _utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        **summary,
        "status": status,
        "quick": bool(quick),
        "complete": True,
    }
    tmp = run_dir / "summary.json.tmp"
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(run_dir / "summary.json")


def run_status(summary: dict) -> str:
    """The contract status of a summary. A summary without one predates the contract and
    reads as "ok"; pre-contract domain values map to ok/error."""
    st = summary.get("status", "ok")
    if st in STATUSES:
        return st
    return _LEGACY_STATUS.get(st, "error")


def series_key(run: dict) -> tuple:
    """(platform, poll-sleep). Summaries record poll_sleep_usec exactly for VPP-based platforms
    (platform_fields), so the recorded key decides, not the platform name."""
    return (run.get("platform"), run.get("poll_sleep_usec"))


def rel_path(p: Path) -> str:
    try:
        return Path(p).resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return Path(p).as_posix()


def load_runs(exp: str, platform: str | None = None, root: Path | None = None, *,
              include_quick: bool = False, include_errors: bool = False,
              skipped: list | None = None) -> list[dict]:
    """Completed runs of `exp` under root (default RESULTS), oldest first, newest last.

    A run counts only if its summary.json has "complete": true. By default quick runs
    and runs whose run_status is "error" are left out; each run left out
    for those reasons is appended to `skipped` as (summary path, reason). Each dict is the
    summary plus "_path" (the summary.json path, repo-relative if possible)."""
    base = Path(root or RESULTS) / exp
    if not base.is_dir():
        return []
    plats = [platform] if platform else sorted(p.name for p in base.iterdir() if p.is_dir())
    runs = []
    for plat in plats:
        pdir = base / plat
        if not pdir.is_dir():
            continue
        for rdir in sorted(p for p in pdir.iterdir() if p.is_dir()):
            f = rdir / "summary.json"
            if not f.is_file():
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("complete") is not True:
                continue
            reason = ("quick" if data.get("quick") and not include_quick else
                      "status error" if run_status(data) == "error" and not include_errors else None)
            if reason:
                if skipped is not None:
                    skipped.append((rel_path(f), reason))
                continue
            data.setdefault("platform", plat)
            data.setdefault("run_id", rdir.name)
            data["_path"] = rel_path(f)
            runs.append(data)
    return sorted(runs, key=lambda r: (r["run_id"], r["platform"]))


def _stamp_iso(run_id: str) -> str:
    try:
        return datetime.strptime(run_id, _STAMP).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return run_id


def _mib(text: str) -> float:
    m = re.fullmatch(r"\s*([\d.]+)\s*([A-Za-z]*)\s*", text)
    if not m:
        raise ValueError(f"unparseable size {text!r}")
    return float(m.group(1)) * _UNITS[(m.group(2) or "b").lower()]


def docker_stats(names: list[str]) -> dict[str, dict]:
    """{name: {"cpu_pct", "mem_mib"}} from one `docker stats --no-stream` snapshot."""
    if not names:
        return {}
    out = docker("stats", "--no-stream", "--format", "{{json .}}", *names)
    res: dict[str, dict] = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        res[row["Name"]] = {"cpu_pct": float(row["CPUPerc"].strip().rstrip("%")),
                            "mem_mib": round(_mib(row["MemUsage"].split("/")[0]), 1)}
    return res


def iperf3(client: str, server_ip: str, *, udp: bool, length: int | None, seconds: int,
           bitrate: str = "0") -> dict:
    """Run iperf3 -J in host container `client`. Never raises on bad output: a failure
    comes back as {"error", "stderr"} so it cannot be mistaken for a zero result."""
    argv = ["exec", client, "timeout", str(seconds + 30), "iperf3", "-c", server_ip,
            "-t", str(seconds), "-J", "-b", bitrate]
    if udp:
        argv.append("-u")
    if length is not None:
        argv += ["-l", str(length)]
    try:
        out = _sh.run(_sh.priv(["docker", *argv]), check=True, timeout=seconds + 60)
    except _sh.ShellError as e:
        # iperf3 -J reports its own errors as JSON on stdout; otherwise keep stderr
        try:
            res = json.loads(e.stdout)
            if isinstance(res, dict) and "error" in res:
                return {**res, "stderr": res.get("stderr", e.stderr or "")}
        except ValueError:
            pass
        return {"error": f"iperf3 failed (rc={e.returncode})",
                "stderr": (e.stderr or e.stdout or "").strip()[:2000]}
    except OSError as e:
        return {"error": f"iperf3 did not run: {e}", "stderr": ""}
    try:
        res = json.loads(out)
    except ValueError:
        return {"error": "iperf3 output is not JSON", "stderr": out.strip()[:2000]}
    if not isinstance(res, dict):
        return {"error": "iperf3 output is not a JSON object", "stderr": out.strip()[:2000]}
    if "error" in res:
        return {**res, "stderr": res.get("stderr", "")}
    return res


def free_mib() -> dict:
    """Host memory from /proc/meminfo, in MiB."""
    vals = {}
    with open("/proc/meminfo", encoding="ascii") as f:
        for line in f:
            k, _, v = line.partition(":")
            if k in ("MemTotal", "MemFree", "MemAvailable"):
                vals[k] = int(v.split()[0]) // 1024
    return {"total": vals.get("MemTotal"), "free": vals.get("MemFree"),
            "available": vals.get("MemAvailable")}


# ---------------------------------------------------------------- platform / runtime
DEFAULT_POLL = DEFAULT
"""Default for every experiment's poll_sleep_usec: the platform's recorded default."""


def poll_sleep_for(platform: str, poll_sleep_usec=DEFAULT_POLL) -> int | None:
    """The poll-sleep a run of `platform` uses: None unless the platform is VPP-based."""
    return resolve_poll_sleep(platform, poll_sleep_usec)


def runtime_for(platform: str, topo_name: str = "fab", poll_sleep_usec=DEFAULT_POLL) -> Runtime:
    """The runtime an experiment deploys with. The one place that decides whether
    poll_sleep_usec applies: it does for every VPP-based platform (vpp, mir)."""
    return get_runtime(platform, topo_name, poll_sleep_usec)


def fabric_topo(platform: str) -> str:
    """Path of the experiments' default 2x2 fabric: fabric.yml, or for a platform whose
    switches need `hardware` blocks (mir) fabric-mir.yml (same name, nodes and links)."""
    name = "fabric-mir.yml" if uses_hardware(platform) else "fabric.yml"
    return str(REPO_ROOT / "lab" / "topo" / name)


def platform_fields(platform: str, poll_sleep_usec) -> dict:
    """Summary keys describing the platform setup: poll_sleep_usec for VPP-based platforms."""
    if is_vpp_based(platform):
        return {"poll_sleep_usec": resolve_poll_sleep(platform, poll_sleep_usec)}
    return {}


def deploy(topo, platform: str, poll_sleep_usec=DEFAULT_POLL, **kw) -> dict:
    """cli.deploy with the experiment's runtime (runtime_for); returns deploy timings."""
    return cli.deploy(topo, platform, runtime=runtime_for(platform, topo.name, poll_sleep_usec), **kw)


# ---------------------------------------------------------------- helpers shared by experiments
def median(xs: list) -> float:
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def host_ip(topo, name: str) -> str:
    """Address (no prefix length) of host `name` in `topo`."""
    return next(h.ip for h in topo.hosts if h.name == name).split("/")[0]


def wait_ping(src: str, ip: str, timeout: float = 300) -> float:
    """Seconds until container `src` gets a ping reply from `ip`; TimeoutError after `timeout`."""
    t0 = time.monotonic()
    while True:
        out = docker("exec", src, "ping", "-c", "1", "-W", "2", ip, check=False)
        if " 0% packet loss" in out:
            return time.monotonic() - t0
        if time.monotonic() - t0 > timeout:
            raise TimeoutError(f"{src} cannot ping {ip} after {timeout:.0f} s")
        time.sleep(3)


def start_server(server: str, timeout: float = 15) -> None:
    """Start a one-shot iperf3 server in `server` and wait until port 5201 listens (TCP
    listener; iperf3 UDP tests use the TCP control connection). Fails loudly if it never does."""
    docker("exec", server, "iperf3", "-s", "-D", "-1", check=False)
    t0 = time.monotonic()
    while True:
        if ":5201 " in docker("exec", server, "ss", "-ltn", check=False):
            return
        if time.monotonic() - t0 > timeout:
            raise TimeoutError(f"iperf3 server in {server} not listening on 5201 after {timeout:.0f} s")
        time.sleep(0.2)


def save_iperf3(out: Path, name: str, data: dict) -> None:
    """Raw iperf3 JSON as <out>/iperf3/<name>.json."""
    d = Path(out) / "iperf3"
    d.mkdir(exist_ok=True)
    (d / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def parse_udp(res: dict) -> dict:
    """{"rx_pps", "lost_pct"} from an iperf3 UDP client result. An {"error"} result passes
    through unchanged; a result without usable counters becomes a "malformed" error.

    Receiver numbers come from `end.sum_received` (verified on the lab's iperf3 3.12:
    packets = datagrams sent, lost_packets = receiver-reported losses, seconds = the
    RECEIVER's duration). Output without it falls back to `end.sum`; on iperf3 3.12 that is
    identical to sum_received (seconds is the receiver's duration there too; the sender's
    duration is only in sum_sent). rx_pps = (packets - lost_packets) / seconds.
    """
    if "error" in res:
        return res
    end = res.get("end")
    s = (end.get("sum_received") or end.get("sum")) if isinstance(end, dict) else None
    try:
        packets, lost, secs = s["packets"], s["lost_packets"], s["seconds"]
        if secs <= 0:
            raise ValueError
    except (TypeError, KeyError, ValueError):
        return {"error": "malformed iperf3 result"}
    return {"rx_pps": (packets - lost) / secs,
            "lost_pct": 100 * lost / packets if packets else 0.0}


# ---------------------------------------------------------------- BGP
def expected_neighbors(topo) -> dict[str, int]:
    """Configured BGP neighbors per switch = its switch-to-switch links."""
    sw = {s.name for s in topo.switches}
    n = {s: 0 for s in sw}
    for link in topo.links:
        if link.a.node in sw and link.b.node in sw:
            n[link.a.node] += 1
            n[link.b.node] += 1
    return n


def bgp_problems(summary: dict, expected: int) -> dict:
    """Why `summary` (vtysh "show bgp summary json") is not "all `expected` neighbors
    Established": {} when it is; else {"error"} or {"not_established": {peer: state}} and/or
    {"peers_missing": n}."""
    if "error" in summary:
        return {"error": summary["error"]}
    peers = {}
    for v in summary.values():
        if isinstance(v, dict) and isinstance(v.get("peers"), dict):
            peers.update(v["peers"])
    out: dict = {}
    bad = {ip: (p.get("state") if isinstance(p, dict) else None) for ip, p in peers.items()
           if not (isinstance(p, dict) and p.get("state") == "Established")}
    if bad:
        out["not_established"] = bad
    if len(peers) < expected:
        out["peers_missing"] = expected - len(peers)
    return out


def bgp_all_up(summary: dict, expected: int) -> bool:
    return not bgp_problems(summary, expected)


def bgp_summary(container: str) -> dict:
    out = docker("exec", container, "vtysh", "-c", "show bgp summary json", check=False)
    try:
        res = json.loads(out)
    except ValueError:
        return {"error": "vtysh output is not JSON"}
    return res if isinstance(res, dict) else {"error": "vtysh output is not an object"}


def wait_bgp(topo, platform: str, timeout: float = 300) -> tuple[float | None, dict]:
    """(seconds until every switch shows all its neighbors Established, {}). On timeout
    (None, {switch: its last bgp_problems})."""
    exp = expected_neighbors(topo)
    t0 = time.monotonic()
    while True:
        bad = {}
        for s, n in exp.items():
            if n == 0:  # no switch links (e.g. E4's dropped variant): nothing to wait for
                continue
            p = bgp_problems(bgp_summary(cli.cname(topo, platform, s)), n)
            if p:
                bad[s] = p
        if not bad:
            return time.monotonic() - t0, {}
        if time.monotonic() - t0 > timeout:
            return None, bad
        time.sleep(3)
