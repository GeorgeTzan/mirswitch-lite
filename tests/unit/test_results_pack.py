"""Results pack: run-all.sh (with `python -m mlab.exp` and git stubbed through PATH), the final
figures and tables (mlab.exp.charts figures|tables), the write-up README and the hand-in bundle."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mlab.exp import bundle, charts, common

REPO = common.REPO_ROOT
RUN_ALL = REPO / "lab" / "bench" / "run-all.sh"
README = REPO / "docs" / "results" / "README.md"
FIGURE_MAP = REPO / "docs" / "results" / "figure-map.md"

ORDER = [(k, p) for k in ("e5", "e1", "e2_pps", "e3_scale", "e4_ged", "e6_bfd", "e7") for p in ("vs", "vpp", "mir")]
# E5 before E1: E1's Faithful-ECMP row reads the E5 run in the same results root
RESDIR = {"e1": "e1_features", "e5": "e5_paths", "e7": "e7_util"}

# A fake interpreter: `-m mlab ...` / `-m mlab.exp ...` are recorded and faked; anything else (the
# script's inline JSON helpers) runs on the real interpreter.
PY_STUB = r'''#!{real}
import json, os, sys
real = {real!r}
a = sys.argv[1:]
if a[:2] in (["-m", "mlab"], ["-m", "mlab.exp"]):
    with open(os.environ["STUB_LOG"], "a") as f:
        f.write(" ".join(a[1:]) + "\n")
    if a[1] == "mlab" and a[2] == "status":
        print(os.environ.get("STUB_STATUS", '{{"containers": [], "veths": []}}'))
        sys.exit(0)
    if a[1] == "mlab":
        sys.exit(0)
    key, plat, out = a[2], a[a.index("--platform") + 1], a[a.index("--out") + 1]
    exp = {resdir!r}.get(key, key)
    cnt = os.environ["STUB_LOG"] + ".count"  # survives between calls: run dirs never collide
    n = (int(open(cnt).read()) if os.path.exists(cnt) else 0) + 1
    open(cnt, "w").write(str(n))
    d = os.path.join(out, exp, plat, "20270101T%06dZ" % n)
    os.makedirs(d)
    fail = key in os.environ.get("STUB_FAIL", "").split(",")
    partial = key in os.environ.get("STUB_PARTIAL", "").split(",")
    json.dump({{"exp": exp, "platform": plat, "run_id": os.path.basename(d), "complete": True,
               "status": "error" if fail else "partial" if partial else "ok", "quick": "--quick" in a}},
              open(os.path.join(d, "summary.json"), "w"))
    print("fake run", d)
    sys.exit(1 if fail else 0)
os.execv(real, [real] + a)
'''
GIT_STUB = r'''#!/bin/sh
case "$*" in
  *status*) printf '%s' "$STUB_PORCELAIN" ;;
  *rev-parse*) echo abc1234 ;;
esac
'''


@pytest.fixture
def stub(tmp_path):
    if not shutil.which("bash"):
        pytest.skip("bash needed")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "python3").write_text(PY_STUB.format(real=sys.executable, resdir=RESDIR), encoding="utf-8")
    (bin_ / "git").write_text(GIT_STUB, encoding="utf-8")
    for f in bin_.iterdir():
        f.chmod(0o755)
    final = tmp_path / "final"
    env = {**os.environ, "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}", "MLAB_PYTHON": "python3",
           "MLAB_FINAL_DIR": str(final), "STUB_LOG": str(tmp_path / "calls.log"), "STUB_PORCELAIN": ""}

    def run(*args, **extra):
        (tmp_path / "calls.log").unlink(missing_ok=True)  # each call: its own calls
        p = subprocess.run(["bash", str(RUN_ALL), *args], env={**env, **extra}, capture_output=True,
                           text=True, timeout=120)
        log = tmp_path / "calls.log"
        calls = log.read_text().splitlines() if log.exists() else []
        return p, calls, final
    return run


def _exp_calls(calls):
    out = []
    for c in calls:
        w = c.split()
        if w[0] == "mlab.exp":
            out.append((w[1], w[w.index("--platform") + 1]))
    return out


def test_run_all_order(stub):
    p, calls, final = stub()
    assert p.returncode == 0, p.stderr
    assert _exp_calls(calls) == ORDER
    assert calls[0] == "mlab status --json"
    # destroy --all after every experiment
    assert sum(c == "mlab destroy --all" for c in calls) == len(ORDER)
    for i, c in enumerate(calls[1:]):
        if i % 2 == 1:
            assert c == "mlab destroy --all"
    data = json.loads((final / "run-all.json").read_text())
    assert set(data) >= {"started", "finished", "git_rev", "quick", "runs"}
    assert data["git_rev"] == "abc1234" and data["quick"] is False
    assert [(r["exp"], r["platform"]) for r in data["runs"]] == [(RESDIR.get(k, k), pl) for k, pl in ORDER]
    for r in data["runs"]:
        assert r["rc"] == 0 and r["status"] == "ok" and r["quick"] is False
        assert Path(r["dir"]).name.startswith("20270101T") and Path(r["log"]).name.endswith(".log")
        assert f"/{r['exp']}/{r['platform']}/" in r["dir"]


def test_run_all_quick_and_only(stub):
    p, calls, final = stub("--quick", "--only", "e2_pps,e6_bfd")
    assert p.returncode == 0, p.stderr
    assert _exp_calls(calls) == [o for o in ORDER if o[0] in ("e2_pps", "e6_bfd")]
    assert all("--quick" in c for c in calls if c.startswith("mlab.exp"))
    data = json.loads((final / "run-all.json").read_text())
    assert data["quick"] is True and all(r["quick"] is True for r in data["runs"])


def test_run_all_only_appends_to_existing(stub):
    stub()
    p, calls, final = stub("--only", "e4_ged:mir")
    assert p.returncode == 0, p.stderr
    assert _exp_calls(calls) == [("e4_ged", "mir")]
    data = json.loads((final / "run-all.json").read_text())
    assert len(data["runs"]) == len(ORDER) + 1
    assert data["runs"][-1]["rerun"] is True and data["reruns"][0]["only"] == ["e4_ged:mir"]
    assert re.fullmatch(r"rerun-\d{8}T\d{6}Z-01-e4_ged-mir\.log", Path(data["runs"][-1]["log"]).name)
    p, calls, final = stub("--only", "e4_ged:mir")  # the same rerun again: its own log
    data = json.loads((final / "run-all.json").read_text())
    logs = [r["log"] for r in data["runs"] if r.get("rerun")]
    assert len(logs) == 2 and len(set(logs)) == 2 and all((REPO / l).exists() or Path(l).exists() for l in logs)
    p, calls, final = stub("--only", "e4_ged")  # a bare key reruns it on every platform
    assert _exp_calls(calls) == [("e4_ged", p_) for p_ in ("vs", "vpp", "mir")]
    p, calls, final = stub("--only", "e4_ged:bmv2")
    assert p.returncode == 2 and "not in the plan" in p.stderr


def test_run_all_continues_after_failure(stub):
    p, calls, final = stub(STUB_FAIL="e4_ged")
    assert p.returncode == 1
    assert _exp_calls(calls) == ORDER  # E6-E7 still ran
    data = json.loads((final / "run-all.json").read_text())
    by = {(r["exp"], r["platform"]): r for r in data["runs"]}
    assert all(by[("e4_ged", p)]["rc"] != 0 and by[("e4_ged", p)]["status"] == "error" for p in ("vs", "vpp", "mir"))
    assert all(r["rc"] == 0 for k, r in by.items() if k[0] != "e4_ged")
    # what E4 deployed is destroyed before the next run
    i = calls.index(next(c for c in calls if c.startswith("mlab.exp e4_ged")))
    assert calls[i + 1] == "mlab destroy --all"


def test_run_all_partial_run_exits_nonzero(stub):
    p, calls, final = stub(STUB_PARTIAL="e2_pps")
    assert p.returncode == 1  # rc 0, but "partial" still needs its rerun
    assert _exp_calls(calls) == ORDER
    assert "status=partial" in p.stdout and "status=ok" in p.stdout
    data = json.loads((final / "run-all.json").read_text())
    assert {r["status"] for r in data["runs"] if r["exp"] == "e2_pps"} == {"partial"}
    assert all(r["rc"] == 0 for r in data["runs"])


def test_run_all_refuses_when_deployed(stub):
    p, calls, final = stub(STUB_STATUS=json.dumps({"containers": [{"name": "fab-mir-leaf1"}], "veths": []}))
    assert p.returncode == 2
    assert "deployed" in p.stderr
    assert _exp_calls(calls) == []
    assert not (final / "run-all.json").exists()
    p, calls, _ = stub(STUB_STATUS=json.dumps({"containers": [], "veths": ["fab00a"]}))
    assert p.returncode == 2 and _exp_calls(calls) == []


def test_run_all_refuses_dirty_tree(stub):
    p, calls, final = stub(STUB_PORCELAIN="?? tmp/fix.py\n")
    assert p.returncode == 2
    assert "tmp/fix.py" in p.stderr
    assert calls == []  # not even mlab status


def test_run_all_usage_errors(stub):
    for args in (("--only", "e9"), ("--bogus",), ("--only",)):
        p, calls, _ = stub(*args)
        assert p.returncode == 2, args
        assert _exp_calls(calls) == []


# ---------------------------------------------------------------- charts: figures and tables
def _write(root, exp, platform, run_id, summary):
    d = root / exp / platform / run_id
    d.mkdir(parents=True)
    if summary is not None:
        (d / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    return d


def test_charts_skip_incomplete_runs(tmp_path):
    base = {"platform": "mir", "e2a": [], "e2b": []}
    _write(tmp_path, "e2_pps", "mir", "20270101T000000Z", {**base, "complete": True, "status": "ok"})
    _write(tmp_path, "e2_pps", "mir", "20270101T000001Z", {**base, "status": "ok"})  # no complete
    _write(tmp_path, "e2_pps", "mir", "20270101T000002Z", None)  # interrupted: no summary
    _write(tmp_path, "e2_pps", "mir", "20270101T000003Z", {**base, "complete": True, "quick": True})
    _write(tmp_path, "e2_pps", "mir", "20270101T000004Z", {**base, "complete": True, "status": "error"})
    skipped: list = []
    runs = charts.load_runs("e2_pps", root=tmp_path, skipped=skipped)
    assert [r["run_id"] for r in runs] == ["20270101T000000Z"]
    assert sorted(why for _, why in skipped) == ["quick", "status error"]
    assert [r["run_id"] for r in charts.final_runs("e2_pps", tmp_path)] == ["20270101T000000Z"]


def _map_rows():
    rows = []
    for line in FIGURE_MAP.read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if line.startswith("|") and cells[0].startswith("fig-"):
            rows.append(cells)
    return rows


def test_figure_map_has_the_plan_rows():
    rows = _map_rows()
    assert [r[0] for r in rows] == list(charts.FINAL_FIGURES)
    head = next(l for l in FIGURE_MAP.read_text(encoding="utf-8").splitlines() if l.startswith("| our figure"))
    assert [c.strip() for c in head.strip("|").split("|")] == [
        "our figure", "experiment", "paper figure/table", "what the paper shows", "what we show"]


def test_figures_one_per_map_row(tmp_path):
    # an empty root still gives every figure (a "no run" panel), so a gap is visible, not missing
    out = tmp_path / "figs"
    assert charts.main(["figures", "--root", str(tmp_path / "empty"), "--out", str(out)]) == 0
    for row in _map_rows():
        assert (out / f"{row[0]}.png").is_file(), row[0]


@pytest.mark.parametrize("root", [common.RESULTS, charts.FINAL_ROOT], ids=["baseline", "final"])
def test_figures_from_committed_data(tmp_path, root):
    out = tmp_path / "figs"
    made = charts.figures(root, out)
    assert {p.stem for p in made} == set(charts.FINAL_FIGURES) | {"fig-components"}
    from matplotlib.image import imread
    for p in made:
        h, w = imread(p).shape[:2]
        assert w >= 6.4 * 150 - 2 and h >= 4 * 150 - 2, p  # 6.4 x 4 in per panel at 150 dpi


def test_final_colours():
    assert charts.PLATFORM_COLOURS == {"vs": charts._GREY, "vpp": charts._SLOTS[0], "mir": charts._SLOTS[1]}
    assert charts._color({"platform": "mir", "poll_sleep_usec": 100}, 0) == charts._SLOTS[1]


def test_sweep_stop_label(tmp_path):
    sizes = [{"size": [2, 2], "status": "ok", "n_switches": 4,
              "deploy": {"links_s": 0.5, "nodes_s": 40.0}, "idle_mean": {"cpu_pct": 20.0, "mem_mib": 700.0},
              "load_mean_path": {"cpu_pct": 30.0}, "host_used_mib": {"idle_median_delta": 4800},
              "flow": {"lost_pct": 0.0}},
             {"size": [4, 6], "status": "refused_ram", "need_mb": 14500, "have_mb": 9000}]
    _write(tmp_path, "e3_scale", "mir", "20270101T000000Z",
           {"platform": "mir", "complete": True, "status": "ok", "poll_sleep_usec": 100, "sizes": sizes})
    runs = charts.final_runs("e3_scale", tmp_path)
    for fig in (charts.fig_e3(runs, final=True), charts.fig_e8(runs, final=True)):
        texts = [t.get_text() for ax in fig.axes for t in ax.texts]
        assert any("stopped: RAM" in t for t in texts), texts


def test_tables_rewrite_marked_blocks(tmp_path):
    md = tmp_path / "README.md"
    md.write_text("intro\n<!-- table:e4 -->\nSTALE-CONTENT\n<!-- /table:e4 -->\nkeep\n<!-- table:nosuch -->\nx\n"
                  "<!-- /table:nosuch -->\n", encoding="utf-8")
    _write(tmp_path / "r", "e4_ged", "mir", "20270101T000000Z",
           {"platform": "mir", "complete": True, "status": "ok", "similarity": 1.0, "ged": 0, "norm": 14,
            "paper_comparable": {"similarity": 1.0, "ged": 0, "ee": 8, "variant": "production"}})
    with pytest.raises(SystemExit):  # an unknown table name is an error, not silently kept
        charts.main(["tables", "--root", str(tmp_path / "r"), "--readme", str(md)])
    md.write_text(md.read_text().split("<!-- table:nosuch")[0], encoding="utf-8")
    assert charts.main(["tables", "--root", str(tmp_path / "r"), "--readme", str(md)]) == 0
    text = md.read_text()
    assert "STALE-CONTENT" not in text and "\nintro\n<!-- table:e4 -->\n| platform |" in text and "keep" in text
    assert "| mir |" in text and "20270101T000000Z" in text
    assert re.search(r"<!-- tables-root: .*r -->", text)


def test_readme_tables_match_generated(tmp_path):
    """The committed README's tables are what `tables` generates from the root it names; running it
    twice is a no-op."""
    copy = tmp_path / "README.md"
    shutil.copy(README, copy)
    assert charts.main(["tables", "--readme", str(copy)]) == 0
    first = copy.read_text(encoding="utf-8")
    assert first == README.read_text(encoding="utf-8"), "README tables are stale: run `charts tables`"
    assert charts.main(["tables", "--readme", str(copy)]) == 0
    assert copy.read_text(encoding="utf-8") == first


def test_readme_citations_exist():
    text = README.read_text(encoding="utf-8")
    text = re.sub(r"^```.*?^```", "", text, flags=re.S | re.M)  # commands name outputs, not citations
    cited = set(re.findall(r"docs/results/[A-Za-z0-9_./-]+[A-Za-z0-9_/-]", text))
    assert cited
    missing = [c for c in sorted(cited) if not (REPO / c).exists()]
    assert not missing, missing
    for img in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", text):
        assert (README.parent / img).is_file(), img


SECTIONS = ["## 1. What we built", "## 2. Setup", "## 3. Experiments", "## 4. Known differences",
            "## 5. Reproducing"]


def test_readme_has_all_sections():
    text = README.read_text(encoding="utf-8")
    pos = [text.find(s) for s in SECTIONS]
    assert all(p >= 0 for p in pos), list(zip(SECTIONS, pos))
    assert pos == sorted(pos)
    for e in ("E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8"):
        assert re.search(rf"^### {e}\b", text, re.M), e
    exp = text[pos[2]:pos[3]]
    for part in ("**Question.**", "**Method.**", "**Paper.**", "**Verdict:"):
        assert exp.count(part) >= 8, part
    # the disclosures the write-up must keep
    for s in ("decode-syseeprom", "pmon", "seeded", "IPv6 forwarding", "pair 2", "inconclusive",
              "kernel", "mgmtd", "16 ports", "quoted"):
        assert s in text, s


# ---------------------------------------------------------------- bundle
def test_bundle_renders_tables(tmp_path):
    md = tmp_path / "x.md"
    md.write_text("# T\n\n| a | b |\n|---|---|\n| 1 | `2` |\n\n- one\n- **two**\n\n```\ncode <x>\n```\n",
                  encoding="utf-8")
    html = bundle.render(md)
    assert "<table>" in html and "<th>a</th>" in html and "<td><code>2</code></td>" in html
    assert "<li><strong>two</strong></li>" in html and "code &lt;x&gt;" in html


def test_bundle_self_contained(tmp_path):
    out = tmp_path / "results.html"
    assert bundle.main([str(README), "-o", str(out)]) == 0
    html = out.read_text(encoding="utf-8")
    assert 'src="http' not in html and 'href="http' not in html
    assert "<link" not in html and "<script" not in html
    imgs = re.findall(r"<img [^>]*src=\"([^\"]*)\"", html)
    assert imgs and all(s.startswith("data:image/png;base64,") for s in imgs)
    assert "<style>" in html and "<table>" in html


def test_bundle_missing_image_is_an_error(tmp_path):
    md = tmp_path / "x.md"
    md.write_text("![x](nope.png)\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        bundle.render(md)


def test_committed_results_html_matches_readme(tmp_path):
    """docs/results/results.html is the bundle of the committed README: a README edit needs a re-bundle."""
    committed = REPO / "docs" / "results" / "results.html"
    out = tmp_path / "results.html"
    assert bundle.main([str(README), "-o", str(out)]) == 0
    assert out.read_bytes() == committed.read_bytes(), (
        "results.html is stale: python -m mlab.exp.bundle docs/results/README.md -o docs/results/results.html")


def test_table_e3_checks(tmp_path):
    sw = {"parked": 0, "used": 9, "capacity": 4096, "tablefull_lines": 0, "log_bytes": 100,
          "var_run_fs": "overlayfs", "var_run_tmpfs": False, "mounts": ""}
    sizes = [{"size": [2, 2], "status": "ok", "n_switches": 4,
              "semantic_before_idle": {"clean": True, "switches": {f"s{i}": dict(sw) for i in range(4)}},
              "semantic_after_load": {"clean": False, "switches": {
                  "s0": dict(sw, tablefull_lines=3), "s1": {"error": "TimeoutError: x"}}}}]
    _write(tmp_path, "e3_scale", "mir", "20270101T000000Z", {"sizes": sizes, "poll_sleep_usec": 100, "platform": "mir", "complete": True, "status": "ok",
            "run_id": "20270101T000000Z"})
    md = charts.table_e3_checks(tmp_path)
    before = next(l for l in md.splitlines() if "before idle" in l)
    after = next(l for l in md.splitlines() if "after load" in l)
    assert "| 4 / 4 | true | 0 | 0 | 100 | overlayfs |" in before
    # a failed probe is shown, not counted as parked 0
    assert "2 / 4 (1 probe errors) | false | - | - | - |" in after
    assert "*No E3 run" in charts.table_e3_checks(tmp_path / "empty")


def test_e5_table_orders_next_hops_numerically(tmp_path):
    split = {"10.0.0.12": 60, "10.0.0.4": 140}
    _write(tmp_path, "e5_paths", "mir", "20270101T000000Z",
           {"n": 200, "consistent": 200, "rate": 1.0, "unattributed": 0, "idle_delta_max": 0,
            "per_spine": {"actual": split, "predicted": split}, "poll_sleep_usec": 100, "platform": "mir",
            "complete": True, "status": "ok", "run_id": "20270101T000000Z"})
    md = charts.table_e5(tmp_path)
    assert "actual split 10.0.0.4 / 10.0.0.12" in md and "| 140 / 60 | 140 / 60 |" in md
