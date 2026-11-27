import json
from pathlib import Path
from unittest import mock

import pytest

from mlab import _sh, cli
from mlab.configgen import config_db
from mlab.runtime import get_runtime, vpp, vs
from mlab.topo import load_topology

TOPO = "lab/topo/fabric.yml"


@pytest.fixture
def rec():
    calls = []

    def fake(argv, check=True):
        if argv and argv[0] == "sudo":
            argv = argv[1:]
        calls.append(list(argv))
        if argv[:2] == ["docker", "inspect"] and "{{.State.Pid}}" in argv:
            return "4242\n"
        if "sonic-db-cli" in argv:  # CONFIG_DB_INITIALIZED
            return "1\n"
        return ""

    with mock.patch("mlab._sh.run", side_effect=fake), \
            mock.patch("mlab.runtime.base.time.sleep"):
        yield calls


def sw(topo, name):
    return next(s for s in topo.switches if s.name == name)


def test_deploy_refuses_when_ram_short(rec):
    topo = load_topology(TOPO)
    with mock.patch("mlab.cli._available_mb", return_value=5700):  # < 5800
        with pytest.raises(SystemExit) as e:
            cli.deploy(topo, "vpp")
    assert "need 5800 MB" in str(e.value)  # 4 switches x 1450 (vpp.MEM_ESTIMATE_MB)


def test_deploy_calls_destroy_first(rec):
    topo = load_topology(TOPO)
    with mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000):
        cli.deploy(topo, "vs")
    assert rec[0][:2] == ["docker", "ps"]  # look before removing
    assert any(c[:3] == ["docker", "rm", "-f"] for c in rec)
    first_create = next(i for i, c in enumerate(rec) if c[:3] == ["ip", "link", "add"])
    assert any(c[:3] == ["ip", "-o", "link"] for c in rec[:first_create])
    assert not any(c[:3] == ["docker", "run", "-d"] for c in rec[:first_create])
    assert any(c[:3] == ["docker", "run", "-d"] for c in rec[first_create:])


def test_vs_start_switch_moves_ifaces_in_order(rec):
    topo = load_topology(TOPO)
    rt = get_runtime("vs", "fab")
    rt.start_switch(sw(topo, "leaf1"), ["fab00b", "fab02b"], {"PORT": {}})
    moves = [c for c in rec if c[:3] == ["ip", "link", "set"] and "netns" in c]
    assert moves == [
        ["ip", "link", "set", "fab00b", "netns", "4242", "name", "eth1"],
        ["ip", "link", "set", "fab02b", "netns", "4242", "name", "eth2"],
    ]
    assert not any("reload" in c for c in rec)


def test_vs_start_switch_gates_boot_until_ifaces_and_config_are_in(rec):
    """start.sh trims ports to the eth* present and loads config_db.json once, at boot."""
    topo = load_topology(TOPO)
    rt = get_runtime("vs", "fab")
    rt.start_switch(sw(topo, "leaf1"), ["fab00b", "fab02b"], {"PORT": {}})
    run = next(c for c in rec if c[:3] == ["docker", "run", "-d"])
    assert run[run.index("--entrypoint") + 1] == "/bin/sh"
    assert "BGPD_GRACEFUL_RESTART_ARG=" in run  # supervisord.conf needs it to exist
    assert run[run.index("--hostname") + 1] == "leaf1"
    assert "exec /usr/local/bin/supervisord" in run[-1] and vs.GATE in run[-1]
    sysctls = [run[i + 1] for i, a in enumerate(run) if a == "--sysctl"]
    assert sysctls == list(vs.SYSCTLS)  # the kernel is vs's data plane: IPv6 must forward

    gate = rec.index(["docker", "exec", "fab-vs-leaf1", "touch", vs.GATE])
    last_move = max(i for i, c in enumerate(rec) if "netns" in c)
    cp = next(i for i, c in enumerate(rec) if c[:2] == ["docker", "cp"])
    render = next(i for i, c in enumerate(rec) if c[-1] == vs.RENDER_BGPD)
    assert rec[cp][-1] == "fab-vs-leaf1:/etc/sonic/config_db.json"
    assert last_move < gate and cp < render < gate
    wait = next(i for i, c in enumerate(rec) if "sonic-db-cli" in c)
    assert wait > gate


def test_vs_render_bgpd_uses_sonic_template():
    assert "bgpd/gen_bgpd.conf.j2" in vs.RENDER_BGPD
    # same merge start.sh loads into CONFIG_DB, init_cfg first so config_db wins
    assert "-j /etc/sonic/init_cfg.json -j /etc/sonic/config_db.json" in vs.RENDER_BGPD
    assert "init_cfg.json.j2" in vs.RENDER_BGPD
    assert vs.RENDER_BGPD.index("> /etc/sonic/init_cfg.json") < \
        vs.RENDER_BGPD.index("-j /etc/sonic/init_cfg.json")
    assert "> /etc/frr/bgpd.conf" in vs.RENDER_BGPD


def test_wait_config_db_times_out(rec):
    from mlab.runtime import base
    with mock.patch("mlab.runtime.base.docker", return_value="\n"):
        with pytest.raises(TimeoutError):
            base.wait_config_db("x", tries=3)


# --- vpp runtime (fixes found against docker-sonic-vpp ba7ae9b) ---

