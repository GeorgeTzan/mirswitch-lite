"""The restricted switch console (allowlist parser, docker exec, WebSocket)."""
import pathlib
import re

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mirweb import console
from mlab.topo import load_topology
from tests.web.conftest import COOKIE, ORIGIN, REPO, ws_headers

WS = "/ws/console/{}/{}/{}"


_h = ws_headers


@pytest.mark.parametrize("line,argv", [
    ("show ip route", ["show", "ip", "route"]),
    ("show interfaces status Ethernet0", ["show", "interfaces", "status", "Ethernet0"]),
    ("  show   ip  bgp summary ", ["show", "ip", "bgp", "summary"]),
    ("ping 10.0.0.1", ["ping", "10.0.0.1", "-c", "4"]),  # a count is always given
    ("ping fd00:11::10 -c 10", ["ping", "fd00:11::10", "-c", "10"]),
    ("traceroute 192.168.12.10", ["traceroute", "192.168.12.10"]),
    ("vtysh -c show ip bgp summary", ["vtysh", "-c", "show ip bgp summary"]),
    ("config interface shutdown Ethernet4", ["config", "interface", "shutdown", "Ethernet4"]),
    ("config interface startup Ethernet0", ["config", "interface", "startup", "Ethernet0"]),
    ("config interface breakout Ethernet0 2x100G -y -f",
     ["config", "interface", "breakout", "Ethernet0", "2x100G", "-y", "-f"]),
    ("config route add prefix 10.9.0.0/24 nexthop 10.0.0.1",
     ["config", "route", "add", "prefix", "10.9.0.0/24", "nexthop", "10.0.0.1"]),
    ("config vlan add 100", ["config", "vlan", "add", "100"]),
    ("config vlan member del 100 Ethernet8", ["config", "vlan", "member", "del", "100", "Ethernet8"]),
    ("sfputil show eeprom -p Ethernet0", ["sfputil", "show", "eeprom", "-p", "Ethernet0"]),
    ("psuutil status", ["psuutil", "status"]),
    ("decode-syseeprom", ["decode-syseeprom"]),
    ("vppctl show int", ["vppctl", "show", "int"]),
    ("vppctl show int host-eth1", ["vppctl", "show", "int", "host-eth1"]),
    ("vppctl show int addr", ["vppctl", "show", "int", "addr"]),
    ("vppctl show hardware-interfaces GigabitEthernet0/8/0",
     ["vppctl", "show", "hardware-interfaces", "GigabitEthernet0/8/0"]),
    ("vppctl show ip fib 10.0.0.0/24", ["vppctl", "show", "ip", "fib", "10.0.0.0/24"]),
    ("vppctl show ip6 fib", ["vppctl", "show", "ip6", "fib"]),
    ("vppctl show version verbose", ["vppctl", "show", "version", "verbose"]),
    ("vppctl show errors", ["vppctl", "show", "errors"]),
    ("psuutil status -i 1", ["psuutil", "status", "-i", "1"]),
    ("psuutil numpsus", ["psuutil", "numpsus"]),
    ("show runningconfiguration all", ["show", "runningconfiguration", "all"]),
    ("show platform fan", ["show", "platform", "fan"]),
    ("show platform summary", ["show", "platform", "summary"]),
    ("show platform syseeprom", ["show", "platform", "syseeprom"]),
    ("show platform psustatus", ["show", "platform", "psustatus"]),
    ("show platform temperature", ["show", "platform", "temperature"]),
    ("vppctl show ip6 fib fd00::/64", ["vppctl", "show", "ip6", "fib", "fd00::/64"]),
])
def test_console_accepts(line, argv):
    assert console.parse(line) == argv


