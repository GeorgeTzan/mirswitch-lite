"""mlab CLI: deploy / destroy / status / hw / sai / exp."""
from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from mlab import _sh, net
from mlab.configgen import config_db, frr_bfd_conf
from mlab.runtime import base, get_runtime, is_vpp_based, platforms
from mlab.runtime.base import container_pid, docker, move_iface
from mlab.topo import Topology, TopologyError, load_topology

HOST_IMAGE = "mlab-host"
HOST_DOCKERFILE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lab", "images", "host")
LABEL = {"switches": "switch", "hosts": "host"}


def _available_mb() -> int:
    """MemAvailable from /proc/meminfo, in MB."""
    with open("/proc/meminfo", encoding="ascii") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    raise RuntimeError("MemAvailable not found in /proc/meminfo")


def cname(topo: Topology, platform: str, node: str) -> str:
    return f"{topo.name}-{platform}-{node}"


def existing_containers(topo: Topology, platform: str | None = None) -> list[tuple[str, str]]:
    """(platform, container name) of this topology's containers that exist (any state)."""
    plats = (platform,) if platform else platforms()
    have = set(docker("ps", "-a", "--format", "{{.Names}}").split())
    nodes = [n.name for n in (*topo.switches, *topo.hosts)]
    return [(p, cname(topo, p, n)) for p in plats for n in nodes
            if cname(topo, p, n) in have]


def _freeable_mb(topo: Topology, found: list[tuple[str, str]]) -> int:
    """Memory held by the switch containers in `found`, by each platform's estimate."""
    sw_names = {s.name for s in topo.switches}
    return sum(get_runtime(p, topo.name).mem_estimate_mb  # type: ignore[arg-type]
               for p, c in found if c[len(topo.name) + len(p) + 2:] in sw_names)


def destroy(topo: Topology, platform: str | None = None) -> None:
    plats = (platform,) if platform else platforms()
    found = existing_containers(topo, platform)
    links = net.existing_links(topo)
    if found or links:
        print(f"mlab: removing containers: {', '.join(c for _, c in found) or 'none'}; "
              f"veths: {', '.join(links) or 'none'}", file=sys.stderr)
    for p in plats:
        rt = get_runtime(p, topo.name)  # type: ignore[arg-type]
        for sw in topo.switches:
            rt.stop_switch(cname(topo, p, sw.name))
        for h in topo.hosts:
            docker("rm", "-f", cname(topo, p, h.name), check=False)
    net.destroy_links(topo)


def _ensure_host_image() -> None:
    try:
        docker("image", "inspect", HOST_IMAGE)
    except Exception:
        docker("build", "-t", HOST_IMAGE, HOST_DOCKERFILE_DIR)


def _ifaces_for(links: dict, node: str) -> list[str]:
    """The node's veth ends in (port, subport) order: the order the runtime renames them
    eth1..N in, and configgen.lanemap_ini lists their lanes in."""
    keys = sorted(((p, -1 if s is None else s) for (n, p, s) in links if n == node))
    ports = sorted({p for p, _ in keys})
    if ports != list(range(len(ports))):
        raise SystemExit(f"{node}: ports must be contiguous from 0, got {ports}")
    return [links[(node, p, None if s == -1 else s)] for p, s in keys]


def ram_check(topo: Topology, platform: str, runtime=None) -> tuple[bool, int, int]:
    """(ok, need_mb, have_mb): switches' estimated memory vs MemAvailable plus what the
    same topology's existing switch containers would give back when replaced."""
    rt = runtime or get_runtime(platform, topo.name)  # type: ignore[arg-type]
    need = rt.mem_estimate_mb * len(topo.switches)
    have = _available_mb() + _freeable_mb(topo, existing_containers(topo))
    return have >= need, need, have