def _vpp_leaf1(rec):
    topo = load_topology(TOPO)
    rt = get_runtime("vpp", "fab")
    cfg = config_db(topo, "leaf1", "vpp")
    rt.start_switch(sw(topo, "leaf1"), ["fab00b", "fab02b", "fab04a"], cfg)
    return rt


def test_vpp_start_switch_runs_image_directly_with_script_env(rec):
    """No start_sonic_vpp.sh (it needs k8s.gcr.io/pause); same -e set it passes."""
    _vpp_leaf1(rec)
    run = next(c for c in rec if c[:3] == ["docker", "run", "-d"])
    assert run[run.index("--network") + 1] == "none"
    assert run[run.index("--hostname") + 1] == "leaf1"
    assert "--privileged" in run and "--init" in run
    assert run[run.index("--entrypoint") + 1] == "/bin/sh"
    assert "mlab-sonic-vpp:latest" in run
    envs = {run[i + 1].split("=", 1)[0]: run[i + 1].split("=", 1)[1]
            for i, a in enumerate(run) if a == "-e"}
    assert envs["VPP_DPDK_PORTS"] == "eth1,eth2,eth3"
    assert envs["SONIC_NUM_PORTS"] == "3"
    assert envs["DPDK_DISABLE"] == "y" and envs["NO_LINUX_NL"] == "y"
    assert not any("start_sonic_vpp.sh" in a for c in rec for a in c)


def test_vpp_ipv6_forwards_but_not_on_raw_veths(rec):
    """IPv6 forwarding on (glean punts need it), IPv6 off on the AF_PACKET veths (else the
    kernel routes a second copy of each frame), set before the boot gate opens."""
    _vpp_leaf1(rec)
    run = next(c for c in rec if c[:3] == ["docker", "run", "-d"])
    assert [run[i + 1] for i, a in enumerate(run) if a == "--sysctl"] == list(vpp.SYSCTLS)
    off = rec.index(["docker", "exec", "fab-vpp-leaf1", "sh", "-c",
                     vpp.raw_port_ipv6_off(["eth1", "eth2", "eth3"])])
    last_move = max(i for i, c in enumerate(rec) if "netns" in c)
    gate = rec.index(["docker", "exec", "fab-vpp-leaf1", "touch", vpp.GATE])
    assert last_move < off < gate
    assert vpp.raw_port_ipv6_off(["eth1", "eth2"]) == (
        "sysctl -q -w net.ipv6.conf.eth1.disable_ipv6=1 && "
        "sysctl -q -w net.ipv6.conf.eth2.disable_ipv6=1")
    assert not any("reload" in c for c in rec)


def test_vpp_ifaces_renamed_eth_in_port_order(rec):
    """start.sh keeps only lanemap/port_config lines whose eth* link exists."""
    _vpp_leaf1(rec)
    moves = [c for c in rec if c[:3] == ["ip", "link", "set"] and "netns" in c]
    assert [m[-1] for m in moves] == ["eth1", "eth2", "eth3"]
    assert [m[3] for m in moves] == ["fab00b", "fab02b", "fab04a"]


def test_vpp_gate_opens_after_ifaces_port_config_and_staged_config(rec):
    _vpp_leaf1(rec)
    gate = rec.index(["docker", "exec", "fab-vpp-leaf1", "touch", vpp.GATE])
    last_move = max(i for i, c in enumerate(rec) if "netns" in c)
    cps = {c[-1]: i for i, c in enumerate(rec) if c[:2] == ["docker", "cp"]}
    pc = cps[f"fab-vpp-leaf1:{vpp.HWSKU_DIR}/port_config.ini.orig"]
    staged = cps[f"fab-vpp-leaf1:{vpp.STAGED_CONFIG}"]
    assert last_move < gate and pc < gate and staged < gate
    # not /etc/sonic/config_db.json: start_sonic.sh deletes that one when it trims
    assert "fab-vpp-leaf1:/etc/sonic/config_db.json" not in cps
    wait = next(i for i, c in enumerate(rec) if "sonic-db-cli" in c)
    assert wait > gate


def test_vpp_entrypoint_copies_staged_config_right_before_supervisord():
    cmd = vpp.gated_entrypoint()[1]
    assert cmd.startswith(f"until [ -e {vpp.GATE} ]")
    assert vpp.START_SONIC in cmd and cmd.endswith(f"exec /bin/bash {vpp.PATCHED_START}")
    assert f"cp {vpp.STAGED_CONFIG} /etc/sonic/config_db.json" in cmd
    # patch result is checked, so a changed start_sonic.sh fails loudly
    assert f"grep -q '^cp {vpp.STAGED_CONFIG}' {vpp.PATCHED_START}" in cmd


def test_vpp_prepare_builds_derived_image(rec):
    get_runtime("vpp", "fab").prepare()
    build = next(c for c in rec if c[:2] == ["docker", "build"])
    assert build[build.index("-t") + 1] == "mlab-sonic-vpp:latest"
    assert build[-1].replace("\\", "/").endswith("lab/images/sonic-vpp")


