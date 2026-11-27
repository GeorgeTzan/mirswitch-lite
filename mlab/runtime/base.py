"""Runtime protocol plus helpers shared by the SONiC runtimes."""
from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Protocol

from mlab import _sh
from mlab.topo import Switch


class Runtime(Protocol):
    platform: str
    # True for runtimes that run VPP's main loop: they take poll_sleep_usec as the second
    # constructor argument and provide default_poll_sleep_usec() (see mlab.runtime).
    vpp_based: bool
    mem_estimate_mb: int
    image: str

    def prepare(self) -> None: ...
    def start_switch(self, sw: Switch, ifaces: list[str], config: dict) -> None: ...
    def stop_switch(self, name: str) -> None: ...
    def exec(self, name: str, cmd: str) -> str: ...


# Every container mlab starts carries these labels, so `mlab status` / `mlab destroy --all` find
# it whatever topology file it came from.
LABEL_TOPO = "mlab.topo"
LABEL_PLATFORM = "mlab.platform"
LABEL_ROLE = "mlab.role"
LABEL_KEYS = (LABEL_TOPO, LABEL_PLATFORM, LABEL_ROLE)


def labels(topo_name: str, platform: str, role: str) -> list[str]:
    """`docker run` arguments labelling a container as part of an mlab deployment."""
    return ["--label", f"{LABEL_TOPO}={topo_name}", "--label", f"{LABEL_PLATFORM}={platform}",
            "--label", f"{LABEL_ROLE}={role}"]


def docker(*args: str, check: bool = True) -> str:
    return _sh.run(_sh.priv(["docker", *args]), check=check)


def container_pid(name: str) -> str:
    return docker("inspect", "-f", "{{.State.Pid}}", name).strip()


def move_iface(pid: str, host_if: str, new_name: str) -> None:
    _sh.run(_sh.priv(["ip", "link", "set", host_if, "netns", pid, "name", new_name]))


def wait_ready(name: str, tries: int = 60) -> None:
    """Wait until redis inside the switch container answers."""
    for i in range(tries):
        try:
            docker("exec", name, "redis-cli", "ping")
            return
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2)


def copy_config(name: str, config: dict, dest: str = "/etc/sonic/config_db.json") -> None:
    """Write config as `dest` (default /etc/sonic/config_db.json) inside the container.

    No `config reload` afterwards on either platform: it drives systemd, which the
    single-container images do not have, so the runtimes gate boot instead.
    """
    copy_text(name, json.dumps(config, indent=2), dest)


def copy_text(name: str, text: str, dest: str) -> None:
    """Write `text` (UTF-8, LF line ends) as file `dest` inside the container."""
    copy_bytes(name, text.encode("utf-8"), dest)


def copy_bytes(name: str, data: bytes, dest: str) -> None:
    """Write `data` as file `dest` (mode 0644) inside the container."""
    fd, path = tempfile.mkstemp()
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(path, 0o644)
        docker("cp", path, f"{name}:{dest}")
    finally:
        os.unlink(path)


def wait_config_db(name: str, tries: int = 90) -> None:
    """Wait until start.sh has loaded config_db.json (CONFIG_DB_INITIALIZED=1). A container
    that has exited (a stopped boot) fails at once, with the tail of its log."""
    for i in range(tries):
        out = docker("exec", name, "sonic-db-cli", "CONFIG_DB", "GET",
                     "CONFIG_DB_INITIALIZED", check=False)
        if out.strip() == "1":
            return
        running = docker("inspect", "-f", "{{.State.Running}}", name, check=False)
        if running.strip() == "false":
            # `docker logs` replays the container's stderr (the boot's error) on stderr
            tail = _sh.run(_sh.priv(["sh", "-c", 'docker logs --tail 15 "$1" 2>&1', "sh", name]),
                           check=False)
            raise TimeoutError(f"{name}: container exited during boot; last log lines: "
                               f"{tail.strip() or '(none)'}")
        if i == tries - 1:
            raise TimeoutError(f"{name}: CONFIG_DB not initialized after {tries * 2}s")
        time.sleep(2)


def sonic_exec(name: str, cmd: str) -> str:
    return docker("exec", name, "sh", "-c", cmd)


BFD_CONF = "/etc/frr/mlab-bfd.conf"
# Neither image runs bfdd (vs /etc/frr/daemons: bfdd=no; no supervisord program on either).
# Same command bgpcfgd's BfdMgr uses to start it.
START_BFDD = "pgrep -x bfdd >/dev/null || /usr/lib/frr/bfdd -A 127.0.0.1 -d"


def bgp_peers(summary_json: str) -> set[str]:
    """Configured neighbor addresses (any state) in vtysh `show bgp summary json`."""
    try:
        s = json.loads(summary_json)
    except ValueError:
        return set()
    if not isinstance(s, dict):
        return set()
    return {p for v in s.values() if isinstance(v, dict) and isinstance(v.get("peers"), dict)
            for p in v["peers"]}


def enable_bfd(name: str, fragment: str, neighbors, tries: int = 150) -> None:
    """Start bfdd in switch `name` and apply the FRR `fragment` (configgen.frr_bfd_conf).
    Waits until bgpcfgd has created every one of `neighbors` in bgpd first: `neighbor X bfd`
    fails for a neighbor that does not exist yet."""
    want = set(neighbors)
    for i in range(tries):
        if want <= bgp_peers(docker("exec", name, "vtysh", "-c", "show bgp summary json",
                                    check=False)):
            break
        if i == tries - 1:
            raise TimeoutError(f"{name}: BGP neighbors {sorted(want)} not configured after "
                               f"{tries * 2}s")
        time.sleep(2)
    docker("exec", name, "sh", "-c", START_BFDD)
    copy_text(name, fragment, BFD_CONF)
    docker("exec", name, "vtysh", "-f", BFD_CONF)