def deploy(topo: Topology, platform: str, runtime=None, host_tx_offload: bool = False) -> dict:
    """Deploy; returns timings in seconds. t0 is taken after teardown, image check and
    rt.prepare(), right before link creation: links_s = link creation only, nodes_s =
    starting switches + hosts only (links_s + nodes_s <= total_s), ready_s = t0 until every
    switch's wait_config_db returned (cumulative), total_s = t0 to the end, destroy_s =
    the pre-deploy teardown (measured separately, not in the others). With topo.bfd set,
    bfdd is enabled on every switch after that window and bfd_s = the time it took.
    host_tx_offload=True leaves the hosts' veth TX checksum offload on (default: off, see below)."""
    rt = runtime or get_runtime(platform, topo.name)  # type: ignore[arg-type]
    # check first, so a refused deploy leaves the old fabric running: every switch's config
    # (a TopologyError, e.g. mir without a hardware block), a prebuilt image (mir) and RAM,
    # where the switches about to be removed give their memory back
    configs = {sw.name: config_db(topo, sw.name, platform) for sw in topo.switches}
    check_switch = getattr(rt, "check_switch", None)  # optional in the Runtime protocol
    for sw in topo.switches:
        if check_switch is not None:
            check_switch(sw)
    check_image = getattr(rt, "check_image", None)  # optional: images not built on deploy
    if check_image is not None:
        check_image()
    ok, need, have = ram_check(topo, platform, rt)
    if not ok:
        freeable = _freeable_mb(topo, existing_containers(topo))
        raise SystemExit(f"not enough RAM: need {need} MB, have {have} MB available"
                         f" (incl. {freeable} MB from the fabric being replaced)")
    td = time.monotonic()
    destroy(topo)
    destroy_s = time.monotonic() - td
    _ensure_host_image()
    rt.prepare()
    t0 = time.monotonic()  # construction window: links + nodes (teardown, image builds excluded)
    links = net.create_links(topo)
    t1 = time.monotonic()
    links_s = t1 - t0
    for sw in topo.switches:
        rt.start_switch(sw, _ifaces_for(links, sw.name), configs[sw.name])
    t_sw = time.monotonic()
    ready_s = t_sw - t0  # start_switch returns after wait_config_db
    for h in topo.hosts:
        name = cname(topo, platform, h.name)
        docker("run", "-d", "--privileged", "--name", name, *base.labels(topo.name, platform, "host"),
               "--network", "none", HOST_IMAGE)
        pid = container_pid(name)
        # A veth leaves TCP/UDP checksums to "offload" (CHECKSUM_PARTIAL). SONiC-VS's
        # SAI forwards host-facing frames through a raw socket + tap in user space
        # and never completes them, so h2 drops every TCP segment from h1 as a bad
        # checksum (ICMP is fine: its checksum is computed in software). Hosts
        # compute their own checksums on every platform, so E2 compares like with like.
        if not host_tx_offload:
            _sh.run(_sh.priv(["ethtool", "-K", links[(h.name, 0, None)], "tx", "off"]))
        move_iface(pid, links[(h.name, 0, None)], "eth0")
        docker("exec", name, "ip", "addr", "add", h.ip, "dev", "eth0")
        docker("exec", name, "ip", "link", "set", "eth0", "up")
        docker("exec", name, "ip", "link", "set", "lo", "up")
        docker("exec", name, "ip", "route", "add", "default", "via", h.gateway)
        if h.ip6 is not None:  # nodad: usable at once (no duplicate on a point-to-point veth)
            docker("exec", name, "ip", "-6", "addr", "add", h.ip6, "dev", "eth0", "nodad")
            docker("exec", name, "ip", "-6", "route", "add", "default", "via", h.gateway6)
    t2 = time.monotonic()
    timings = {"destroy_s": destroy_s, "links_s": links_s, "nodes_s": t2 - t1,
               "ready_s": ready_s, "total_s": t2 - t0}
    if topo.bfd is not None:  # after the construction window, so E8 timings are unaffected
        for sw in topo.switches:
            c = configs[sw.name]
            base.enable_bfd(cname(topo, platform, sw.name), frr_bfd_conf(topo, c), c["BGP_NEIGHBOR"])
        timings["bfd_s"] = time.monotonic() - t2
    return timings