def test_vpp_dockerfile_fixes_templates_and_plugins():
    text = (Path(vpp.DOCKERFILE_DIR) / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG BASE=docker-sonic-vpp:a6e63eae4-ba7ae9b" in text
    assert "ARG FRR_TEMPLATES=docker-sonic-vs:a6e63eae4" in text
    assert ":latest" not in text  # pinned tags only (build/sonic/PINNED)
    assert "COPY --from=frr /usr/share/sonic/templates/bgpd/" in text
    for p in ("policer_plugin.so", "sflow_plugin.so"):
        assert f"grep -q '^\\s*plugin {p} {{ enable }}'" in text


def test_deploy_prepares_runtime_before_links(rec):
    topo = load_topology(TOPO)
    with mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000):
        cli.deploy(topo, "vpp")
    build = next(i for i, c in enumerate(rec) if c[:2] == ["docker", "build"]
                 and "mlab-sonic-vpp:latest" in c)
    first_create = next(i for i, c in enumerate(rec) if c[:3] == ["ip", "link", "add"])
    assert build < first_create


def test_status_json(capsys):
    def fake(argv, check=True):
        if argv[:1] == ["sudo"]:
            argv = argv[1:]
        if "fab-vs-leaf1" in argv:
            return "true\n"
        raise _sh.ShellError(argv, 1, "", "Error: No such object: x")

    with mock.patch("mlab._sh.run", side_effect=fake):
        assert cli.main(["status", "--topo", TOPO, "--platform", "vs", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["switches"]["leaf1"] == "running"
    assert out["switches"]["spine1"] == "missing"
    assert out["hosts"]["h1"] == "missing"


def test_status_propagates_other_docker_errors():
    def fake(argv, check=True):
        raise _sh.ShellError(argv, 1, "", "permission denied")

    with mock.patch("mlab._sh.run", side_effect=fake):
        with pytest.raises(_sh.ShellError):
            cli.status(load_topology(TOPO), "vs")


def test_main_prints_stderr_and_exits_nonzero(capsys):
    def fake(argv, check=True):
        raise _sh.ShellError(argv, 1, "", "sudo: a password is required")

    with mock.patch("mlab._sh.run", side_effect=fake):
        assert cli.main(["status", "--topo", TOPO, "--platform", "vs"]) == 2
    assert "password is required" in capsys.readouterr().err


def test_host_veth_tx_checksum_offload_off_before_move(rec):
    """SONiC-VS forwards host frames in user space and never fills offloaded checksums."""
    topo = load_topology(TOPO)
    with mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000):
        cli.deploy(topo, "vs")
    for h_if in ("fab04b", "fab05b"):  # links 4, 5: leaf:2 <-> h:0, host is side b
        off = rec.index(["ethtool", "-K", h_if, "tx", "off"])
        move = next(i for i, c in enumerate(rec)
                    if c[:4] == ["ip", "link", "set", h_if] and "netns" in c)
        assert off < move


def test_status_treats_lowercase_no_such_as_missing(capsys):
    """Docker 29 says "error: no such object", older ones "Error: No such object"."""
    def fake(argv, check=True):
        raise _sh.ShellError(argv, 1, "", "error: no such object: fab-vs-spine1")

    with mock.patch("mlab._sh.run", side_effect=fake):
        assert cli.main(["status", "--topo", TOPO]) == 0
    out = capsys.readouterr().out
    assert "switch spine1: missing" in out and "host h1: missing" in out


def test_runtime_images_use_pinned_tags():
    """Not mutable :latest: the SONiC images are tagged by their build pins."""
    assert get_runtime("vs").image == "docker-sonic-vs:a6e63eae4"
    pinned = (Path(__file__).resolve().parents[2] / "build" / "sonic" / "PINNED").read_text()
    for tag in ("docker-sonic-vs:a6e63eae4", "docker-sonic-vpp:a6e63eae4-ba7ae9b"):
        assert f"{tag} id=sha256:" in pinned


def _fabric_up(platform_names, links=("fab00a", "fab00b")):
    """A fake _sh.run: these containers exist, these veths are on the host."""
    calls = []

    def fake(argv, check=True):
        if argv and argv[0] == "sudo":
            argv = argv[1:]
        calls.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            return "\n".join(platform_names) + "\n"
        if argv[:3] == ["ip", "-o", "link"]:
            return "".join(f"{i}: {n}@if3: <BROADCAST>\n" for i, n in enumerate(links, 2))
        return ""
    return calls, fake


def test_deploy_ram_check_precedes_teardown_and_leaves_old_fabric(rec):
    """Refused deploy must not touch the running vs fabric."""
    topo = load_topology(TOPO)
    names = [f"fab-vs-{n}" for n in ("leaf1", "leaf2", "spine1", "spine2")]
    calls, fake = _fabric_up(names)
    with mock.patch("mlab._sh.run", side_effect=fake), \
            mock.patch("mlab.cli._available_mb", return_value=100):
        with pytest.raises(SystemExit) as e:
            cli.deploy(topo, "vpp")  # needs 5800; 100 + 4 x 352 freed = 1508
    assert "have 1508 MB" in str(e.value)
    assert not any(c[:3] in (["docker", "rm", "-f"], ["ip", "link", "del"]) for c in calls)


def test_deploy_counts_replaced_fabric_as_freeable(rec, capsys):
    topo = load_topology(TOPO)
    names = [f"fab-vs-{n}" for n in ("leaf1", "leaf2", "spine1", "spine2")]
    calls, fake = _fabric_up(names)
    with mock.patch("mlab._sh.run", side_effect=fake), \
            mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.runtime.base.time.sleep"), \
            mock.patch("mlab.cli._available_mb", return_value=4400):  # + 1408 >= 5800
        # sonic-db-cli poll and pid lookups are not answered by this fake; stop after teardown
        with mock.patch("mlab.cli._ensure_host_image", side_effect=RuntimeError("stop")):
            with pytest.raises(RuntimeError):
                cli.deploy(topo, "vpp")
    assert any(c[:3] == ["docker", "rm", "-f"] for c in calls)


def test_destroy_names_what_it_removes(capsys):
    topo = load_topology(TOPO)
    calls, fake = _fabric_up(["fab-vs-leaf1", "fab-vpp-spine1"])
    with mock.patch("mlab._sh.run", side_effect=fake), \
            mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)):
        cli.destroy(topo)
    err = capsys.readouterr().err
    assert "fab-vs-leaf1" in err and "fab-vpp-spine1" in err
    assert "fab00a" in err and "fab00b" in err