@pytest.mark.parametrize("line,rule", [
    ("show ip route; reboot", "charset"),
    ("$(id)", "charset"),
    ("`id`", "charset"),
    ("show ip route | sh", "charset"),
    ("bash", "command"),
    ("config save -y", "command"),
    ("config interface shutdown ../x", "path"),
    ("a" * 201, "length"),
    ("ѕhow ip route", "charset"),  # Cyrillic dze, looks like s
    ('vtysh -c "configure terminal"', "charset"),  # quotes are outside the charset
    ("vtysh -c configure terminal", "command"),
    ("ping 1.1.1.1 -c 1000", "command"),
    # more of the same families
    ("show ip route && reboot", "charset"),
    ("show ip route\nreboot", "charset"),
    ("show\tip route", "charset"),
    ("show ip route > /etc/x", "charset"),
    ("show 'x'", "charset"),
    ("show \\x", "charset"),
    ("show ip route ", "charset"),  # no-break space
    ("show ｉp route", "charset"),  # fullwidth i
    ("show /etc/shadow", "path"),
    ("show ..", "path"),
    ("show a/../../b", "path"),
    ("", "command"),
    ("sudo show ip route", "command"),
    ("config interface shutdown Ethernet01", "command"),
    ("config interface breakout Ethernet0 2x100G", "command"),  # -y -f required
    ("config vlan add 4095", "command"),
    ("config vlan add 0", "command"),
    ("config route add prefix 10.0.0.0/33 nexthop 10.0.0.1", "command"),
    ("config route add prefix 10.0.0.0/24 nexthop 10.0.0", "command"),
    ("ping 1.1.1.1 -c 0", "command"),
    ("ping -f 1.1.1.1", "command"),
    ("ping host.example", "command"),
    ("traceroute 1.1.1.1 -m 1", "command"),
    ("decode-syseeprom -s", "command"),
    ("vtysh -c configure", "command"),
    ("vtysh", "command"),
    ("vppctl set int state host-eth1 down", "command"),
    ("docker ps", "command"),
    # the VPP CLI runs the rest of a line as more commands
    ("vppctl show version set interface state X down", "command"),
    ("vppctl show version exec x", "command"),
    ("vppctl show version ip route del 0.0.0.0/0", "command"),
    ("vppctl show version pcap trace rx max 100000 file x", "command"),
    ("vppctl show int host-eth1 set interface state host-eth1 down", "command"),
    ("vppctl show int exec", "command"),  # a name must hold a digit: no bare command word
    ("vppctl show ip fib 10.0.0.0/24 exec x", "command"),
    ("vppctl show ip fib fd00::/64", "command"),  # v6 prefix on the v4 table
    ("vppctl show", "command"),
    ("vppctl show cli-history", "command"),
    ("vppctl show version verbose x", "command"),
    # show topics allowlisted, no follow
    ("show techsupport", "command"),
    ("show techsupport --allow-process-stop", "command"),
    ("show logging", "command"),
    ("show logging -f", "command"),
    ("show interfaces counters -f", "command"),
    ("show interfaces status --follow", "command"),
    ("sfputil show eeprom -f", "command"),
    ("show", "command"),
    # psuutil pinned
    ("psuutil", "command"),
    ("psuutil install x", "command"),
    ("psuutil status -i 0", "command"),
    ("psuutil status -i 1 -x", "command"),
    # the path rule stays strict (and commands run in /tmp)
    ("show runningconfiguration etc/../../shadow", "path"),
    # `show platform firmware` forwards free args to `sudo fwutil show`
    ("show platform firmware", "command"),
    ("show platform firmware updates", "command"),
    ("show platform firmware updates -i next", "command"),
    ("show platform firmware updates --fw_image x.tar", "command"),
    ("show platform firmware status", "command"),
    ("show platform nosuch", "command"),
    # an absolute or dotted path after `=` (or `,`) inside one token
    ("show platform firmware updates --fw_image=/var/x.tar", "path"),
    ("sfputil show eeprom --x=/etc/shadow", "path"),
    ("sfputil show eeprom --x=a/../../etc", "path"),
    ("show interfaces status Ethernet0,/etc/shadow", "path"),
    ("show ip route x=..", "path"),
])
def test_console_rejects(line, rule):
    with pytest.raises(console.Rejected) as e:
        console.parse(line)
    assert e.value.rule == rule