def status(topo: Topology, platform: str | None = None) -> dict:
    plats = (platform,) if platform else platforms()

    def state(node: str) -> str:
        for p in plats:
            try:
                out = docker("inspect", "-f", "{{.State.Running}}", cname(topo, p, node))
            except _sh.ShellError as e:
                # older docker: "Error: No such object"; docker 29.1 (lab VM): "error: no such object"
                if "no such" not in str(e).lower():
                    raise
                continue
            if out.strip() == "true":
                return "running"
        return "missing"

    return {"switches": {s.name: state(s.name) for s in topo.switches},
            "hosts": {h.name: state(h.name) for h in topo.hosts}}


class LabNotClean(RuntimeError):
    """mlab containers from an earlier deployment are still there."""


# --- lab-wide view by docker label (every mlab container carries these, see base.labels) ---
KNOWN_TOPO_NAMES = ("fab", "star")  # generated by the experiments (topogen.fabric / star)
TOPO_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lab", "topo")


def labelled_containers() -> list[dict]:
    """Every container (any state) with an mlab.topo label: name, state, topo, platform, role."""
    fmt = "\t".join(["{{.Names}}", "{{.State}}", *(f'{{{{.Label "{k}"}}}}' for k in base.LABEL_KEYS)])
    out = docker("ps", "-a", "--filter", f"label={base.LABEL_TOPO}", "--format", fmt)
    rows = []
    for line in out.splitlines():
        if not line.strip():
            continue
        name, state, topo, plat, role = (line.split("\t") + [""] * 5)[:5]
        rows.append({"name": name, "state": state, "topo": topo, "platform": plat, "role": role})
    return rows