def test_main_prints_one_line_on_topology_error(tmp_path, capsys):
    bad = tmp_path / "bad.yml"
    bad.write_text("")
    assert cli.main(["status", "--topo", str(bad)]) == 2
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1 and err.startswith("mlab: ")
    assert "Traceback" not in err


def test_exp_unknown_name_is_one_line_rc2(capsys):
    assert cli.main(["exp", "nope", "--platform", "vs"]) == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and err[0].startswith("mlab: unknown experiment 'nope'")


def test_exp_runs_registered_module(monkeypatch, tmp_path):
    seen = []

    class Mod:
        @staticmethod
        def run(platform, topo_path, quick):
            seen.append((platform, topo_path, quick))
            return tmp_path

    monkeypatch.setattr("mlab.exp.REGISTRY", {"demo": Mod})
    assert cli.main(["exp", "demo", "--platform", "vpp", "--quick", "--topo", "t.yml"]) == 0
    assert seen == [("vpp", "t.yml", True)]


# --- vpp poll-sleep option ---

def _run_envs(rec):
    run = next(c for c in rec if c[:3] == ["docker", "run", "-d"])
    return [run[i + 1] for i, a in enumerate(run) if a == "-e"]


def test_vpp_env_carries_poll_sleep(rec):
    topo = load_topology(TOPO)
    cfg = config_db(topo, "leaf1", "vpp")
    vpp.VppRuntime("fab", poll_sleep_usec=100).start_switch(
        sw(topo, "leaf1"), ["fab00b", "fab02b", "fab04a"], cfg)
    assert "MLAB_VPP_POLL_SLEEP_USEC=100" in _run_envs(rec)
    rec.clear()
    vpp.VppRuntime("fab", poll_sleep_usec=None).start_switch(
        sw(topo, "leaf1"), ["fab00b", "fab02b", "fab04a"], cfg)
    assert not any(e.startswith("MLAB_VPP_POLL_SLEEP_USEC") for e in _run_envs(rec))


def test_get_runtime_vpp_uses_recorded_default(rec):
    with mock.patch.object(vpp, "DEFAULT_POLL_SLEEP_USEC", 77):
        assert get_runtime("vpp", "fab").poll_sleep_usec == 77
    with mock.patch.object(vpp, "DEFAULT_POLL_SLEEP_USEC", None):
        assert get_runtime("vpp", "fab").poll_sleep_usec is None


def test_vpp_entrypoint_poll_sleep_step_is_env_gated_and_checked():
    cmd = vpp.gated_entrypoint()[1]
    # only when the env var is set; the sed result is grep-checked (loud failure)
    assert 'if [ -n "$MLAB_VPP_POLL_SLEEP_USEC" ]' in cmd
    assert "poll-sleep-usec $MLAB_VPP_POLL_SLEEP_USEC" in cmd
    assert "grep -q '^  poll-sleep-usec '" in cmd
    assert cmd.index("poll-sleep-usec") < cmd.index(f"exec /bin/bash {vpp.PATCHED_START}")


def test_vpp_dockerfile_checks_poll_sleep_anchor():
    text = (Path(vpp.DOCKERFILE_DIR) / "Dockerfile").read_text(encoding="utf-8")
    assert "grep -q '^  nodaemon$' /etc/vpp/startup.conf.tmpl" in text


def test_vpp_recorded_default_poll_sleep_is_the_measured_one():
    # the measurements picked 100 us (medians of 3 trials)
    assert vpp.DEFAULT_POLL_SLEEP_USEC == 100


# --- deploy timings ---



def test_deploy_timings_flag_writes_json(rec, tmp_path):
    out = tmp_path / "t.json"
    with mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000):
        assert cli.main(["deploy", "--topo", TOPO, "--platform", "vs",
                         "--timings", str(out)]) == 0
    assert set(json.loads(out.read_text())) == TIMING_KEYS


TIMING_KEYS = {"destroy_s", "links_s", "nodes_s", "ready_s", "total_s"}