def test_vppctl_not_on_vs():
    assert console.parse("vppctl show int", "vpp") == ["vppctl", "show", "int"]
    assert console.parse("vppctl show int", "mir") == ["vppctl", "show", "int"]
    with pytest.raises(console.Rejected) as e:
        console.parse("vppctl show int", "vs")
    assert e.value.rule == "command"


TOPO = load_topology(f"{REPO}/lab/topo/fabric.yml")


def _fake_exec(result, seen=None):
    def ex(cmd, timeout):
        if seen is not None:
            seen.update(cmd=cmd, timeout=timeout)
        return result
    return ex


def test_console_run_docker_exec_argv(monkeypatch):
    seen = {}
    monkeypatch.setattr(console, "_exec", _fake_exec((0, "Codes: K - kernel route\n", "", False, False), seen))
    out = console.run(TOPO, "vs", "leaf1", ["show", "ip", "route"])
    assert out == {"rc": 0, "stdout": "Codes: K - kernel route\n", "stderr": "", "truncated": False}
    argv = seen["cmd"][1:] if seen["cmd"][0] == "sudo" else seen["cmd"]
    assert argv == ["docker", "exec", "-w", "/tmp", "fab-vs-leaf1",
                    "timeout", "-k", "2", "30", "show", "ip", "route"]
    assert seen["timeout"] > 30


def test_console_run_nonzero_rc(monkeypatch):
    monkeypatch.setattr(console, "_exec", _fake_exec((2, "partial\n", "Error: bad\n", False, False)))
    assert console.run(TOPO, "vs", "leaf1", ["show", "x"]) == {
        "rc": 2, "stdout": "partial\n", "stderr": "Error: bad\n", "truncated": False}


@pytest.mark.parametrize("result", [
    (-9, "", "", False, True),  # our wait ran out
    (124, "", "", False, False),  # the timeout inside the container
])
def test_console_timeout(monkeypatch, result):
    monkeypatch.setattr(console, "_exec", _fake_exec(result))
    out = console.run(TOPO, "vs", "leaf1", ["show", "ip", "route"])
    assert out["rc"] == -9 and out["stderr"] == "timed out after 30 s"


def test_exec_caps_output_without_reading_it_all():
    import sys
    code = "import sys\nfor _ in range(100): sys.stdout.write('x' * 65536); sys.stdout.flush()"
    rc, out, err, truncated, timed_out = console._exec([sys.executable, "-c", code], 20)
    assert truncated and not timed_out and len(out.encode()) == console.OUTPUT_CAP


def test_exec_times_out():
    import sys
    rc, out, err, truncated, timed_out = console._exec(
        [sys.executable, "-c", "print('hi', flush=True); import time; time.sleep(10)"], 0.5)
    assert timed_out and out == "hi\n"


def test_console_run_reports_truncation(monkeypatch):
    monkeypatch.setattr(console, "_exec", _fake_exec((-9, "x" * 10, "", True, False)))
    out = console.run(TOPO, "vs", "leaf1", ["show", "ip", "route"])
    assert out["truncated"] is True and "output cut at 256 KiB" in out["stderr"]


def test_console_run_refuses_hosts_and_unknown(monkeypatch):
    monkeypatch.setattr(console, "_exec", lambda *a, **k: pytest.fail("must not exec"))
    for sw in ("h1", "nosuch", "../x"):
        with pytest.raises(console.NotFound):
            console.run(TOPO, "vs", sw, ["show", "ip", "route"])


def test_console_no_hosts(client):
    with client.websocket_connect(WS.format("fabric", "vs", "h1"), headers=_h(client)) as ws:
        msg = ws.receive_json()
        assert msg["code"] == 404 and "h1" in msg["error"]
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
        assert e.value.code == 4404
    for topo, plat in (("nosuch", "vs"), ("fabric", "mir")):
        with client.websocket_connect(WS.format(topo, plat, "leaf1"), headers=_h(client)) as ws:
            assert ws.receive_json()["code"] in (400, 404)


