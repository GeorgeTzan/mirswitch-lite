from mlab.exp import vpp_txoff


def _res(bps, nbytes=1000):
    return {"end": {"sum_received": {"bits_per_second": bps, "bytes": nbytes}}}


def test_parse_tcp_uses_sum_received():
    assert vpp_txoff.parse_tcp(_res(2.5e9)) == {"rx_mbps": 2500.0}


def test_parse_tcp_errors_pass_through_and_zero_bytes_is_error():
    assert vpp_txoff.parse_tcp({"error": "iperf3 failed (rc=1)", "stderr": "x"}) == \
        {"error": "iperf3 failed (rc=1)", "stderr": "x"}
    assert "error" in vpp_txoff.parse_tcp(_res(0.0, 0))
    assert vpp_txoff.parse_tcp({}) == {"error": "malformed iperf3 result"}


def test_summarize_median_and_not_carried():
    ok = vpp_txoff.summarize([{"rx_mbps": 1.0}, {"rx_mbps": 5.0}, {"rx_mbps": 3.0}])
    assert ok == {"status": "ok", "result": "carried", "median_rx_mbps": 3.0}
    bad = vpp_txoff.summarize([{"error": "e"}])
    assert bad == {"status": "ok", "result": "tcp_not_carried", "median_rx_mbps": None}


def test_summarize_crash_is_error_not_tcp_not_carried():
    """An infrastructure failure is not a TCP outcome."""
    s = vpp_txoff.summarize([{"rx_mbps": 1.0}, {"error": "trial crashed: TimeoutError: x"}])
    assert s == {"status": "error", "result": None, "median_rx_mbps": None}
    assert vpp_txoff.summarize([])["status"] == "error"
    assert vpp_txoff.summarize([{"rx_mbps": 1.0}, {"error": "e"}])["status"] == "partial"