def test_deploy_timing_window_excludes_teardown_and_prepare(rec):
    clock = [1000.0]

    def tick():
        clock[0] += 0.001
        return clock[0]

    def slow_destroy(topo, platform=None):
        clock[0] += 100

    def slow_image():
        clock[0] += 50

    topo = load_topology(TOPO)
    with mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000), \
            mock.patch("mlab.cli.destroy", side_effect=slow_destroy), \
            mock.patch("mlab.cli._ensure_host_image", side_effect=slow_image), \
            mock.patch("mlab.cli.time.monotonic", side_effect=tick):
        t = cli.deploy(topo, "vs")
    assert set(t) == TIMING_KEYS
    assert 100 <= t["destroy_s"] < 101
    assert 0 <= t["links_s"] and 0 <= t["nodes_s"]
    assert t["links_s"] + t["nodes_s"] <= t["total_s"] < 1  # no 100 s teardown, no 50 s build
    assert t["ready_s"] <= t["total_s"]


def test_exp_vpp_poll_sleep_flag(monkeypatch, tmp_path, capsys):
    seen = []

    class Mod:
        @staticmethod
        def run(platform, topo_path, quick, **kw):
            seen.append((platform, kw))
            return tmp_path

    monkeypatch.setattr("mlab.exp.REGISTRY", {"demo": Mod})
    assert cli.main(["exp", "demo", "--platform", "vpp", "--vpp-poll-sleep", "unset"]) == 0
    assert cli.main(["exp", "demo", "--platform", "vpp", "--vpp-poll-sleep", "50"]) == 0
    assert cli.main(["exp", "demo", "--platform", "vpp"]) == 0
    assert cli.main(["exp", "demo", "--platform", "vs", "--vpp-poll-sleep", "50"]) == 0
    assert seen == [("vpp", {"poll_sleep_usec": None}), ("vpp", {"poll_sleep_usec": 50}),
                    ("vpp", {}), ("vs", {})]
    assert "ignored on vs" in capsys.readouterr().err


def _topo22(tmp_path):
    from mlab import topogen
    from mlab.topo import load_topology
    return load_topology(str(topogen.write(topogen.fabric(2, 2), tmp_path / "f.yml")))


def test_ram_check_plain_ok_and_refusal(monkeypatch, tmp_path):
    from mlab import cli
    from mlab.runtime import get_runtime
    topo = _topo22(tmp_path)
    est = get_runtime("vs", topo.name).mem_estimate_mb
    monkeypatch.setattr(cli, "_freeable_mb", lambda t, f: 0)
    monkeypatch.setattr(cli, "existing_containers", lambda t, p=None: [])
    monkeypatch.setattr(cli, "_available_mb", lambda: 4 * est)
    assert cli.ram_check(topo, "vs") == (True, 4 * est, 4 * est)
    monkeypatch.setattr(cli, "_available_mb", lambda: 4 * est - 1)
    assert cli.ram_check(topo, "vs") == (False, 4 * est, 4 * est - 1)


def test_ram_check_freeable_rescues(monkeypatch, tmp_path):
    from mlab import cli
    from mlab.runtime import get_runtime
    topo = _topo22(tmp_path)
    est = get_runtime("vs", topo.name).mem_estimate_mb
    monkeypatch.setattr(cli, "existing_containers", lambda t, p=None: [("vs", "x")])
    monkeypatch.setattr(cli, "_available_mb", lambda: 100)
    monkeypatch.setattr(cli, "_freeable_mb", lambda t, f: 4 * est)
    assert cli.ram_check(topo, "vs") == (True, 4 * est, 100 + 4 * est)


def test_deploy_refuses_with_same_message(monkeypatch, tmp_path):
    import pytest
    from mlab import cli
    topo = _topo22(tmp_path)
    monkeypatch.setattr(cli, "existing_containers", lambda t, p=None: [])
    monkeypatch.setattr(cli, "_available_mb", lambda: 10)
    monkeypatch.setattr(cli, "_freeable_mb", lambda t, f: 5)
    with pytest.raises(SystemExit) as e:
        cli.deploy(topo, "vs")
    assert str(e.value) == ("not enough RAM: need 1408 MB, have 15 MB available"
                            " (incl. 5 MB from the fabric being replaced)")


# --- BFD ---

def test_deploy_enables_bfd_on_every_switch_after_hosts(rec):
    import dataclasses

    from mlab.topo import Bfd
    topo = dataclasses.replace(load_topology(TOPO), bfd=Bfd(100, 3))
    seen = []

    def fake_enable(name, fragment, neighbors):
        seen.append((name, fragment, sorted(neighbors), len(rec)))

    with mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000), \
            mock.patch("mlab.cli.base.enable_bfd", side_effect=fake_enable):
        t = cli.deploy(topo, "vs")
    assert [s[0] for s in seen] == [cli.cname(topo, "vs", s.name) for s in topo.switches]
    leaf1 = next(s for s in seen if s[0].endswith("leaf1"))
    assert leaf1[2] == ["10.0.0.0", "10.0.0.4"] and "bfd profile mlab" in leaf1[1]
    last_host_run = max(i for i, c in enumerate(rec) if c[:3] == ["docker", "run", "-d"])
    assert all(s[3] > last_host_run for s in seen)
    assert set(t) == TIMING_KEYS | {"bfd_s"}


def test_deploy_without_bfd_does_not_touch_bfdd(rec):
    with mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000), \
            mock.patch("mlab.cli.base.enable_bfd") as en:
        t = cli.deploy(load_topology(TOPO), "vs")
    en.assert_not_called()
    assert set(t) == TIMING_KEYS


