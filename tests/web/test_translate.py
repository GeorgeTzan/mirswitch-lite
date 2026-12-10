"""The X-ray room's SAI-to-VPP API (mir only), mlab's docker calls faked."""
import pytest

from mirweb import console, translate
from mlab import sai

FIB = """ipv4-VRF:0, fib_index:0, flow hash:[src dst sport dport proto peek_inner ] epoch:0 flags:none locks:[adjacency:1, default-route:1, ]
192.168.12.0/24 fib:0 index:32 locks:2
  API refs:1 src-flags:added,contributing,active,
    path-list:[53] locks:4 flags:shared, uPRF-list:41 len:2 itfs:[1, 2, ]
      path:[79] pl-index:53 ip4 weight=1 pref=0 attached-nexthop:  oper-flags:resolved,
        10.0.0.0 host-eth1
      [@0]: ipv4 via 10.0.0.0 host-eth1: mtu:9100 next:7 flags:[] 525400aa0001525400aa01010800

 forwarding:   unicast-ip4-chain
  [@0]: dpo-load-balance: [proto:ip4 index:33 buckets:2 uRPF:41 to:[0:0]]
    [0] [@5]: ipv4 via 10.0.0.0 host-eth1: mtu:9100 next:7 flags:[] 525400aa0001525400aa01010800
    [1] [@5]: ipv4 via 10.0.0.4 host-eth2: mtu:9100 next:8 flags:[] 525400aa0002525400aa01010800
"""


@pytest.fixture
def ran(monkeypatch):
    calls = []

    def run(topo, platform, switch, argv, timeout=30):
        calls.append([topo.name, platform, switch, list(argv)])
        return {"rc": 0, "stdout": FIB, "stderr": "", "truncated": False}
    monkeypatch.setattr(console, "run", run)
    return calls


def test_prefix_validated(client, deployed, ran):
    deployed([("fab", "mir")])
    for bad in ("x", "10.0.0.0/33", "10.0.0.1;reboot", "", "10.0.0.0/8 extra", "::1/129",
                "10.0.0.0/24%0a", "a" * 100):
        r = client.get("/api/vppfib/leaf1", params={"prefix": bad})
        assert r.status_code in (400, 422), bad
    assert ran == []
    r = client.get("/api/vppfib/leaf1", params={"prefix": "192.168.12.5/24"})
    assert r.status_code == 200
    v = r.json()
    assert ran[-1] == ["fab", "mir", "leaf1", ["vppctl", "show", "ip", "fib", "192.168.12.0/24"]]
    assert v["prefix"] == "192.168.12.0/24" and v["text"] == FIB
    assert v["buckets"] == [{"bucket": 0, "via": "10.0.0.0", "iface": "host-eth1"},
                            {"bucket": 1, "via": "10.0.0.4", "iface": "host-eth2"}]
    client.get("/api/vppfib/leaf1", params={"prefix": "fe80::/10"})
    assert ran[-1][3] == ["vppctl", "show", "ip6", "fib", "fe80::/10"]
    client.get("/api/vppfib/leaf1", params={"prefix": "10.255.0.1"})  # a host address: /32
    assert ran[-1][3] == ["vppctl", "show", "ip", "fib", "10.255.0.1/32"]
    # the argv passes the console's own allowlist too
    for _, _, _, argv in ran:
        assert console.parse(" ".join(argv), "mir") == argv


def test_parse_fib_no_forwarding():
    assert translate.parse_fib("") == []
    assert translate.parse_fib("192.168.0.0/16 fib:0\n forwarding:   unicast-ip4-chain\n  [@0]: dpo-drop ip4\n") == []


def test_sai_mir_only(client, deployed, ran, monkeypatch):
    got = {}
    monkeypatch.setattr(sai, "tables", lambda topo, plat, sw: {"prefixes": [], "used": 3, "capacity": 4096,
                                                              "who": (topo.name, plat, sw)})

    def log(topo, plat, sw, tail=50):
        got["tail"] = tail
        return [{"sai": "create ROUTE_ENTRY 10.0.0.1/32", "status": "Ok", "ts": 1, "vpp": []}]
    monkeypatch.setattr(sai, "log", log)
    deployed([("fbb", "vs")])
    for url in ("/api/sai/leaf1/tables", "/api/sai/leaf1/log", "/api/vppfib/leaf1?prefix=10.0.0.0/31"):
        r = client.get(url)
        assert r.status_code == 409 and "mir only" in r.json()["detail"], url
        r = client.get(url + ("&" if "?" in url else "?") + "topo=fabric-b")
        assert r.status_code == 400 and "mir only" in r.json()["detail"], url
    deployed([("fab", "mir")])
    r = client.get("/api/sai/leaf1/tables")
    assert r.status_code == 200 and r.json()["who"] == ["fab", "mir", "leaf1"]
    r = client.get("/api/sai/leaf1/log?tail=7")
    assert r.status_code == 200 and got["tail"] == 7 and r.json()[0]["status"] == "Ok"
    assert client.get("/api/sai/leaf1/log").status_code == 200 and got["tail"] == 50
    for tail in ("0", "501", "x", "-1"):
        assert client.get(f"/api/sai/leaf1/log?tail={tail}").status_code == 422, tail
    assert client.get("/api/sai/h1/tables").status_code == 404


def test_sai_errors_are_reported(client, deployed, monkeypatch):
    def broken(topo, plat, sw):
        raise sai.SaiError("fab-mir-leaf1: /var/run/mirswitch/semantic/tables.json is not a JSON object")
    monkeypatch.setattr(sai, "tables", broken)
    deployed([("fab", "mir")])
    r = client.get("/api/sai/leaf1/tables")
    assert r.status_code == 502 and "not a JSON object" in r.json()["detail"]
