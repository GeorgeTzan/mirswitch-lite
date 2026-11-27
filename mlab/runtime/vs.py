"""SONiC-VS runtime: plain privileged container, ifaces moved into its netns.

docker-sonic-vs's start.sh trims port_config.ini/lanemap.ini to the eth* links
present when it runs and merges /etc/sonic/config_db.json into CONFIG_DB. So the
container starts parked on a gate file: mlab moves the veths in and copies the
config first, then opens the gate and supervisord boots SONiC with both in place.
No `config reload` (it drives systemd, which the container does not have).
"""
from __future__ import annotations

from mlab.runtime import base
from mlab.topo import Switch

GATE = "/tmp/mlab-go"
SUPERVISORD = "/usr/local/bin/supervisord"
# The image's supervisord.conf runs `bgpd ... %(ENV_BGPD_GRACEFUL_RESTART_ARG)s`;
# without the variable supervisord refuses to start at all. Empty = FRR default.
ENV = ("BGPD_GRACEFUL_RESTART_ARG=",)
# vs forwards in the container's kernel. A new Docker network namespace has IPv4
# forwarding on but IPv6 forwarding off, and docker-sonic-vs does not turn it on
# (its /etc/sysctl.conf line is commented out), so routed IPv6 was dropped.
SYSCTLS = ("net.ipv6.conf.all.forwarding=1", "net.ipv6.conf.default.forwarding=1")
# bgpcfgd only pushes per-peer templates (peer groups, neighbors). The global part
# (router-id, `network` for Loopback0 and VLAN subnets, maximum-paths) comes from
# bgpd/gen_bgpd.conf.j2, which docker-fpm-frr's docker_init.sh renders into
# /etc/frr/bgpd.conf before bgpd starts. docker-sonic-vs has no such step, so do
# it here while the container is still gated, from the same init_cfg.json +
# config_db.json merge that start.sh loads into CONFIG_DB. init_cfg.json does not
# exist before boot, so generate it with start.sh's own command first (start.sh
# regenerates the identical file when it runs).
INIT_CFG = ("SYSTEM_MAC_ADDRESS=$(ip link show eth0 2>/dev/null | grep ether | awk '{print $2}'); "
            "sonic-cfggen -t /usr/share/sonic/templates/init_cfg.json.j2 "
            "-a \"{\\\"system_mac\\\": \\\"$SYSTEM_MAC_ADDRESS\\\", "
            "\\\"switch_type\\\": \\\"switch\\\"}\" > /etc/sonic/init_cfg.json")
RENDER_BGPD = (f"{INIT_CFG} && cd /usr/share/sonic/templates && "
               "sonic-cfggen -j /etc/sonic/init_cfg.json -j /etc/sonic/config_db.json "
               "-y /etc/sonic/constants.yml "
               "-t bgpd/gen_bgpd.conf.j2 > /etc/frr/bgpd.conf && "
               "chown frr:frr /etc/frr/bgpd.conf")


def gated_entrypoint() -> list[str]:
    """argv after the image name: wait for GATE, then exec the image's supervisord."""
    return ["-c", f"until [ -e {GATE} ]; do sleep 0.2; done; exec {SUPERVISORD}"]


class VsRuntime:
    platform = "vs"
    vpp_based = False
    # cgroup memory.peak per switch over boot + 60 s idle + 30 s iperf3
    # (2026-12-02): 271-281 MiB.
    # Estimate = highest peak (281) + 25 %.
    mem_estimate_mb = 352
    image = "docker-sonic-vs:a6e63eae4"  # pinned tag, see build/sonic/PINNED

    def __init__(self, topo_name: str = "fab") -> None:
        self.topo_name = topo_name

    def container_name(self, node: str) -> str:
        return f"{self.topo_name}-{self.platform}-{node}"

    def prepare(self) -> None:
        """Nothing to build: docker-sonic-vs runs as is."""

    def start_switch(self, sw: Switch, ifaces: list[str], config: dict) -> None:
        name = self.container_name(sw.name)
        env = [a for e in ENV for a in ("-e", e)]
        sysctl = [a for s in SYSCTLS for a in ("--sysctl", s)]
        base.docker("run", "-d", "--privileged", "--name", name,
                    *base.labels(self.topo_name, self.platform, "switch"), "--hostname", sw.name,
                    "--network", "none", *env, *sysctl, "--entrypoint", "/bin/sh",
                    self.image, *gated_entrypoint())
        pid = base.container_pid(name)
        for i, host_if in enumerate(ifaces):
            # No `ip link set up`: SONiC (vs SAI) brings eth* up itself once the
            # port is admin up in CONFIG_DB (checked on the real image).
            base.move_iface(pid, host_if, f"eth{i + 1}")
        base.copy_config(name, config)
        base.docker("exec", name, "sh", "-c", RENDER_BGPD)
        base.docker("exec", name, "touch", GATE)
        base.wait_config_db(name)

    def stop_switch(self, name: str) -> None:
        """`name` is the full container name."""
        base.docker("rm", "-f", name, check=False)

    def exec(self, name: str, cmd: str) -> str:
        return base.sonic_exec(name, cmd)