def test_enable_bfd_waits_for_neighbors_then_starts_bfdd_and_applies(rec):
    from mlab.runtime import base
    summaries = iter(['{}', json.dumps({"ipv4Unicast": {"peers": {"10.0.0.0": {"state": "Active"}}}}),
                      json.dumps({"ipv4Unicast": {"peers": {"10.0.0.0": {}, "10.0.0.4": {}}}})])
    calls = []

    def fake(argv, check=True):
        argv = argv[1:] if argv[0] == "sudo" else argv
        calls.append(argv)
        if "show bgp summary json" in argv:
            return next(summaries)
        return ""

    with mock.patch("mlab._sh.run", side_effect=fake), mock.patch("mlab.runtime.base.time.sleep"):
        base.enable_bfd("sw", "bfd\n", ["10.0.0.0", "10.0.0.4"])
    assert sum("show bgp summary json" in c for c in calls) == 3
    i_bfdd = next(i for i, c in enumerate(calls) if any("/usr/lib/frr/bfdd" in a for a in c))
    i_cp = next(i for i, c in enumerate(calls) if c[:2] == ["docker", "cp"])
    i_apply = next(i for i, c in enumerate(calls) if "-f" in c and "vtysh" in c)
    assert i_bfdd < i_cp < i_apply
    assert calls[i_apply][-1] == base.BFD_CONF


def test_enable_bfd_times_out(rec):
    from mlab.runtime import base
    with mock.patch("mlab._sh.run", return_value="{}"), mock.patch("mlab.runtime.base.time.sleep"):
        with pytest.raises(TimeoutError):
            base.enable_bfd("sw", "bfd\n", ["10.0.0.0"], tries=3)


# --- host tx offload switch ---

def _ethtool_calls(rec):
    return [c for c in rec if c[:1] == ["ethtool"]]


def test_tx_offload_flag(rec):
    topo = load_topology(TOPO)
    with mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000):
        cli.deploy(topo, "vs", host_tx_offload=True)
    assert _ethtool_calls(rec) == []
    rec.clear()
    with mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000):
        cli.deploy(topo, "vs")  # default: unchanged
    assert [c[-2:] for c in _ethtool_calls(rec)] == [["tx", "off"]] * 2


def test_deploy_cli_host_tx_offload_flag(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "deploy", lambda topo, platform, **kw: seen.append(kw) or {})
    assert cli.main(["deploy", "--topo", TOPO, "--platform", "vs", "--host-tx-offload"]) == 0
    assert cli.main(["deploy", "--topo", TOPO, "--platform", "vs"]) == 0
    assert seen[0]["host_tx_offload"] is True and seen[1]["host_tx_offload"] is False


# --- mir runtime: mlab-mirswitch:m5, EEPROM-driven platform and MAC ---

TOPO_MIR = "lab/topo/fabric-mir.yml"
BETA = "x86_64-mirlab_beta16-r0"


@pytest.fixture
def rec_files():
    """Like rec, and also keeps the bytes of every file `docker cp`-ed in, by destination."""
    calls, files = [], {}

    def fake(argv, check=True):
        if argv and argv[0] == "sudo":
            argv = argv[1:]
        calls.append(list(argv))
        if argv[:2] == ["docker", "cp"]:
            files[argv[-1]] = Path(argv[-2]).read_bytes()
        if argv[:2] == ["docker", "inspect"] and "{{.State.Pid}}" in argv:
            return "4242\n"
        if "sonic-db-cli" in argv:
            return "1\n"
        return ""

    with mock.patch("mlab._sh.run", side_effect=fake), \
            mock.patch("mlab.runtime.base.time.sleep"):
        yield calls, files


def _mir_spine1(rec_files):
    from mlab.runtime import mir
    topo = load_topology(TOPO_MIR)
    rt = get_runtime("mir", "fab")
    assert isinstance(rt, mir.MirRuntime)
    rt.start_switch(sw(topo, "spine1"), ["fab00a", "fab01a"], config_db(topo, "spine1", "mir"))
    return rec_files


def test_mir_is_a_vpp_runtime_on_the_mirswitch_image():
    from mlab.runtime import is_vpp_based, mir
    rt = get_runtime("mir", "fab")
    assert isinstance(rt, vpp.VppRuntime) and rt.platform == "mir"
    assert rt.image == "mlab-mirswitch:m5"
    assert is_vpp_based("mir") and rt.poll_sleep_usec == vpp.DEFAULT_POLL_SLEEP_USEC
    assert mir.MirRuntime.mem_estimate_mb == vpp.MEM_ESTIMATE_MB  # inherited until measured
    pinned = (Path(__file__).resolve().parents[2] / "build" / "sonic" / "PINNED").read_text()
    assert "(local tag mlab-mirswitch:m5;" in pinned


def test_cli_accepts_platform_mir(capsys):
    from mlab.runtime import platforms
    assert "mir" in platforms()

    def fake(argv, check=True):
        raise _sh.ShellError(argv, 1, "", "error: no such object: x")
    with mock.patch("mlab._sh.run", side_effect=fake):
        assert cli.main(["status", "--topo", TOPO_MIR, "--platform", "mir"]) == 0
    assert "switch spine1: missing" in capsys.readouterr().out


