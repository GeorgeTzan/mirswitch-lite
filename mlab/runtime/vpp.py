"""SONiC-VPP runtime: one mlab-sonic-vpp container per switch, AF_PACKET ports.

Mirrors what sonic-platform-vpp's start_sonic_vpp.sh does for veth-only ports,
without running the script:

- The script parks the veths in a helper `<name>-nss` container running
  k8s.gcr.io/pause (an image the lab does not have) and starts docker-sonic-vpp
  with `--network container:<name>-nss`. Here the switch container owns its
  netns (`--network none`), like the vs runtime: one container per switch, and
  `docker rm -f` cleans it up (the script's `stop` would leave the nss behind).
- Same `docker run -e` set as the script for a veth-only port list (DPDK off,
  so vpp_init.sh makes each listed veth a VPP AF_PACKET `host-interface`), and
  start_sonic.sh maps VPP_DPDK_PORTS left to right onto Ethernet0, 1, 2, ...
- The veths are renamed eth1..N inside (the script keeps host names). start.sh
  keeps only the hwsku lanemap.ini/port_config.ini lines whose eth* link exists,
  and saivpp finds a port's VPP interface through port_config.ini (lanes ->
  name) then sonic_vpp_ifmap.ini (name -> host-<veth>). With non-eth names
  port_config.ini ends up empty and no router interface can be created.
- The image's port_config.ini is Force10-S6000's (Ethernet0, 4, 8, ...), which
  disagrees with the Ethernet0, 1, 2 names it generates from its own
  platform.json. mlab writes a port_config.ini.orig from the PORT table it
  deploys (start.sh filters .orig and leaves an existing one alone), so all
  three of PORT, port_config.ini and sonic_vpp_ifmap.ini agree.

Boot is gated like vs. start_sonic.sh trims platform.json/hwsku.json to
SONIC_NUM_PORTS and, when it trims, deletes /etc/sonic/config_db.json so that
start.sh would fall back to a default config. So mlab stages the config
elsewhere and the gated entrypoint runs start_sonic.sh with one line added: copy
the staged config into place right before its final `exec supervisord`. start.sh
then merges it into CONFIG_DB and renders bgpd.conf/zebra.conf from CONFIG_DB
(unlike vs, the vpp start.sh does that itself). No `config reload` (it drives
systemd, which the container does not have).

Image-level upstream defects (stale BGP templates, missing VPP plugins) are fixed
in lab/images/sonic-vpp/Dockerfile, built on deploy as mlab-sonic-vpp.
"""
from __future__ import annotations

import os

from mlab.configgen import port_config_ini
from mlab.runtime import base
from mlab.topo import Switch

GATE = "/tmp/mlab-go"
STAGED_CONFIG = "/etc/sonic/mlab_config_db.json"
START_SONIC = "/usr/local/bin/start_sonic.sh"
PATCHED_START = "/tmp/mlab-start_sonic.sh"
SUPERVISORD_EXEC = "exec /usr/local/bin/supervisord"
HWSKU_DIR = "/usr/share/sonic/device/x86_64-kvm_x86_64-r0/Force10-S6000"
STARTUP_TMPL = "/etc/vpp/startup.conf.tmpl"
POLL_SLEEP_ENV = "MLAB_VPP_POLL_SLEEP_USEC"
# VPP unix { poll-sleep-usec } for every deployed switch; None = stock VPP (busy poll).
# Chosen from 3-trial medians of idle CPU and throughput.
DEFAULT_POLL_SLEEP_USEC: int | None = 100
# Per-switch host memory for ram_check, in MB (MiB, as MemAvailable is read). Measured by E3 at
# host level ((MemTotal - MemAvailable) idle delta / switches) in docs/results/e3_scale/vpp/
# 20261203T014636Z/summary.json, sizes[*].host_used_mib.idle_median_delta / n_switches:
# 1127 (2x2) .. 1409 (4x4) .. 1434 (4x6, already under swap) MiB, hosts included. docker stats and
# cgroup memory.peak (812-825 MiB) undercount it.
# The mir platform inherits it.
MEM_ESTIMATE_MB = 1450
# IPv6. A port's unresolved next hop is punted to the kernel (glean redirect),
# and the kernel only sends the neighbour solicitation if it forwards IPv6. A new Docker
# netns has IPv4 forwarding on and IPv6 forwarding off, so routed IPv6 to a host never
# resolved. Turning it on alone duplicated every IPv6 packet: with AF_PACKET (not DPDK)
# the kernel also receives each frame on the raw veth (eth*) and routed a second copy
# through the taps. So IPv6 is off on the raw veths (the kernel ignores IPv6 there, as it
# would on a DPDK-owned NIC); VPP's AF_PACKET socket still gets every frame.
SYSCTLS = ("net.ipv6.conf.all.forwarding=1", "net.ipv6.conf.default.forwarding=1")


def raw_port_ipv6_off(ports: list[str]) -> str:
    """Shell command: IPv6 off on the raw veths (before the boot, so no address is made)."""
    return " && ".join(f"sysctl -q -w net.ipv6.conf.{p}.disable_ipv6=1" for p in ports)


DOCKERFILE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "lab", "images", "sonic-vpp")


