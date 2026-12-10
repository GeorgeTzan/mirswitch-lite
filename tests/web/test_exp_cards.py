"""The experiments API (Lab room cards): list, runs, figures, raw data, run jobs.
The experiment process and the lab are faked; figures are drawn for real (matplotlib Agg)."""
import io
import json
import sys
import tarfile
import threading
import time

import pytest
from fastapi.testclient import TestClient

from mirweb import experiments
from mlab import cli
from mlab.exp import REGISTRY
from tests.web.conftest import ORIGIN, UNSAFE

RUN = "20261207T061826Z"
E5_SUMMARY = {
    "exp": "e5_paths", "platform": "mir", "run_id": RUN, "complete": True, "status": "ok",
    "quick": True, "started": "2026-12-07T06:18:26Z", "finished": "2026-12-07T06:20:19Z",
    "git_rev": "edde559", "rate": 1.0, "consistent": 10, "n": 10, "unattributed": 0,
    "members": {"10.0.0.0": "Ethernet0", "10.0.0.4": "Ethernet4"},
    "per_spine": {"actual": {"10.0.0.0": 6, "10.0.0.4": 4}, "predicted": {"10.0.0.0": 6, "10.0.0.4": 4}},
}


def _write_run(root, exp_dir, platform, run_id, summary):
    d = root / exp_dir / platform / run_id
    d.mkdir(parents=True)
    if summary is not None:
        (d / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    return d


@pytest.fixture
def results(tmp_path):
    root = tmp_path / "results"
    d = _write_run(root, "e5_paths", "mir", RUN, E5_SUMMARY)
    (d / "flows.json").write_text("[]\n", encoding="utf-8")
    (d / "evil-link").symlink_to("/etc/passwd")  # a link in a run dir is never packed
    _write_run(root, "e5_paths", "vs", "20261207T070000Z", None)  # running/interrupted: no summary
    _write_run(root, "e5_paths", "vs", "20261207T080000Z",
               {**E5_SUMMARY, "platform": "vs", "run_id": "20261207T080000Z", "status": "error",
                "error": "leaf1 not converged"})
    _write_run(root, "e1_features", "vs", "20261207T112320Z",
               {"complete": True, "status": "ok", "quick": False, "passed": 4, "failed": 7,
                "not_attempted": 1, "features": [{"name": "BGP", "pass": True}]})
    return root


@pytest.fixture
def exp_client(make_app, tmp_path, results, deployed):
    app, pw = make_app(results_root=str(results), figure_cache=str(tmp_path / "figcache"))
    c = TestClient(app, base_url=ORIGIN)
    assert c.post("/api/login", json={"user": "alice", "password": pw}, headers=UNSAFE).status_code == 204
    deployed([])
    return c


@pytest.fixture
def fake_proc(monkeypatch):
    """The experiment process: records argv, prints two lines, waits for `gate`, returns rc."""
    st = {"argv": [], "gate": threading.Event(), "rc": 0}
    st["gate"].set()

    def run(argv, cwd, log, timeout):
        st["argv"].append(argv)
        log("deploy fab on mir")
        st["gate"].wait(5)
        log("/repo/docs/results/e5_paths/mir/20261208T000000Z")
        return st["rc"]
    monkeypatch.setattr(experiments, "_run_process", run)
    return st


def _job(c, job, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        j = c.get(f"/api/jobs/{job}").json()
        if j["state"] != "running":
            return j
        time.sleep(0.02)
    raise AssertionError("job still running")


def _run(c, name="e5", platform="mir", quick=True):
    return c.post(f"/api/exp/{name}", json={"platform": platform, "quick": quick}, headers=UNSAFE)


def test_list_names_paper_figures_and_platforms(exp_client):
    r = exp_client.get("/api/exp")
    assert r.status_code == 200
    exps = {e["name"]: e for e in r.json()["experiments"]}
    assert set(exps) == set(REGISTRY)  # every registered experiment, nothing else
    assert exps["e5"]["paper"] == "Fig. 13" and exps["e7"]["paper"] == "Fig. 14"
    assert exps["e2_pps"]["paper"] == "Fig. 8a/8b"
    assert set(exps["e5"]["platforms"]) == {"vs", "vpp", "mir"}
    assert exps["e5"]["figures"] == ["Fig. 13"] and exps["e1"]["figures"] == []
    assert r.json()["running"] is None


def test_runs_listed_with_status_and_highlights(exp_client):
    runs = exp_client.get("/api/exp/e5/runs").json()
    assert [(x["platform"], x["run_id"], x["status"]) for x in runs] == [
        ("mir", RUN, "ok"), ("vs", "20261207T080000Z", "error")]  # no summary: not listed
    mir = runs[0]
    assert mir["quick"] is True and mir["highlights"]["rate"] == 1.0
    assert mir["highlights"]["consistent"] == 10 and mir["duration_s"] == 113
    assert runs[1]["error"] == "leaf1 not converged"
    e1 = exp_client.get("/api/exp/e1/runs").json()
    assert e1[0]["highlights"] == {"passed": 4, "failed": 7, "not_attempted": 1}
    assert exp_client.get("/api/exp/nosuch/runs").status_code == 404


@pytest.mark.parametrize("rid", ["..%2F..%2Fetc", "..", "20261207T061826", "20261207T061826Z.",
                                 "x20261207T061826Z", "%2Fetc%2Fpasswd", "2026120AT061826Z"])
def test_run_id_validated(exp_client, rid):
    for tail in ("figure.png", "raw.tar.gz"):
        r = exp_client.get(f"/api/exp/e5/runs/{rid}/{tail}")
        assert r.status_code == 404, (rid, tail)


def test_traversal_in_path_and_query_refused(exp_client):
    assert exp_client.get("/api/exp/e5/runs/../../etc/figure.png").status_code == 404
    assert exp_client.get(f"/api/exp/e5/runs/{RUN}/figure.png?platform=..").status_code == 404
    assert exp_client.get(f"/api/exp/e5/runs/{RUN}/figure.png?fig=7").status_code == 404
    assert exp_client.get(f"/api/exp/e5/runs/20261207T999999Z/figure.png").status_code == 404


def test_figure_rendered_on_demand_and_cached(exp_client, monkeypatch):
    from mirswitch.exp import e5_paths
    calls = []
    real = e5_paths.fig_e5

    def counting(runs):
        calls.append([r["run_id"] for r in runs])
        return real(runs)
    monkeypatch.setattr(e5_paths, "fig_e5", counting)
    r = exp_client.get(f"/api/exp/e5/runs/{RUN}/figure.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content.startswith(b"\x89PNG")
    assert exp_client.get(f"/api/exp/e5/runs/{RUN}/figure.png?platform=mir").content == r.content
    assert calls == [[RUN]]  # drawn once, from this run only, then served from the cache


def test_no_figure_for_a_table_experiment_or_a_failed_run(exp_client):
    r = exp_client.get("/api/exp/e1/runs/20261207T112320Z/figure.png")
    assert r.status_code == 404 and "no figure" in r.json()["detail"]
    r = exp_client.get("/api/exp/e5/runs/20261207T080000Z/figure.png")
    assert r.status_code == 404 and "leaf1 not converged" in r.json()["detail"]


def test_raw_download_streams_the_run_dir(exp_client):
    r = exp_client.get(f"/api/exp/e5/runs/{RUN}/raw.tar.gz")
    assert r.status_code == 200 and r.headers["content-type"] == "application/gzip"
    assert f"e5_paths-mir-{RUN}.tar.gz" in r.headers["content-disposition"]
    with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz") as t:
        names = sorted(t.getnames())
        assert all(m.isfile() or m.isdir() for m in t.getmembers())
    base = f"e5_paths-mir-{RUN}"
    assert names == [base, f"{base}/flows.json", f"{base}/summary.json"]  # no symlink


def test_raw_skips_files_under_a_symlinked_directory(exp_client, results, tmp_path):
    """The "symlinked parent" guard tested paths relative to the run dir,
    which resolve against the process cwd, so it never caught a link. It checks the real
    paths under the run directory now."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("not part of the run\n", encoding="utf-8")
    d = results / "e5_paths" / "mir" / RUN
    (d / "linkdir").symlink_to(outside, target_is_directory=True)
    (d / "sub").mkdir()
    (d / "sub" / "ok.txt").write_text("1\n", encoding="utf-8")
    assert experiments._linked(d, d / "linkdir" / "secret.txt") is True
    assert experiments._linked(d, d / "linkdir") is True
    assert experiments._linked(d, d / "sub" / "ok.txt") is False
    assert experiments._linked(d, tmp_path / "elsewhere.txt") is True  # not under d
    r = exp_client.get(f"/api/exp/e5/runs/{RUN}/raw.tar.gz")
    with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz") as t:
        names = t.getnames()
    base = f"e5_paths-mir-{RUN}"
    assert f"{base}/sub/ok.txt" in names
    assert not [n for n in names if "linkdir" in n or "secret" in n]


def test_raw_one_at_a_time_per_user_and_rate_limited(exp_client, monkeypatch):
    """Each raw.tar.gz gzips up to 512 MiB in a worker thread; parallel
    clicks or a script could tie up CPU and /tmp. One in flight per user, and a few a minute."""
    gate, started = threading.Event(), threading.Event()
    real = experiments.Experiments.raw

    def slow(self, *a):
        started.set()
        gate.wait(5)
        return real(self, *a)
    monkeypatch.setattr(experiments.Experiments, "raw", slow)
    url = f"/api/exp/e5/runs/{RUN}/raw.tar.gz"
    got = []
    th = threading.Thread(target=lambda: got.append(exp_client.get(url).status_code))
    th.start()
    assert started.wait(5)
    r = exp_client.get(url)
    assert r.status_code == 429 and "one raw download at a time" in r.json()["detail"]
    gate.set()
    th.join(5)
    assert got == [200]
    codes = [exp_client.get(url).status_code for _ in range(experiments.RAW_RATE[0])]
    assert codes == [200] * (experiments.RAW_RATE[0] - 1) + [429]


def test_exp_run_is_a_job_with_a_fixed_argv(exp_client, fake_proc):
    r = _run(exp_client)
    assert r.status_code == 202
    j = _job(exp_client, r.json()["job"])
    assert j["state"] == "done" and j["kind"] == "exp e5"
    assert fake_proc["argv"] == [[sys.executable, "-m", "mlab.exp", "e5", "--platform", "mir", "--quick"]]
    assert j["log_tail"][0].startswith("python -m mlab.exp e5 --platform mir --quick")
    assert _job(exp_client, _run(exp_client, quick=False).json()["job"])["state"] == "done"
    assert fake_proc["argv"][-1][-1] == "mir"  # a full run: no --quick


def test_exp_failed_process_is_a_failed_job(exp_client, fake_proc):
    fake_proc["rc"] = 1
    j = _job(exp_client, _run(exp_client).json()["job"])
    assert j["state"] == "failed" and "exit code 1" in j["log_tail"][-1]


def test_exp_body_validated(exp_client, fake_proc):
    assert _run(exp_client, name="nosuch").status_code == 404
    assert _run(exp_client, platform="bmv2").status_code == 400
    assert _run(exp_client, name="vpp_txoff", platform="mir").status_code == 400
    for body in ({"platform": "mir", "quick": "yes"}, {"platform": "mir"}, {"quick": True},
                 {"platform": "mir", "quick": 1}, {"platform": "mir --out /tmp", "quick": True}):
        assert exp_client.post("/api/exp/e5", json=body, headers=UNSAFE).status_code in (400, 422), body
    assert fake_proc["argv"] == []


def test_one_experiment_globally(exp_client, fake_proc):
    fake_proc["gate"].clear()
    first = _run(exp_client).json()["job"]
    try:
        r = _run(exp_client, name="e7", platform="vs")
        assert r.status_code == 409 and r.json()["busy"] == first
        running = exp_client.get("/api/exp").json()["running"]
        assert running == {"job": first, "name": "e5", "platform": "mir", "quick": True}
    finally:
        fake_proc["gate"].set()
    assert _job(exp_client, first)["state"] == "done"
    assert exp_client.get("/api/exp").json()["running"] is None
    assert len(fake_proc["argv"]) == 1


def test_exp_takes_lab_lock(exp_client, fake_proc):
    fake_proc["gate"].clear()
    first = _run(exp_client).json()["job"]
    try:
        assert exp_client.app.state.lab_lock.owner == first
        d = exp_client.post("/api/lab/deploy", json={"topo": "fabric", "platform": "vs"}, headers=UNSAFE)
        assert d.status_code == 409 and d.json()["busy"] == first
        f = exp_client.post("/api/faults/link", json={"topo": "fabric", "platform": "vs", "switch": "spine1",
                                                      "port": "Ethernet0", "action": "down"}, headers=UNSAFE)
        assert f.status_code == 409 and f.json()["busy"] == first
    finally:
        fake_proc["gate"].set()
    _job(exp_client, first)
    assert exp_client.app.state.lab_lock.owner is None
    # and the other way round: a deploy (or a cut, or a volley) running refuses an experiment
    for lock in ("lab_lock", "fault_lock", "flows_lock"):
        getattr(exp_client.app.state, lock).acquire("otherjob")
        try:
            r = _run(exp_client)
            assert r.status_code == 409 and r.json()["busy"] == "otherjob", lock
        finally:
            getattr(exp_client.app.state, lock).release()
    assert len(fake_proc["argv"]) == 1


def test_exp_needs_a_clean_lab(exp_client, fake_proc, deployed):
    deployed([("fab", "mir")])
    r = _run(exp_client)
    assert r.status_code == 409 and "not clean" in r.json()["detail"]
    assert fake_proc["argv"] == []


def test_exp_three_per_hour_per_user(exp_client, fake_proc, monkeypatch):
    codes = []
    for _ in range(4):
        r = _run(exp_client)
        codes.append(r.status_code)
        if r.status_code == 202:
            _job(exp_client, r.json()["job"])
    assert codes == [202, 202, 202, 429]
    # refused runs (busy, lab not clean) do not use up the hour's budget: see test above


def test_lab_clear_destroys_everything_as_a_job(exp_client, monkeypatch):
    called = []
    monkeypatch.setattr(cli, "destroy_all", lambda: called.append(1))
    r = exp_client.post("/api/lab/clear", headers=UNSAFE)
    assert r.status_code == 202
    j = _job(exp_client, r.json()["job"])
    assert j["state"] == "done" and j["kind"] == "clear" and called == [1]
    exp_client.app.state.lab_lock.acquire("deployjob")
    try:
        assert exp_client.post("/api/lab/clear", headers=UNSAFE).status_code == 409
    finally:
        exp_client.app.state.lab_lock.release()