def test_mir_start_switch_writes_eeprom_and_hw_state_before_gate(rec_files):
    from mirswitch.env import eeprom
    from mlab.runtime import mir
    calls, files = _mir_spine1(rec_files)
    run = next(c for c in calls if c[:3] == ["docker", "run", "-d"])
    assert "mlab-mirswitch:m5" in run and run[run.index("--entrypoint") + 1] == "/bin/sh"
    assert "mlab.platform=mir" in run
    gate = calls.index(["docker", "exec", "fab-mir-spine1", "touch", vpp.GATE])
    cps = {c[-1]: i for i, c in enumerate(calls) if c[:2] == ["docker", "cp"]}
    ee = f"fab-mir-spine1:{eeprom.EEPROM_PATH}"
    hw = f"fab-mir-spine1:{mir.HW_STATE_PATH}"
    assert cps[ee] < gate and cps[hw] < gate
    fields = eeprom.decode(files[ee])
    assert fields["base_mac"] == "52:54:00:aa:00:01"
    assert fields["platform_name"] == BETA
    assert fields["serial_number"] == "MLB16-0001"
    assert (fields["product_name"], fields["manufacturer"]) == ("MirLab Beta16", "MirLab")
    state = json.loads(files[hw])
    assert sorted(state["sfps"]) == ["0", "1"]  # the ports this switch uses
    assert len(state["fans"]) == 6 and state["flicker"] == {}


def test_mir_port_config_orig_goes_to_the_mirlab_hwsku_dir(rec_files):
    calls, files = _mir_spine1(rec_files)
    dest = f"fab-mir-spine1:/usr/share/sonic/device/{BETA}/MirLab-Beta16/port_config.ini.orig"
    assert files[dest].decode().splitlines()[1:] == [
        "Ethernet0 0,1,2,3,4,5,6,7 Eth1/1 0 200000",
        "Ethernet8 8,9,10,11,12,13,14,15 Eth2/1 1 200000",
    ]
    assert not any(vpp.HWSKU_DIR in d for d in files)
    staged = json.loads(files[f"fab-mir-spine1:{vpp.STAGED_CONFIG}"])
    assert "mac" not in staged["DEVICE_METADATA"]["localhost"]


def test_mir_entrypoint_sets_mac_from_eeprom_after_onie_before_supervisord(rec_files):
    """Fallback rule: start.sh's init_cfg takes system_mac from eth0, which a
    --network none container has not got. So inside the container, after the ONIE step
    (top of start_sonic.sh) and right before supervisord, the staged config gets
    DEVICE_METADATA.mac from `decode-syseeprom -m`: the EEPROM stays the only source."""
    from mlab.runtime import mir
    calls, files = _mir_spine1(rec_files)
    run = next(c for c in calls if c[:3] == ["docker", "run", "-d"])
    cmd = run[-1]
    assert cmd.startswith(f"until [ -e {vpp.GATE} ]")
    assert f"cp {vpp.STAGED_CONFIG} /etc/sonic/config_db.json \\&\\& /bin/sh {mir.MAC_SCRIPT} " \
           f"\\&\\& exec /usr/local/bin/supervisord" in cmd
    assert f"grep -q '^cp {vpp.STAGED_CONFIG} /etc/sonic/config_db.json && /bin/sh {mir.MAC_SCRIPT}'" in cmd
    script = files[f"fab-mir-spine1:{mir.MAC_SCRIPT}"].decode()
    assert "decode-syseeprom -m" in script and "/etc/sonic/config_db.json" in script
    gate = calls.index(["docker", "exec", "fab-mir-spine1", "touch", vpp.GATE])
    assert max(i for i, c in enumerate(calls) if c[:2] == ["docker", "cp"]) < gate


def test_vpp_entrypoint_unchanged_by_mir_hook():
    assert vpp.gated_entrypoint() == vpp.gated_entrypoint("")
    assert "decode-syseeprom" not in vpp.gated_entrypoint()[1]


def test_mir_start_switch_requires_hardware(rec_files):
    from mlab.topo import TopologyError
    topo = load_topology(TOPO)
    with pytest.raises(TopologyError, match="hardware"):
        get_runtime("mir", "fab").start_switch(sw(topo, "spine1"), ["a", "b"], {"PORT": {}})
    assert not any(c[:3] == ["docker", "run", "-d"] for c in rec_files[0])


def test_mir_deploy_without_hardware_fails_before_teardown(rec):
    from mlab.topo import TopologyError
    topo = load_topology(TOPO)
    with mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000):
        with pytest.raises(TopologyError, match="hardware"):
            cli.deploy(topo, "mir")
    assert not any(c[:3] in (["docker", "rm", "-f"], ["ip", "link", "add"]) for c in rec)


def test_mir_prepare_checks_image_and_does_not_build(rec):
    get_runtime("mir", "fab").prepare()
    assert rec[-1][:3] == ["docker", "image", "inspect"] and rec[-1][-1] == "mlab-mirswitch:m5"
    assert not any(c[:2] == ["docker", "build"] for c in rec)


def test_mir_prepare_names_the_build_script_when_image_missing():
    def fake(argv, check=True):
        raise _sh.ShellError(argv, 1, "", "Error: No such image")
    with mock.patch("mlab._sh.run", side_effect=fake):
        with pytest.raises(FileNotFoundError, match="build/sonic/build-mir.sh"):
            get_runtime("mir", "fab").prepare()