def _audit(tmp_path):
    import json
    return [json.loads(x) for x in (tmp_path / "audit.jsonl").read_text().splitlines()]


def test_console_ws_flow_and_audit(client, monkeypatch, tmp_path):
    monkeypatch.setattr(console, "_exec", _fake_exec((0, "ok\n", "", False, False)))
    with client.websocket_connect(WS.format("fabric", "vs", "leaf1"), headers=_h(client)) as ws:
        ws.send_json({"line": "show ip route"})
        assert ws.receive_json() == {"argv": ["show", "ip", "route"]}
        assert ws.receive_json() == {"rc": 0, "stdout": "ok\n", "stderr": "", "truncated": False}
        ws.send_json({"line": "show ip route; reboot"})
        assert ws.receive_json() == {"rejected": "charset"}
        ws.send_json({"nope": 1})
        assert ws.receive_json() == {"rejected": "format"}
    got = [(r["action"], r["result"]) for r in _audit(tmp_path) if r["action"].startswith("console")]
    assert got == [("console open", "ok"), ("console", "exec"), ("console", 0),
                   ("console", "rejected: charset"), ("console close", "ok")]


def test_console_exec_error_is_audited_and_reported(client, monkeypatch, tmp_path):
    def boom(cmd, timeout):
        raise OSError("sudo: not found")
    monkeypatch.setattr(console, "_exec", boom)
    with client.websocket_connect(WS.format("fabric", "vs", "leaf1"), headers=_h(client)) as ws:
        ws.send_json({"line": "show version"})
        assert "argv" in ws.receive_json()
        assert "sudo: not found" in ws.receive_json()["error"]
        ws.send_json({"line": "show version"})  # the socket survives, the slot is free again
        assert "argv" in ws.receive_json()
    assert any(r["result"] == "error: sudo: not found" for r in _audit(tmp_path))


def test_console_ws_after_logout_or_expiry(client, monkeypatch):
    from mirweb import auth
    from tests.web.conftest import UNSAFE
    monkeypatch.setattr(console, "_exec", lambda *a: pytest.fail("must not exec"))
    with client.websocket_connect(WS.format("fabric", "vs", "leaf1"), headers=_h(client)) as ws:
        assert client.post("/api/logout", headers=UNSAFE).status_code == 204
        ws.send_json({"line": "show version"})
        assert ws.receive_json() == {"error": "login required", "code": 401}
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
        assert e.value.code == 4401


def test_console_ws_after_expiry(make_app, monkeypatch):
    from mirweb import auth
    from tests.web.conftest import UNSAFE
    app, pw = make_app()
    c = TestClient(app, base_url=ORIGIN)
    c.post("/api/login", json={"user": "alice", "password": pw}, headers=UNSAFE)
    monkeypatch.setattr(console, "_exec", lambda *a: pytest.fail("must not exec"))
    t0 = auth.now()
    with c.websocket_connect(WS.format("fabric", "vs", "leaf1"), headers=_h(c)) as ws:
        monkeypatch.setattr(auth, "now", lambda: t0 + 28800 + 1)
        ws.send_json({"line": "show version"})
        assert ws.receive_json()["code"] == 401


def test_console_sockets_capped_per_user(client):
    cms = [client.websocket_connect(WS.format("fabric", "vs", "leaf1"), headers=_h(client))
           for _ in range(console.SOCKETS_PER_USER)]
    opened = [cm.__enter__() for cm in cms]
    try:
        with client.websocket_connect(WS.format("fabric", "vs", "leaf2"), headers=_h(client)) as ws:
            assert ws.receive_json()["code"] == 429
    finally:
        for cm in cms:
            cm.__exit__(None, None, None)
    with client.websocket_connect(WS.format("fabric", "vs", "leaf2"), headers=_h(client)) as ws:
        ws.send_json({"line": "bash"})
        assert ws.receive_json() == {"rejected": "command"}  # slots came back