def env(ports: list[str]) -> dict[str, str]:
    """start_sonic_vpp.sh's `docker run -e` set for a veth-only port list."""
    return {
        "VPP_DPDK_PORTS": ",".join(ports),
        "SONIC_NUM_PORTS": str(len(ports)),
        "DPDK_DISABLE": "y",        # the script sets it when no port is a PCI device
        "VPP_CONF_DB": "",
        "NO_LINUX_NL": "y",         # script default
        "SONIC_EXT_CONFIG": "",
        "VPP_DEFAULT_RX_MODE": "",  # empty -> vpp_init.sh default (adaptive)
        "IP_VALIDATE_CONFIG": "",
    }


def gated_entrypoint(before_supervisord: str = "") -> list[str]:
    """argv after the image name: wait for GATE, then run the image's start_sonic.sh
    with the staged config copied into place just before it execs supervisord.
    The grep makes a changed start_sonic.sh fail the boot instead of booting
    without our config. `before_supervisord` (a shell command, no `|`) runs after the
    copy, still before supervisord (mir sets the MAC there); its failure stops the boot."""
    if "|" in before_supervisord:
        raise ValueError("before_supervisord must not contain '|' (sed delimiter)")
    cp = f"cp {STAGED_CONFIG} /etc/sonic/config_db.json"
    hook = f" \\&\\& {before_supervisord}" if before_supervisord else ""
    patch = f"s|^{SUPERVISORD_EXEC}$|{cp}{hook} \\&\\& {SUPERVISORD_EXEC}|"
    check = f"{cp} && {before_supervisord}" if before_supervisord else f"cp {STAGED_CONFIG}"
    # poll-sleep-usec goes into the template's unix { } section (vpp_init.sh renders
    # startup.conf from it) only when the env var is set; unset leaves stock VPP.
    # The grep fails the boot if the anchor line ("  nodaemon") has gone.
    poll = (f'if [ -n "${POLL_SLEEP_ENV}" ]; then '
            f'sed -i "s|^  nodaemon\\$|  nodaemon\\n  poll-sleep-usec ${POLL_SLEEP_ENV}|" {STARTUP_TMPL} '
            f"&& grep -q '^  poll-sleep-usec ' {STARTUP_TMPL}; fi")
    steps = [
        f"until [ -e {GATE} ]; do sleep 0.2; done",
        poll,
        f"sed '{patch}' {START_SONIC} > {PATCHED_START}",
        f"grep -q '^{check}' {PATCHED_START}",
        f"exec /bin/bash {PATCHED_START}",
    ]
    return ["-c", " && ".join(steps)]


class VppRuntime:
    platform = "vpp"
    vpp_based = True  # VPP main loop: takes poll_sleep_usec (subclasses such as mir inherit it)
    mem_estimate_mb = MEM_ESTIMATE_MB
    image = "mlab-sonic-vpp:latest"

    def __init__(self, topo_name: str = "fab", poll_sleep_usec: int | None = None) -> None:
        self.topo_name = topo_name
        self.poll_sleep_usec = poll_sleep_usec

    @classmethod
    def default_poll_sleep_usec(cls) -> int | None:
        """The recorded default (read at call time, so tests and subclasses can change it)."""
        return DEFAULT_POLL_SLEEP_USEC

    def container_name(self, node: str) -> str:
        return f"{self.topo_name}-{self.platform}-{node}"

    def prepare(self) -> None:
        """Build mlab-sonic-vpp from docker-sonic-vpp (layer-cached: a no-op unless
        the base image or the Dockerfile changed)."""
        base.docker("build", "-q", "-t", self.image, DOCKERFILE_DIR)

    def entrypoint(self) -> list[str]:
        """argv after the image name (the gated boot)."""
        return gated_entrypoint()

    def check_switch(self, sw: Switch) -> None:
        """Raise before anything is started if `sw` cannot run on this platform."""

    def stage(self, name: str, sw: Switch, ifaces: list[str], config: dict) -> None:
        """Files the boot reads, copied in while the container waits at the gate."""
        base.copy_text(name, port_config_ini(config["PORT"]),
                       f"{HWSKU_DIR}/port_config.ini.orig")
        base.copy_config(name, config, STAGED_CONFIG)

    def start_switch(self, sw: Switch, ifaces: list[str], config: dict) -> None:
        self.check_switch(sw)
        name = self.container_name(sw.name)
        ports = [f"eth{i + 1}" for i in range(len(ifaces))]
        envs = env(ports)
        if self.poll_sleep_usec is not None:
            envs[POLL_SLEEP_ENV] = str(int(self.poll_sleep_usec))
        envargs = [a for k, v in envs.items() for a in ("-e", f"{k}={v}")]
        sysctl = [a for s in SYSCTLS for a in ("--sysctl", s)]
        base.docker("run", "-d", "--init", "--privileged", "--name", name,
                    *base.labels(self.topo_name, self.platform, "switch"),
                    "--hostname", sw.name, "--network", "none", *envargs, *sysctl,
                    "--entrypoint", "/bin/sh", self.image, *self.entrypoint())
        pid = base.container_pid(name)
        for host_if, port in zip(ifaces, ports):
            base.move_iface(pid, host_if, port)
        base.docker("exec", name, "sh", "-c", raw_port_ipv6_off(ports))
        self.stage(name, sw, ifaces, config)
        base.docker("exec", name, "touch", GATE)
        base.wait_config_db(name)

    def stop_switch(self, name: str) -> None:
        """`name` is the full container name."""
        base.docker("rm", "-f", name, check=False)

    def exec(self, name: str, cmd: str) -> str:
        return base.sonic_exec(name, cmd)