def _known_topo_names(extra=()) -> set[str]:
    names = set(KNOWN_TOPO_NAMES) | {n for n in extra if n}
    try:
        files = [f for f in os.listdir(TOPO_DIR) if f.endswith((".yml", ".yaml"))]
    except OSError:
        files = []
    for f in files:
        try:
            with open(os.path.join(TOPO_DIR, f), encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("name:"):
                        names.add(line.split(":", 1)[1].strip().strip("'\""))
                        break
        except OSError:
            continue
    return names


def leftover_links(topo_names) -> list[str]:
    """Host veths named like any of these topologies' (net.veth_name prefixes)."""
    out: list[str] = []
    for n in sorted(set(topo_names)):
        out += [l for l in net.existing_links(SimpleNamespace(name=n)) if l not in out]
    return out


def status_all() -> dict:
    """Everything mlab has deployed, whatever the topology: labelled containers and the
    veths of every known topology name."""
    found = labelled_containers()
    return {"containers": found, "veths": leftover_links(_known_topo_names(c["topo"] for c in found))}


def destroy_all() -> None:
    """Remove every mlab-labelled container and every veth of a known topology name."""
    st = status_all()
    if st["containers"] or st["veths"]:
        print(f"mlab: removing containers: {', '.join(c['name'] for c in st['containers']) or 'none'}; "
              f"veths: {', '.join(st['veths']) or 'none'}", file=sys.stderr)
    for c in st["containers"]:
        docker("rm", "-f", c["name"], check=False)
    for link in st["veths"]:
        # deleting one end removes the peer; the peer may already be gone
        _sh.run(_sh.priv(["ip", "link", "del", link]), check=False)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mlab")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("deploy", "destroy", "status"):
        sp = sub.add_parser(cmd)
        if cmd == "destroy":
            g = sp.add_mutually_exclusive_group(required=True)
            g.add_argument("--topo")
            g.add_argument("--all", action="store_true",
                           help="every mlab-labelled container and known veth, any topology")
        else:
            sp.add_argument("--topo", required=(cmd == "deploy"),
                            help=None if cmd == "deploy" else
                            "this topology's nodes (default: everything mlab has deployed)")
        sp.add_argument("--platform", choices=platforms(), required=(cmd == "deploy"))
        if cmd == "deploy":
            sp.add_argument("--timings", help="write per-phase deploy timings here as JSON")
            sp.add_argument("--host-tx-offload", action="store_true",
                            help="keep TX checksum offload on the host veths (default: switched off)")
        if cmd == "status":
            sp.add_argument("--json", action="store_true")
    add_hw_args(sub.add_parser("hw", help="read or inject a mir switch's hardware state"))
    add_sai_args(sub.add_parser("sai", help="a mir switch's semantic adaptor"))
    ep = sub.add_parser("exp")
    add_exp_args(ep)
    args = ap.parse_args(argv)
    try:
        return _dispatch(args)
    except (TopologyError, _sh.ShellError, TimeoutError, FileNotFoundError, FileExistsError, KeyError,
            LabNotClean) as e:
        msg = " ".join(str(e).split())
        print(f"mlab: {msg}", file=sys.stderr)
        return 2


def add_hw_args(hp: argparse.ArgumentParser) -> None:
    hp.add_argument("op", choices=("get", "set"))
    hp.add_argument("switch")
    hp.add_argument("path", nargs="?", help="e.g. fans.1.status, sfps.0.rx_power_dbm")
    hp.add_argument("value", nargs="?",
                    help="set only; numeric paths also take flicker:<low>:<high>:<period_s> | steady")
    hp.add_argument("--topo", required=True)
    hp.add_argument("--platform", choices=platforms(), default="mir")


def _hw(args) -> int:
    from mlab import hw  # imports this module
    try:
        if args.op == "set" and args.value is None:
            raise hw.HwError("hw set needs <path> and <value>")
        if args.op == "get" and args.value is not None:
            raise hw.HwError("hw get takes no value")
        topo = load_topology(args.topo)
        if args.op == "set":
            hw.apply(topo, args.platform, args.switch, args.path, args.value)
        else:
            print(json.dumps(hw.get(topo, args.platform, args.switch, args.path)))
    except hw.HwError as e:
        print(f"mlab: {e}", file=sys.stderr)
        return 2
    return 0


def add_sai_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("switch")
    sp.add_argument("op", choices=("tables", "log", "capacity"))
    sp.add_argument("value", nargs="?", help="capacity only: the TCAM size in routes")
    sp.add_argument("--tail", type=int, help="log only: how many entries (default 50)")
    sp.add_argument("--topo", required=True)
    sp.add_argument("--platform", choices=platforms(), default="mir")


def _sai(args) -> int:
    from mlab import sai  # imports this module
    try:
        if args.op == "capacity" and args.value is None:
            raise sai.SaiError("sai capacity needs <n>")
        if args.op != "capacity" and args.value is not None:
            raise sai.SaiError(f"sai {args.op} takes no value")
        if args.op != "log" and args.tail is not None:
            raise sai.SaiError("--tail is for log")
        topo = load_topology(args.topo)
        if args.op == "tables":
            print(json.dumps(sai.tables(topo, args.platform, args.switch), indent=2))
        elif args.op == "log":
            tail = 50 if args.tail is None else args.tail
            for entry in sai.log(topo, args.platform, args.switch, tail):
                print(json.dumps(entry))
        else:
            try:
                n = int(args.value)
            except ValueError:
                n = args.value  # set_capacity refuses it, after the platform check
            sai.set_capacity(topo, args.platform, args.switch, n)
    except sai.SaiError as e:
        print(f"mlab: {e}", file=sys.stderr)
        return 2
    return 0


def add_exp_args(ep: argparse.ArgumentParser) -> None:
    """Arguments of `mlab exp` (also `python -m mlab.exp`)."""
    ep.add_argument("name")
    ep.add_argument("--platform", choices=platforms(), required=True)
    ep.add_argument("--topo")
    ep.add_argument("--quick", action="store_true")
    ep.add_argument("--vpp-poll-sleep", type=parse_poll_sleep, default=argparse.SUPPRESS,
                    metavar="{N|unset}",
                    help="VPP-based platforms only: unix poll-sleep-usec (default: the decided value)")
    ep.add_argument("--host-tx-offload", action="store_true", default=argparse.SUPPRESS,
                    help="vpp_txoff only: keep TX checksum offload on the host veths")
    ep.add_argument("--out", default=argparse.SUPPRESS, metavar="DIR",
                    help="results root (default docs/results): the run goes to DIR/<exp>/<platform>/<stamp>/")


def parse_poll_sleep(text: str) -> int | None:
    """argparse type for --vpp-poll-sleep: "unset" -> None (stock VPP), else microseconds."""
    if text == "unset":
        return None
    try:
        return int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer or 'unset', got {text!r}") from None


def _accepts(fn, name: str) -> bool:
    ps = inspect.signature(fn).parameters
    return name in ps or any(p.kind is p.VAR_KEYWORD for p in ps.values())


def _exp(args) -> int:
    from mlab import exp
    mod = exp.REGISTRY.get(args.name)
    if mod is None:
        print(f"mlab: unknown experiment {args.name!r} "
              f"(known: {', '.join(sorted(exp.REGISTRY)) or 'none'})", file=sys.stderr)
        return 2
    kw = {}
    if hasattr(args, "vpp_poll_sleep"):
        if is_vpp_based(args.platform):
            kw["poll_sleep_usec"] = args.vpp_poll_sleep
        else:
            print(f"mlab: --vpp-poll-sleep ignored on {args.platform} (not VPP-based)",
                  file=sys.stderr)
    if hasattr(args, "host_tx_offload"):
        if not _accepts(mod.run, "host_tx_offload"):
            print(f"mlab: --host-tx-offload is not an option of {args.name}", file=sys.stderr)
            return 2
        kw["host_tx_offload"] = True
    if hasattr(args, "out"):
        kw["results_root"] = Path(args.out)
    out = mod.run(args.platform, args.topo, args.quick, **kw)
    print(out)
    return _exp_rc(out)


def _exp_rc(out) -> int:
    """0 unless the run's summary says status "error" (then 1, with its error on stderr)."""
    try:
        s = json.loads((Path(out) / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return 0
    if isinstance(s, dict) and s.get("status") == "error":
        print(f"mlab: run failed: {s.get('error', 'status error')}", file=sys.stderr)
        return 1
    if isinstance(s, dict) and s.get("status") == "partial":
        print("mlab: run finished with status partial (some measurements failed)", file=sys.stderr)
    return 0


def _dispatch(args) -> int:
    if args.cmd == "hw":
        return _hw(args)
    if args.cmd == "sai":
        return _sai(args)
    if args.cmd == "exp":
        return _exp(args)
    if args.cmd == "destroy" and args.all:
        destroy_all()
        return 0
    if args.cmd == "status" and not args.topo:
        st = status_all()
        if args.platform:
            st["containers"] = [c for c in st["containers"] if c["platform"] == args.platform]
        if args.json:
            print(json.dumps(st))
        elif not st["containers"] and not st["veths"]:
            print("nothing deployed")
        else:
            for c in st["containers"]:
                print(f"{c['role'] or 'container'} {c['name']}: {c['state']} "
                      f"(topo {c['topo']}, platform {c['platform']})")
            for link in st["veths"]:
                print(f"veth {link}")
        return 0
    topo = load_topology(args.topo)
    if args.cmd == "deploy":
        timings = deploy(topo, args.platform, host_tx_offload=args.host_tx_offload)
        if args.timings:
            with open(args.timings, "w", encoding="utf-8") as f:
                json.dump(timings, f)
    elif args.cmd == "destroy":
        destroy(topo, args.platform)
    else:
        st = status(topo, args.platform)
        if args.json:
            print(json.dumps(st))
        else:
            for kind, d in st.items():
                for n, s in d.items():
                    print(f"{LABEL[kind]} {n}: {s}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
