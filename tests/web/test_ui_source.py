"""Checks on the browser code. There is no JavaScript runtime in the test
environment (no node on the VM or the PC), so these check the source for the fixed behaviour;
the live click-through in the built-in browser checks the rest."""
import pathlib
import re

from tests.web.conftest import REPO

STATIC = pathlib.Path(REPO) / "mirweb" / "static"


def _js(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def _api_calls(src: str) -> list[str]:
    """Each `api(...)` call's argument text (balanced parentheses)."""
    out = []
    for m in re.finditer(r"\bapi\(", src):
        i, depth = m.end(), 1
        while depth:
            depth += {"(": 1, ")": -1}.get(src[i], 0)
            i += 1
        out.append(src[m.end():i - 1])
    return out


def test_api_throws_on_409_unless_the_caller_opts_in():
    """api() returned 409 bodies as success, so Chassis ticked "failure injected" on a
    refusal and Chassis/X-ray GETs drew `{detail}` as data. A 409 is an ApiError now, except
    for callers that pass ok409 and read the busy body themselves."""
    app = _js("app.js")
    assert "r.status !== 409" not in app
    assert re.search(r"if \(!r\.ok && !\(ok409 && r\.status === 409\)\) throw new ApiError", app)
    readers = {"panels/lab.js": 1, "panels/fabric.js": 1, "panels/oracle.js": 1,
               "panels/experiments.js": 2}
    for name, n in readers.items():
        src = _js(name)
        assert src.count("r.status === 409") >= 1, name
        assert sum("ok409: true" in c for c in _api_calls(src)) == n, name
    for name in ("panels/chassis.js", "panels/xray.js"):  # they never read a 409 body
        src = _js(name)
        assert "409" not in src and not any("ok409" in c for c in _api_calls(src)), name


def test_busy_messages_name_the_holder():
    """The Oracle called a cable cut "another flows run" and an experiment "a
    deploy/reset"; the Fabric room said "one cut or deploy at a time" during a volley; lab.js
    had an unreachable duplicate branch. One helper names each lock's holder."""
    app = _js("app.js")
    assert "export function busyText" in app
    for kind in ("lab:", "faults:", "flows:"):
        assert kind in app.split("export function busyText")[0].split("BUSY_KIND")[1], kind
    assert '"a deploy/reset"' not in _js("panels/oracle.js")
    assert "one cut or deploy at a time" not in _js("panels/fabric.js")
    lab = _js("panels/lab.js")
    assert lab.count('r.data.kind === "faults"') <= 1
    for name in ("panels/lab.js", "panels/fabric.js", "panels/oracle.js", "panels/experiments.js"):
        assert "busyText(" in _js(name), name


def test_experiments_gate_uses_the_servers_clean_check():
    """The gate counted deployed fabrics not "down", while the server refuses on any mlab
    container; Clear was hidden exactly then. The gate reads /api/lab's `clean` and offers
    Clear whenever the lab is not known to be clean."""
    src = _js("panels/experiments.js")
    assert "const labBusy = () => (store.lab?.deployed" not in src
    assert "const labClean = () => store.lab?.clean === true" in src
    gate = src.split("function renderGate()")[1].split("\n  }\n")[0]
    assert gate.index("labClean()") < gate.index("Clear the lab")
    assert "notClean" in src  # a not-clean 409 from a start shows Clear at once


def test_oracle_poll_gives_up_on_a_job_the_server_forgot():
    """After a service restart GET /api/flows/{job} is 404 forever; poll() retried
    without end, so Send and Fire stayed disabled until a reload."""
    src = _js("panels/oracle.js")
    poll = src.split("async function poll()")[1].split("\n  }\n")[0]
    assert "GONE_MAX" in poll and 'sessionStorage.removeItem("mirweb.oracle.job")' in poll
    assert "jobRunning = false" in poll.split("GONE_MAX")[1]


def test_lab_poll_has_an_in_flight_guard():
    """pollLab ran every 4 s with no in-flight guard, so slow status reads piled up."""
    app = _js("app.js")
    body = app.split("async function pollLab()")[1].split("\n}\n")[0]
    assert re.search(r"if \(labPolling\) return;", body) and "labPolling = false" in body


def test_console_names_the_locked_rule_and_ui_text_matches_the_locks():
    """Config lines are refused while a lab job, a cut or a volley runs ("locked"); the
    console explains it, and the experiment card's claim stays true."""
    con = _js("panels/console.js")
    assert re.search(r"\blocked: ", con)
    assert "busyText" in _js("panels/oneshot.js")