def test_integration_platform_option_lists_every_runtime():
    from mlab.runtime import platforms
    from tests import conftest
    assert set(conftest.PLATFORMS) == set(platforms())


@pytest.mark.skipif(not Path("/bin/sh").exists(), reason="needs /bin/sh")
@pytest.mark.parametrize("eeprom_mac, ok", [("52:54:00:AA:01:01", True), ("", False),
                                            ("garbage", False)])
def test_mir_mac_script_writes_eeprom_mac_into_config(tmp_path, eeprom_mac, ok):
    """Runs the real script with a stand-in decode-syseeprom: the MAC lands in the config
    (lower case, the rest kept), and no MAC means a non-zero exit (the boot stops)."""
    import os
    import shutil
    import subprocess
    import sys
    from mlab.runtime import mir
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "decode-syseeprom"
    fake.write_text(f"#!/bin/sh\necho '{eeprom_mac}'\n")
    fake.chmod(0o755)
    (bindir / "python3").symlink_to(shutil.which("python3") or sys.executable)
    cfg = tmp_path / "config_db.json"
    cfg.write_text(json.dumps({"DEVICE_METADATA": {"localhost": {"hostname": "x"}}, "PORT": {}}))
    script = tmp_path / "set-mac.sh"
    script.write_text(mir.mac_script(str(cfg)))
    p = subprocess.run(["/bin/sh", str(script)], capture_output=True, text=True,
                       env={**os.environ, "PATH": f"{bindir}:{os.environ.get('PATH', '')}"})
    c = json.loads(cfg.read_text())
    if ok:
        assert p.returncode == 0, p.stderr
        assert c["DEVICE_METADATA"]["localhost"] == {"hostname": "x", "mac": "52:54:00:aa:01:01"}
        assert c["PORT"] == {} and not (tmp_path / "config_db.json.mlab-tmp").exists()
    else:
        assert p.returncode != 0 and "mlab-set-mac" in p.stderr
        assert "mac" not in c["DEVICE_METADATA"]["localhost"]


# --- mir image checks ---

def _docker_error(stderr):
    def fake(argv, check=True):
        if argv[:3] == ["docker", "image", "inspect"] and argv[-1] == "mlab-mirswitch:m5":
            raise _sh.ShellError(argv, 1, "", stderr)
        return ""
    return fake


def test_mir_missing_image_leaves_the_old_fabric_running():
    topo = load_topology(TOPO_MIR)
    calls = []
    fail = _docker_error("Error: No such image")

    def fake(argv, check=True):
        calls.append(list(argv))
        return fail(argv, check)
    with mock.patch("mlab._sh.run", side_effect=fake), \
            mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.cli._available_mb", return_value=100000):
        with pytest.raises(FileNotFoundError, match="build-mir.sh"):
            cli.deploy(topo, "mir")
    assert not any(c[:3] in (["docker", "rm", "-f"], ["ip", "link", "add"]) for c in calls)


def test_mir_prepare_keeps_other_docker_errors():
    with mock.patch("mlab._sh.run", side_effect=_docker_error("permission denied on socket")), \
            mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)):
        with pytest.raises(_sh.ShellError, match="permission denied"):
            get_runtime("mir", "fab").prepare()


# --- check_image matches "no such image" only ---

def test_mir_check_image_docker29_missing_image_names_build_script():
    """docker 29.1 (lab VM), verbatim: a missing image is reported as not built."""
    msg = "Error response from daemon: No such image: mlab-mirswitch:m5"
    with mock.patch("mlab._sh.run", side_effect=_docker_error(msg)), \
            mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)):
        with pytest.raises(FileNotFoundError, match="build/sonic/build-mir.sh"):
            get_runtime("mir", "fab").check_image()


def test_mir_check_image_daemon_socket_error_is_not_a_missing_image():
    """docker 29.1 with no daemon socket (verbatim, from the lab VM): contains "no such"
    but is a docker failure, so its own message is kept."""
    msg = ("failed to connect to the docker API at unix:///var/run/docker.sock; check if the "
           "path is correct and if the daemon is running: dial unix /var/run/docker.sock: "
           "connect: no such file or directory")
    with mock.patch("mlab._sh.run", side_effect=_docker_error(msg)), \
            mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)):
        with pytest.raises(_sh.ShellError, match="no such file or directory"):
            get_runtime("mir", "fab").check_image()


def test_wait_config_db_stops_when_the_container_exits():
    from mlab.runtime import base
    calls = []

    def fake(argv, check=True):
        calls.append(list(argv))
        if "inspect" in argv:
            return "false\n"
        if any("docker logs" in a for a in argv):
            return "boot\nmlab-set-mac: decode-syseeprom -m failed\n"
        return ""
    with mock.patch("mlab._sh.run", side_effect=fake), \
            mock.patch("mlab._sh.priv", side_effect=lambda a: list(a)), \
            mock.patch("mlab.runtime.base.time.sleep"):
        with pytest.raises(TimeoutError, match="exited(.|\n)*mlab-set-mac: decode-syseeprom"):
            base.wait_config_db("fab-mir-leaf1")
    assert sum("sonic-db-cli" in c for c in calls) == 1
    logs = next(c for c in calls if any("docker logs" in a for a in c))
    assert logs[-1] == "fab-mir-leaf1" and "2>&1" in logs[2]  # the error is on stderr
