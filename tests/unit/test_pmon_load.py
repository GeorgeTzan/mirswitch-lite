import pytest

from mirswitch.exp import pmon_load as pl
from mlab import exp


def test_stock_command_drops_only_the_shortened_arguments():
    assert pl.stock_command("command=python3 /usr/local/bin/xcvrd --dom_update_interval 1") == \
        "command=python3 /usr/local/bin/xcvrd"
    assert pl.stock_command("command=python3 /usr/local/bin/thermalctld "
                            "--thermal-monitor-update-interval 10") == \
        "command=python3 /usr/local/bin/thermalctld"
    assert pl.stock_command("command=python3 /usr/local/bin/psud") == "command=python3 /usr/local/bin/psud"


@pytest.mark.parametrize("line, prog", [
    ("Dec  7 10:39:59.092350 leaf1 ERR #rsyslogd: Could not open", "rsyslogd"),
    ("Dec  7 10:42:25.537028 leaf1 NOTICE #xcvrd[717]: Stop daemon main loop", "xcvrd"),
    ("Dec  7 10:42:26.531578 leaf1 INFO #thermalctld: Stop thermal monitoring loop", "thermalctld"),
    ("Dec  7 10:42:26 leaf1 INFO pmon#psud[3]: x", "psud"),
    ("short", None),
])
def test_syslog_program(line, prog):
    assert pl.syslog_program(line) == prog


def test_window_result():
    a = {"t": 100.0, "clk_tck": 100, "syslog_bytes": 1000,
         "ticks": {"xcvrd": 0, "thermalctld": 0, "psud": 0, "syseepromd": 0, "rsyslogd": 0}}
    b = {"t": 160.0, "clk_tck": 100, "syslog_bytes": 1600,
         "ticks": {"xcvrd": 60, "thermalctld": 6, "psud": 0, "syseepromd": 0, "rsyslogd": 0}}
    excerpt = ("Dec  7 10:42:25.5 leaf1 NOTICE #xcvrd[7]: Post DOM flags to db failed for Ethernet0 "
               "as no flags found\nDec  7 10:42:26.5 leaf1 INFO #thermalctld: x\n")
    r = pl.window_result(a, b, 0, 12_000_000, excerpt)
    assert r["cpu_pct"]["xcvrd"] == 1.0 and r["cpu_pct"]["thermalctld"] == 0.1
    assert r["container_cpu_pct"] == 20.0
    assert r["syslog"]["bytes_per_min"] == 600.0 and r["syslog"]["lines_per_min"] == 2.0
    assert r["syslog"]["lines_per_min_by_daemon"]["xcvrd"] == 1.0
    assert r["syslog"]["no_flags_lines"] == 1 and r["syslog"]["rotated"] is False
    rot = pl.window_result(a, dict(b, syslog_bytes=10), None, None, "")
    assert rot["syslog"]["bytes_per_min"] is None and rot["syslog"]["rotated"]
    assert rot["container_cpu_pct"] is None


def test_mean_over_skips_missing():
    sw = {"a": {"x": {"y": 1.0}}, "b": {"x": {"y": 3.0}}, "c": {"x": {}}}
    assert pl.mean_over(sw, ("x", "y")) == 2.0
    assert pl.mean_over({}, ("x",)) is None


def test_sample_script_compiles():
    compile(pl.sample_script(), "<sample>", "exec")


def test_registered():
    assert exp.REGISTRY["pmon_load"] is pl