def test_console_one_command_in_flight_per_user(client, monkeypatch):
    import threading
    gate, started = threading.Event(), threading.Event()

    def slow(cmd, timeout):
        started.set()
        gate.wait(5)
        return (0, "done\n", "", False, False)
    monkeypatch.setattr(console, "_exec", slow)
    with client.websocket_connect(WS.format("fabric", "vs", "leaf1"), headers=_h(client)) as ws1, \
            client.websocket_connect(WS.format("fabric", "vs", "leaf2"), headers=_h(client)) as ws2:
        ws1.send_json({"line": "show version"})
        assert "argv" in ws1.receive_json()
        assert started.wait(5)
        ws2.send_json({"line": "show version"})
        assert ws2.receive_json() == {"rejected": "busy"}
        gate.set()
        assert ws1.receive_json()["stdout"] == "done\n"
        ws2.send_json({"line": "show version"})
        assert "argv" in ws2.receive_json()


def test_console_config_refused_while_the_lab_is_locked(client, monkeypatch, tmp_path):
    """A `config ...` line (and the rooms' Shut/Start and breakout buttons,
    which send one) would change the fabric under a lab job, a cut window or a volley. It is
    refused while any of those locks is held; show commands still run."""
    ran = []

    def fake(cmd, timeout):
        ran.append(cmd)
        return (0, "ok\n", "", False, False)
    monkeypatch.setattr(console, "_exec", fake)
    st = client.app.state
    with client.websocket_connect(WS.format("fabric", "vs", "leaf1"), headers=_h(client)) as ws:
        for lock, kind in ((st.lab_lock, "lab"), (st.fault_lock, "faults"), (st.flows_lock, "flows")):
            lock.acquire("holder")
            try:
                for line in ("config interface shutdown Ethernet0", "config vlan add 10"):
                    ws.send_json({"line": line})
                    assert ws.receive_json() == {"rejected": "locked", "busy": "holder", "kind": kind}
                ws.send_json({"line": "show version"})
                assert "argv" in ws.receive_json() and ws.receive_json()["rc"] == 0
            finally:
                lock.release()
        assert all("config" not in c for c in ran)
        ws.send_json({"line": "config interface startup Ethernet0"})
        assert ws.receive_json() == {"argv": ["config", "interface", "startup", "Ethernet0"]}
        assert ws.receive_json()["rc"] == 0
    results = [r["result"] for r in _audit(tmp_path) if r["action"] == "console"]
    assert "rejected: locked by faults holder" in results


def test_console_ws_rate_limited_30_per_min(client, monkeypatch):
    monkeypatch.setattr(console, "_exec", _fake_exec((0, "", "", False, False)))
    with client.websocket_connect(WS.format("fabric", "vs", "spine1"), headers=_h(client)) as ws:
        for _ in range(30):
            ws.send_json({"line": "bash"})  # rejected lines count too
            assert ws.receive_json() == {"rejected": "command"}
        ws.send_json({"line": "show version"})
        assert ws.receive_json() == {"rejected": "rate"}


def test_console_ws_needs_login_and_origin(make_app, client):
    app, _ = make_app()
    anon = TestClient(app, base_url=ORIGIN)
    with pytest.raises(WebSocketDisconnect):
        with anon.websocket_connect(WS.format("fabric", "vs", "leaf1"), headers={"Origin": ORIGIN}) as ws:
            ws.receive_json()
    cookie = f"{COOKIE}={client.cookies[COOKIE]}"
    for headers in ({"Cookie": cookie}, {"Cookie": cookie, "Origin": "https://evil.example"}):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(WS.format("fabric", "vs", "leaf1"), headers=headers) as ws:
                ws.receive_json()


def test_no_shell_true():
    root = pathlib.Path(REPO) / "mirweb"
    hits = [f"{p}:{i}" for p in root.rglob("*.py")
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
            if re.search(r"shell\s*=\s*True|os\.system|os\.popen|sonic_exec", line)]
    assert hits == []
