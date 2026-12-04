"""Charts from the committed results under docs/results/.

    python -m mlab.exp.charts --out docs/results/figures --e2-runs vs/20261202T232954Z \
        vpp/20261202T234207Z vpp/20261202T235553Z      (baseline figures)
    python -m mlab.exp.charts --out docs/results/figures/evpp --only e2 --e2-runs vpp/<id> mir/<id>
    python -m mlab.exp.charts figures --root docs/results/final --out docs/results/figures
    python -m mlab.exp.charts tables --root docs/results/final

`figures` writes one PNG per row of docs/results/figure-map.md (FINAL_FIGURES; 6.4 x 4 in per
panel, 150 dpi, vs grey / vpp blue / mir orange, the source run dirs in the footer) and `tables`
rewrites the <!-- table:<name> --> blocks of docs/results/README.md (TABLES).

Layout read: docs/results/<exp>/<platform>/<run_id>/summary.json. A run counts only if its
summary.json has "complete": true, is not a quick run and its status is not "error" (common.load_runs;
the runs left out are listed on stderr). Runs named in a newer summary's "supersedes" are never
charted, and by default only the newest run per series key (platform, poll-sleep) is used.
The vpp idle study has its own layout (docs/results/vpp-idle/trials3/<value>/summary.json).

Each fig_* builds a matplotlib Figure (inspectable in tests); e2a/e2b/e3/e8/e6/... save it
and return the PNG path. Legend entries name the run: "<platform> (<run_id>)", or for a VPP-based platform
"<platform> (<run_id>, poll-sleep <usec|unset>)".
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import textwrap
from pathlib import Path
from typing import Callable, Iterable

import matplotlib

matplotlib.use("Agg")
from matplotlib.figure import Figure  # noqa: E402
from matplotlib.transforms import blended_transform_factory  # noqa: E402

from mlab.exp import common  # noqa: E402
from mlab.exp.e3_scale import SWAP_LIMIT_MIB  # noqa: E402

REPO_ROOT = common.REPO_ROOT
RESULTS = common.RESULTS
FIGURES = RESULTS / "figures"

# Categorical slots in fixed order (reference palette, light mode). Color follows the series.
_SLOTS = ["#257de0", "#f47230", "#00b894", "#6a4ce2", "#008a17"]
# Platform colours (as E5/E7): vs grey, vpp blue, mir orange; vpp with poll-sleep
# unset (baseline study) green. Other series take the remaining slots.
_GREY = "#8a8a8a"
_FIXED = {("vs", None): _GREY, ("vpp", 100): _SLOTS[0], ("vpp", None): _SLOTS[2], ("mir", 100): _SLOTS[1]}
_TEXT = "#191919"
_TEXT2 = "#666666"
_GRID = "#e0e0e0"
PLATFORM_COLOURS = {"vs": _GREY, "vpp": _SLOTS[0], "mir": _SLOTS[1]}  # vs grey, vpp blue, mir orange
_FINAL_NOTE = (" mir = MirSwitch-lite (container, af_packet); vs = stock SONiC-VS; vpp = stock SONiC-VPP. "
               "Measured on one 8-vCPU VM; paper values are not plotted.")
_STOP_LABEL = {"swap_pressure": "stopped: swap", "refused_ram": "stopped: RAM", "error": "error"}
VPP_IDLE_VALUES = ("unset", "10", "100", "1000")


# ---------------------------------------------------------------- loading / selection
load_runs = common.load_runs
series_key = common.series_key
_rel = common.rel_path


def select(runs: Iterable[dict], key: Callable[[dict], tuple] = series_key) -> list[dict]:
    """Drop superseded runs, then keep the newest run per key. Newest last."""
    runs = list(runs)
    gone: set[str] = set()
    for r in runs:
        sup = r.get("supersedes") or []
        for s in [sup] if isinstance(sup, str) else sup:
            gone.add("/".join(str(s).strip("/").split("/")[-2:]))
    keep: dict = {}
    for r in sorted(runs, key=lambda r: r["run_id"]):
        if f"{r['platform']}/{r['run_id']}" in gone:
            continue
        keep[key(r)] = r
    return sorted(keep.values(), key=lambda r: (r["run_id"], r["platform"]))


def load_vpp_idle(root: Path | None = None) -> list[dict]:
    """The 3-trial poll-sleep study (docs/results/vpp-idle/trials3/<value>/summary.json)."""
    base = Path(root or RESULTS) / "vpp-idle" / "trials3"
    out = []
    for v in VPP_IDLE_VALUES:
        f = base / v / "summary.json"
        if not f.is_file():
            continue
        data = json.loads(f.read_text(encoding="utf-8"))
        if data.get("complete") is not True:
            continue
        data.setdefault("platform", "vpp")
        data.setdefault("run_id", f"trials3/{v}")
        data["_path"] = _rel(f)
        out.append(data)
    return out


def label(run: dict) -> str:
    if "poll_sleep_usec" in run:
        v = run["poll_sleep_usec"]
        return f"{run.get('platform')} ({run['run_id']}, poll-sleep {'unset' if v is None else v})"
    return f"{run.get('platform')} ({run['run_id']})"


def _color(run: dict, i: int) -> str:
    return _FIXED.get(series_key(run), _SLOTS[3 + i % 2])


# ---------------------------------------------------------------- figure helpers
PANEL = (6.4, 4.0)  # shared style: inches per panel, 150 dpi; at most 2 panels per row


def _figure(title: str, ncols: int, size: tuple[float, float], final: bool = False) -> tuple[Figure, list]:
    """One row of ncols panels at `size`; final=True: the shared style, PANEL per panel in a grid of
    at most 2 columns (unused cells hidden)."""
    if final:
        cols = min(ncols, 2)
        rows = -(-ncols // cols)
        fig = Figure(figsize=(PANEL[0] * cols, PANEL[1] * rows), dpi=150, layout="constrained")
        grid = fig.subplots(rows, cols, squeeze=False).ravel().tolist()
        for ax in grid[ncols:]:
            ax.set_visible(False)
        axes = grid[:ncols]
    else:
        fig = Figure(figsize=size, dpi=150, layout="constrained")
        axes = fig.subplots(1, ncols, squeeze=False)[0].tolist()
    fig.suptitle(title, color=_TEXT, fontsize=11 if final else 12, fontweight="bold")
    for ax in axes:
        ax.grid(True, color=_GRID, linewidth=0.6)
        ax.set_axisbelow(True)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        ax.tick_params(colors=_TEXT2, labelsize=8)
    return fig, axes


def _sources(fig: Figure, runs: Iterable[dict], note: str = "") -> None:
    width = int(fig.get_figwidth() * 15.5)
    lines = [textwrap.fill(note, width=width)] if note else []
    paths = "; ".join(r["_path"] for r in runs) or "none (no complete full run)"
    lines.append(textwrap.fill("Source: " + paths, width=width, break_on_hyphens=False))
    fig.get_layout_engine().set(h_pad=0.08)
    fig.supxlabel("\n".join(lines), fontsize=6.5, color=_TEXT2, ha="left", x=0.01)


def _legend(ax, **kw) -> None:
    if ax.get_legend_handles_labels()[0]:
        ax.legend(fontsize=7.5, frameon=False, labelcolor=_TEXT, **kw)


def _med_range(vals: list[float]) -> tuple[float, float, float]:
    return statistics.median(vals), min(vals), max(vals)


def _save(fig: Figure, out: Path | None, name: str) -> Path:
    out = Path(out or FIGURES)
    out.mkdir(parents=True, exist_ok=True)
    p = out / name
    fig.savefig(p, dpi=150, facecolor="white")
    return p


def _ok_trials(trials: list[dict]) -> list[dict]:
    """Trials with a measurement; recorded failures ({"error"}) are left out."""
    return [t for t in trials if t.get("rx_pps") is not None and t.get("lost_pct") is not None]


def _mark_failed(ax, x: float, c: str, text: str) -> None:
    """A point with no measurement: an x on the axis and why (n_ok/n)."""
    ax.plot([x], [0], marker="x", markersize=9, markeredgewidth=2, color=c, linestyle="none",
            clip_on=False, zorder=4)
    ax.annotate(text, (x, 0), xytext=(0, 8), textcoords="offset points", ha="center",
                fontsize=7, color=_TEXT)


def _errorbar(ax, xs, vals, c, lab=None):
    """Median line with min/max bars; a None in vals is a gap in the line."""
    nan = float("nan")
    med = [nan if v is None else v[0] for v in vals]
    lo = [0 if v is None else v[0] - v[1] for v in vals]
    hi = [0 if v is None else v[2] - v[0] for v in vals]
    ax.errorbar(xs, med, yerr=[lo, hi], color=c, marker="o", markersize=5, linewidth=2, capsize=3,
                label=lab)


# ---------------------------------------------------------------- E2
def fig_e2a(runs: list[dict]) -> Figure:
    runs = select(runs)
    fig, (a1, a2) = _figure("E2a — cf. paper Fig. 8a: single-port rate vs packet size", 2, (11, 4.6))
    any_failed = False
    for i, r in enumerate(runs):
        rows = sorted(r.get("e2a", []), key=lambda x: x["length"])
        c = _color(r, i)
        xs, pps, loss = [], [], []
        for x in rows:
            trials = x.get("trials", [])
            ok = _ok_trials(trials)
            xs.append(x["length"])
            pps.append(_med_range([t["rx_pps"] / 1000 for t in ok]) if ok else None)
            loss.append(_med_range([t["lost_pct"] for t in ok]) if ok else None)
            if len(ok) < len(trials):
                any_failed = True
                for ax, v in ((a1, pps[-1]), (a2, loss[-1])):
                    if v is None:
                        _mark_failed(ax, x["length"], c, f"0/{len(trials)} ok")
                    else:
                        ax.annotate(f"{len(ok)}/{len(trials)} ok", (x["length"], v[0]), xytext=(0, 8),
                                    textcoords="offset points", ha="center", fontsize=7, color=_TEXT)
        _errorbar(a1, xs, pps, c, label(r))
        _errorbar(a2, xs, loss, c, label(r))
    a1.set_xlabel("UDP payload length (B)", fontsize=9)
    a1.set_ylabel("received kpps (median, bars = min/max of 3)", fontsize=9)
    a1.set_ylim(bottom=0)
    a2.set_xlabel("UDP payload length (B)", fontsize=9)
    a2.set_ylabel("receiver loss %", fontsize=9)
    a2.set_ylim(0, 100)
    _legend(a1, loc="lower left")
    note = ("One iperf3 UDP sender (-b 0), h1 -> h2 across fabric.yml (leaf -> spine -> leaf); generator, switches and "
            "receiver share one 8-vCPU VM. Rates are not hardware ceilings.")
    if any_failed:
        note += " n/m ok = trials with a result; x = no trial succeeded (failed trials are recorded, not plotted)."
    _sources(fig, runs, note)
    return fig


def fig_e2b(runs: list[dict]) -> Figure:
    runs = select(runs)
    fig, (a1, a2) = _figure("E2b — cf. paper Fig. 8b: switch-level rate vs ports (128 B)", 2, (11, 4.6))
    any_failed = False
    for i, r in enumerate(runs):
        rows = sorted(r.get("e2b", []), key=lambda x: x["ports"])
        xs = [x["ports"] for x in rows]
        c = _color(r, i)
        totals = [x.get("rx_pps_total") for x in rows]
        a1.plot(xs, [float("nan") if v is None else v / 1000 for v in totals], color=c, marker="o",
                markersize=6, linewidth=2, label=label(r))
        loss = []
        for x, total in zip(rows, totals):
            pairs = x.get("pairs") or len(x.get("per_pair", []))
            ok = [p for p in x.get("per_pair", []) if p.get("lost_pct") is not None]
            loss.append(_med_range([p["lost_pct"] for p in ok]) if ok else None)
            if total is None:  # the total is only defined when every pair succeeded
                any_failed = True
                _mark_failed(a1, x["ports"], c, f"{len(ok)}/{pairs} pairs ok")
            if not ok:
                _mark_failed(a2, x["ports"], c, f"0/{pairs} pairs ok")
            elif len(ok) < pairs:
                ax_v = loss[-1][0]
                a2.annotate(f"{len(ok)}/{pairs} ok", (x["ports"], ax_v), xytext=(0, 8),
                            textcoords="offset points", ha="center", fontsize=7, color=_TEXT)
        _errorbar(a2, xs, loss, c, label(r))
    for ax in (a1, a2):
        ax.set_xscale("log", base=2)
        ax.set_xticks([2, 4, 8, 16], ["2", "4", "8", "16"])
        ax.set_xlabel("front-panel ports in use (pairs = ports / 2)", fontsize=9)
    a1.set_ylabel("aggregate received kpps (1 trial)", fontsize=9)
    a1.set_ylim(bottom=0)
    a2.set_ylabel("per-pair loss %: median, bars = min/max", fontsize=9)
    a2.set_ylim(0, 100)
    _legend(a1, loc="upper left")
    note = "One trial per point (no variance). One iperf3 sender per pair, all on the same 8-vCPU VM."
    if any_failed:
        note += " x = no aggregate (not every pair succeeded); the line has a gap there."
    _sources(fig, runs, note)
    return fig


# ---------------------------------------------------------------- E3 / E8
def _sizes(run: dict) -> list[dict]:
    out = []
    for z in run.get("sizes", []):
        z = dict(z)
        z.setdefault("n_switches", sum(z["size"]))
        out.append(z)
    return sorted(out, key=lambda z: z["n_switches"])


def _mark_stops(ax, run: dict, i: int, getter: Callable[[dict], float | None]) -> None:
    trans = blended_transform_factory(ax.transData, ax.transAxes)
    for z in _sizes(run):
        st = z.get("status", "ok")
        if st == "ok":
            continue
        text = _STOP_LABEL.get(st, st)
        if st == "error" and z.get("swap_pressure"):
            text = "error; stopped: swap"
        y = getter(z) if st != "refused_ram" else None
        if y is None:
            ax.text(z["n_switches"], 0.04 + 0.06 * i, f"{run.get('platform', '')} {text} ({_sz(z)})".strip(),
                    transform=trans,
                    fontsize=7, color=_TEXT, ha="center", va="bottom")
        else:
            ax.plot([z["n_switches"]], [y], marker="o", markersize=11, markerfacecolor="none",
                    markeredgecolor=_TEXT, linewidth=0)
            ax.annotate(text, (z["n_switches"], y), xytext=(-8, 10), textcoords="offset points",
                        fontsize=7, color=_TEXT, ha="right")


def _sz(z: dict) -> str:
    return "x".join(str(v) for v in z["size"])


def _plot_sizes(ax, run, i, getter, **kw):
    pts = [(z["n_switches"], getter(z)) for z in _sizes(run) if z.get("status") != "refused_ram"]
    pts = [(x, y) for x, y in pts if y is not None]
    if pts:
        ax.plot([p[0] for p in pts], [p[1] for p in pts], color=_color(run, i), marker="o",
                markersize=5, linewidth=2, **kw)


def _size_ticks(axes, runs):
    ticks = {}
    for r in runs:
        for z in _sizes(r):
            ticks[z["n_switches"]] = f"{z['n_switches']}\n{_sz(z)}"
    for ax in axes:
        ax.set_xticks(sorted(ticks), [ticks[k] for k in sorted(ticks)])
        ax.set_xlabel("switches (spines x leaves)", fontsize=9)


def _get(z: dict, *keys):
    for k in keys:
        if not isinstance(z, dict) or k not in z or z[k] is None:
            return None
        z = z[k]
    return z


def fig_e3(runs: list[dict], final: bool = False) -> Figure:
    runs = select(runs)
    fig, (a1, a2, a3) = _figure("E3 — cf. paper Fig. 9a/9b/9c: CPU, RAM and loss vs switch count",
                                3, (15, 5.0), final)
    mem_total = None
    for i, r in enumerate(runs):
        lab = label(r)
        cpu_load = lambda z: _get(z, "load_mean_path", "cpu_pct")  # noqa: E731
        cpu_idle = lambda z: _get(z, "idle_mean", "cpu_pct")  # noqa: E731
        _plot_sizes(a1, r, i, cpu_load, label=lab)
        _plot_sizes(a1, r, i, cpu_idle, linestyle="--")
        _mark_stops(a1, r, i, cpu_load)

        def host_gib(z):
            v = _get(z, "host_used_mib", "idle_median_delta")
            return None if v is None else v / 1024

        def docker_gib(z):
            v = _get(z, "idle_mean", "mem_mib")
            return None if v is None else v * z["n_switches"] / 1024
        _plot_sizes(a2, r, i, host_gib, label=lab)
        _plot_sizes(a2, r, i, docker_gib, linestyle="--")
        _mark_stops(a2, r, i, host_gib)
        loss = lambda z: _get(z, "flow", "lost_pct")  # noqa: E731
        _plot_sizes(a3, r, i, loss, label=lab)
        _mark_stops(a3, r, i, loss)
        for z in _sizes(r):
            mem_total = _get(z, "host_before", "mem_total_mib") or mem_total
    a1.set_title("(a) CPU % per switch (100 % = 1 core)\nsolid: under load, flow-path mean; dashed: idle",
                 fontsize=8.5, color=_TEXT2)
    a1.set_ylim(bottom=0)
    a2.set_title("(b) RAM of the whole fabric (GiB)\nsolid: host MemTotal-MemAvailable delta; "
                 "dashed: sum of docker stats", fontsize=8.5, color=_TEXT2)
    a2.set_ylim(bottom=0)
    if mem_total:
        a2.axhline(mem_total / 1024, color=_TEXT2, linewidth=1, linestyle=":")
        a2.text(0.02, mem_total / 1024, f"VM RAM {mem_total / 1024:.1f} GiB", fontsize=7, color=_TEXT2,
                va="bottom", transform=blended_transform_factory(a2.transAxes, a2.transData))
        a2.set_ylim(0, mem_total / 1024 * 1.15)
    a3.set_title("(c) receiver loss % (128 B UDP at 20 Mbit/s, first -> last leaf)",
                 fontsize=8.5, color=_TEXT2)
    losses = [_get(z, "flow", "lost_pct") for r in runs for z in _sizes(r)]
    losses = [v for v in losses if v is not None]
    a3.set_ylim(0, max([5.0] + [v * 1.2 for v in losses]))
    if losses and max(losses) == 0:
        a3.text(0.5, 0.5, "0.0 % loss at every measured size", transform=a3.transAxes, ha="center",
                fontsize=9, color=_TEXT)
    _size_ticks((a1, a2, a3), runs)
    _legend(a3, loc="upper left")
    _sources(fig, runs, ("Each size: deploy, BGP wait, 60 s idle (3 docker-stats samples), 30 s flow with "
             "one stats sample at t=15 s. The sweep stops after a size refused by the RAM check or whose swap use grew by "
             f"more than {SWAP_LIMIT_MIB} MiB (circled, labelled); a smaller swap growth is in the E3 table.")
             + (_FINAL_NOTE if final else ""))
    return fig


def fig_e8(runs: list[dict], final: bool = False) -> Figure:
    runs = select(runs)
    fig, (ax,) = _figure("E8 — cf. paper Fig. 10: construction time vs topology size", 1, (8, 5.0), final)

    def build_s(z):
        d = z.get("deploy") or {}
        if d.get("links_s") is None or d.get("nodes_s") is None:
            return None
        return d["links_s"] + d["nodes_s"]  # = total_s; ready_s is cumulative and never added
    for i, r in enumerate(runs):
        _plot_sizes(ax, r, i, build_s, label=label(r))
        _mark_stops(ax, r, i, build_s)
    ax.set_ylabel("construction time links_s + nodes_s (s)", fontsize=9)
    ax.set_ylim(bottom=0)
    _size_ticks((ax,), runs)
    _legend(ax, loc="upper left")
    _sources(fig, runs, ("Construction = links_s + nodes_s (= total_s) from mlab deploy. "
             "BGP convergence is not included.") + (_FINAL_NOTE if final else ""))
    return fig


# ---------------------------------------------------------------- E6
def fig_e6(runs: list[dict], final: bool = False) -> Figure:
    runs = select(runs)
    fig, (a2, a1) = _figure("E6 — cf. paper §2.2.1 BFD claim: BFD 100 ms x 3 stability and failover",
                            2, (12, 5.0), final)
    n = max(len(runs), 1)
    w = 0.7 / n
    for i, r in enumerate(runs):
        c = _color(r, i)
        trials = _get(r, "failover", "trials") or []
        for j, key in enumerate(("detection_ms", "reroute_gap_ms")):
            vals = [t[key] for t in trials if t.get(key) is not None]
            if not vals:
                continue
            x = j + (i - (n - 1) / 2) * w
            xs = [x + (k - (len(vals) - 1) / 2) * w * 0.06 for k in range(len(vals))]
            a1.scatter(xs, vals, s=18, color=c, alpha=0.8, label=label(r) if j == 0 else None,
                       edgecolors="white", linewidths=0.5)
            med = statistics.median(vals)
            a1.plot([x - w * 0.4, x + w * 0.4], [med, med], color=_TEXT, linewidth=2)
            a1.annotate(f"median {med:.0f}", (x + w * 0.42, med), fontsize=7, color=_TEXT, va="center")
        idle = _get(r, "phases", "idle", "state_changes")
        load = _get(r, "phases", "load", "state_changes")
        x0 = (i - (n - 1) / 2) * w
        bars = a2.bar([x0, 1 + x0], [idle or 0, load or 0], width=w * 0.9, color=c, label=label(r))
        for b, v in zip(bars, (idle, load)):
            a2.annotate("n/a" if v is None else str(v), (b.get_x() + b.get_width() / 2, b.get_height()),
                        xytext=(0, 2), textcoords="offset points", ha="center", fontsize=7.5, color=_TEXT)
        ld = _get(r, "phases", "load", "load") or {}
        if ld:
            a2.annotate(f"{ld.get('rx_pps', 0) / 1000:.0f} kpps\n{ld.get('lost_pct')} % loss",
                        (1 + x0, 0), xytext=(0, 4), textcoords="offset points", ha="center",
                        fontsize=6.5, color="white" if (load or 0) > 60 else _TEXT, va="bottom")
    a1.axhline(300, color=_TEXT2, linestyle=":", linewidth=1)
    a1.text(0.5, 300, "100 ms x 3 = 300 ms", fontsize=7, color=_TEXT2, va="bottom", ha="center")
    a1.set_xlim(-0.55, 1.6)
    a1.set_xticks([0, 1], ["detection_ms\n(poll upper bound)", "reroute_gap_ms\n(ping -i 0.01 gap)"])
    a1.set_ylabel("ms (10 link-down trials per platform)", fontsize=9)
    a1.set_ylim(0, None)
    a1.set_title("(c) failover: leaf1 uplink set down", fontsize=8.5, color=_TEXT2)
    a2.set_xticks([0, 1], ["(a) idle, 300 s", "(b) under max-rate UDP, 300 s"])
    a2.set_ylabel("BFD state changes seen by 1 s polling (4 switches)", fontsize=9)
    a2.set_title("(a)/(b) stability; label in bar = load achieved", fontsize=8.5, color=_TEXT2)
    _legend(a1, loc="lower left")
    _legend(a2, loc="upper left")
    _sources(fig, runs, ("BFD runs in FRR bfdd in software; whether VPP holds BFD sessions is recorded per "
             "VPP-based run (bfd_offload in its summary). "
             "detection_ms can be late by about one poll period plus one vtysh call (~50 ms).")
             + (_FINAL_NOTE if final else ""))
    return fig


# ---------------------------------------------------------------- extra studies
def fig_vpp_idle(runs: list[dict]) -> Figure:
    fig, axes = _figure("vpp idle CPU vs poll-sleep-usec — not a paper figure", 3, (13, 4.6))
    specs = [("idle CPU % per switch (4-switch mean)", "idle_cpu_pct_per_sample", 1),
             ("UDP 128 B received kpps", "udp128_pps", 1000),
             ("TCP Mbit/s", "tcp_mbps", 1)]
    xs = list(range(len(runs)))
    ticks = [f"{'unset' if r.get('poll_sleep_usec') is None else r['poll_sleep_usec']}" for r in runs]
    for ax, (title, key, div) in zip(axes, specs):
        for x, r in zip(xs, runs):
            vals = [v / div for v in r.get(key, [])]
            if not vals:
                continue
            med, lo, hi = _med_range(vals)
            c = _SLOTS[0] if r.get("poll_sleep_usec") == 100 else "#9c9c9c"
            ax.bar(x, med, width=0.6, color=c)
            ax.scatter([x] * len(vals), vals, s=14, color=_TEXT, zorder=3)
            ax.annotate(f"{med:.0f}" if med >= 10 else f"{med:.1f}", (x, hi), xytext=(0, 3),
                        textcoords="offset points", ha="center", fontsize=7.5, color=_TEXT)
        ax.set_xticks(xs, ticks)
        ax.set_xlabel("VPP poll-sleep-usec", fontsize=9)
        ax.set_title(title + "\nbar = median, dots = 3 samples/trials", fontsize=8.5, color=_TEXT2)
        ax.set_ylim(bottom=0, top=ax.get_ylim()[1] * 1.12)
    _sources(fig, runs, "Blue = chosen default (100). fabric.yml, 4 switches. Run ids: "
             + ", ".join(label(r) for r in runs))
    return fig


def fig_vpp_txoff(runs: list[dict]) -> Figure:
    runs = select(runs, key=lambda r: (series_key(r), r.get("host_tx_offload")))
    fig, (ax,) = _figure("Host veth tx-offload: TCP h1 -> h2 — not a paper figure", 1, (8, 5.0))
    for x, r in enumerate(runs):
        c = _color(r, 0)
        on = "on" if r.get("host_tx_offload") else "off"
        vals = [t["rx_mbps"] for t in r.get("trials", []) if t.get("rx_mbps") is not None]
        med = r.get("median_rx_mbps")
        if med is not None:
            ax.bar(x, med, width=0.6, color=c, label=f"{label(r)}, tx-offload {on}",
                   hatch="//" if on == "off" else None, edgecolor="white")
            ax.scatter([x] * len(vals), vals, s=16, color=_TEXT, zorder=3)
            ax.annotate(f"median {med}", (x, max(vals + [med])), xytext=(0, 3), textcoords="offset points",
                        ha="center", fontsize=8, color=_TEXT)
        else:
            ax.bar(x, 0, width=0.6, color=c, label=f"{label(r)}, tx-offload {on}")
            ax.text(x, 60, f"{r.get('result') or r.get('status', 'no data')}\n(TCP not carried)", ha="center", fontsize=8,
                    color=_TEXT)
    ax.set_xticks(range(len(runs)),
                  [f"{r['platform']}\ntx-offload {'on' if r.get('host_tx_offload') else 'off'}" for r in runs])
    ax.set_ylabel("TCP received Mbit/s (bar = median, dots = 30 s trials)", fontsize=9)
    ax.set_ylim(0, ax.get_ylim()[1] * 1.3)
    _legend(ax, loc="upper right")
    _sources(fig, runs, "'off' = mlab default (ethtool -K <veth> tx off); 'on' = --host-tx-offload.")
    return fig


# ---------------------------------------------------------------- savers
def e2a(runs, out=None) -> Path:
    return _save(fig_e2a(runs), out, "e2a_pps_vs_size.png")


def e2b(runs, out=None) -> Path:
    return _save(fig_e2b(runs), out, "e2b_pps_vs_ports.png")


def e3(runs, out=None) -> Path:
    return _save(fig_e3(runs), out, "e3_cpu_ram_loss.png")


def e8(runs, out=None) -> Path:
    return _save(fig_e8(runs), out, "e8_construction_time.png")


def e6(runs, out=None) -> Path:
    return _save(fig_e6(runs), out, "e6_bfd.png")


def vpp_idle(runs, out=None) -> Path:
    return _save(fig_vpp_idle(runs), out, "vpp_idle_poll_sleep.png")


def vpp_txoff(runs, out=None) -> Path:
    return _save(fig_vpp_txoff(runs), out, "vpp_txoff_tcp.png")


def pick(runs: Iterable[dict], ids: Iterable[str]) -> list[dict]:
    """Only the runs named "<platform>/<run_id>"; a name with no loadable run is an error."""
    want = {i.strip("/") for i in ids}
    got = [r for r in runs if f"{r['platform']}/{r['run_id']}" in want]
    missing = want - {f"{r['platform']}/{r['run_id']}" for r in got}
    if missing:
        raise SystemExit(f"charts: no loadable E2 run {', '.join(sorted(missing))}")
    return got


# ================================================================ final figures and tables
# python -m mlab.exp.charts figures [--root docs/results/final] [--out docs/results/figures]
#     one PNG per row of docs/results/figure-map.md (FINAL_FIGURES), plus fig-components.png
# python -m mlab.exp.charts tables [--root R] [--readme docs/results/README.md]
#     rewrites every <!-- table:<name> --> ... <!-- /table:<name> --> block of the README from the
#     runs under R (default: the root named by the README's <!-- tables-root: R --> line, else final/)
FINAL_ROOT = RESULTS / "final"
README = RESULTS / "README.md"
_ORDER = ("vs", "vpp", "mir")


def final_runs(exp: str, root: Path | str, skipped: list | None = None) -> list[dict]:
    """The runs a final figure or table uses: complete, full, not status error (load_runs), not
    superseded, the newest per (platform, poll-sleep) (select)."""
    return select(load_runs(exp, root=Path(root), skipped=skipped))


def _porder(r: dict) -> tuple:
    p = r.get("platform")
    return (_ORDER.index(p) if p in _ORDER else 9, str(r.get("poll_sleep_usec")), r.get("run_id", ""))


def _abs(p: str) -> Path:
    q = Path(p)
    return q if q.is_absolute() else REPO_ROOT / q


def _caption(fig: Figure, note: str) -> None:
    """Prepend a wrapped note to a figure's existing supxlabel (the E5/E7 module figures)."""
    sx = getattr(fig, "_supxlabel", None)
    old = sx.get_text() if sx is not None else ""
    text = textwrap.fill(note, width=int(fig.get_figwidth() * 15.5))
    fig.supxlabel(text + ("\n" + old if old else ""), fontsize=6, color=_TEXT2, ha="left", x=0.01)


def _no_runs(title: str, exp: str, root: Path) -> Figure:
    fig, (ax,) = _figure(title, 1, PANEL, final=True)
    ax.axis("off")
    ax.text(0.5, 0.5, f"no complete full run of {exp}\nunder {_rel(Path(root))}", ha="center",
            va="center", fontsize=10, color=_TEXT, transform=ax.transAxes)
    _sources(fig, [], _FINAL_NOTE.strip())
    return fig


def fig_e1(runs: list[dict]) -> Figure:
    """Table 2 as a grid: our measured pass/fail per platform, then the paper's quoted columns."""
    from matplotlib.patches import Rectangle
    from mirswitch.exp import e1_features as e1
    runs = sorted(select(runs), key=_porder)
    fig, (ax,) = _figure("E1 — cf. paper Table 2: feature checklist", 1, PANEL, final=True)
    names = [f.name for f in e1.FEATURES]
    cols = [r["platform"] for r in runs] + [f"paper:\n{c}" for c in e1.PAPER_COLUMNS]
    cell = {True: "pass", False: "fail", None: "n/a"}
    for j, r in enumerate(runs):
        c = PLATFORM_COLOURS.get(r["platform"], _SLOTS[3])
        by = {x["name"]: x.get("pass") for x in r.get("features", [])}
        for i, n in enumerate(names):
            v = by.get(n, "-")
            face = c if v is True else ("white" if v is False else "#eeeeee")
            ax.add_patch(Rectangle((j + 0.03, i + 0.05), 0.94, 0.9, facecolor=face, edgecolor=c, linewidth=1))
            ax.text(j + 0.5, i + 0.5, cell.get(v, "-"), ha="center", va="center", fontsize=7,
                    color="white" if v is True else _TEXT)
    for k in range(len(e1.PAPER_COLUMNS)):
        j = len(runs) + k
        for i, n in enumerate(names):
            v = e1.PAPER.get(n, (None, None, None))[k]
            ax.add_patch(Rectangle((j + 0.03, i + 0.05), 0.94, 0.9, facecolor="#f6f6f6", edgecolor="#cccccc",
                                   linewidth=0.8, linestyle=":"))
            ax.text(j + 0.5, i + 0.5, {True: "yes", False: "no", None: "-"}[v], ha="center", va="center",
                    fontsize=7, color=_TEXT2, style="italic")
    ax.set_xlim(0, len(cols))
    ax.set_ylim(len(names), 0)
    ax.xaxis.tick_top()
    ax.set_xticks([j + 0.5 for j in range(len(cols))], cols, fontsize=7)
    ax.set_yticks([i + 0.5 for i in range(len(names))], names, fontsize=7)
    ax.tick_params(length=0)
    ax.grid(False)
    for s in ax.spines.values():
        s.set_visible(False)
    note = ("Our columns are measured: filled = pass, white = fail, grey = not attempted. The italic "
            "'paper:' columns are the paper's Table 2 / App. B values, quoted, not measured; '-' = no such row.")
    drops = [next((x.get("pass") for x in r.get("features", []) if x["name"] == "Drop counters"), None)
             for r in runs]
    if runs and all(v is False for v in drops):
        note += " Drop counters fail on every platform: our check cannot pass here (inconclusive, see text)."
    _sources(fig, runs, note + _FINAL_NOTE)
    return fig


def fig_e2(runs: list[dict]) -> Figure:
    """Fig. 8a and 8b in one figure: single-flow rate vs payload; aggregate rate vs ports (128 B)."""
    runs = sorted(select(runs), key=_porder)
    fig, (a1, a2) = _figure("E2 — cf. paper Fig. 8a/8b: forwarding rate", 2, PANEL, final=True)
    nan = float("nan")
    for i, r in enumerate(runs):
        c = _color(r, i)
        xs, vals = [], []
        for x in sorted(r.get("e2a", []), key=lambda x: x["length"]):
            trials = x.get("trials", [])
            ok = _ok_trials(trials)
            xs.append(x["length"])
            vals.append(_med_range([t["rx_pps"] / 1000 for t in ok]) if ok else None)
            if not ok:
                _mark_failed(a1, x["length"], c, f"0/{len(trials)} ok")
        if xs:
            _errorbar(a1, xs, vals, c, label(r))
        rows = sorted(r.get("e2b", []), key=lambda x: x["ports"])
        if rows:
            a2.plot([x["ports"] for x in rows],
                    [nan if x.get("rx_pps_total") is None else x["rx_pps_total"] / 1000 for x in rows],
                    color=c, marker="o", markersize=5, linewidth=2, label=label(r))
        for x in rows:
            if x.get("rx_pps_total") is None:
                pairs = x.get("pairs") or len(x.get("per_pair", []))
                n_ok = sum(1 for p in x.get("per_pair", []) if p.get("lost_pct") is not None)
                _mark_failed(a2, x["ports"], c, f"{n_ok}/{pairs} pairs ok")
    a1.set_title("(a) one UDP flow h1 -> h2 across the 2x2 fabric", fontsize=8.5, color=_TEXT2)
    a1.set_xlabel("UDP payload length (B)", fontsize=9)
    a1.set_ylabel("received kpps (median, bars = min/max of trials)", fontsize=8)
    a1.set_ylim(0, a1.get_ylim()[1] * 1.55)  # room for the legend above the lines
    a2.set_title("(b) one switch, n sender/receiver pairs, 128 B, 1 trial", fontsize=8.5, color=_TEXT2)
    a2.set_xscale("log", base=2)
    a2.set_xticks([2, 4, 8, 16], ["2", "4", "8", "16"])
    a2.set_xlabel("front-panel ports in use (pairs = ports / 2)", fontsize=9)
    a2.set_ylabel("aggregate received kpps", fontsize=8)
    a2.set_ylim(bottom=0)
    _legend(a1, loc="upper right")
    _sources(fig, runs, "Generator, switches and receiver share one 8-vCPU VM: rates are not hardware "
             "ceilings. x = no value (a trial or a pair failed; recorded, not plotted)." + _FINAL_NOTE)
    return fig


def fig_e4(runs: list[dict]) -> Figure:
    """Similarity per platform: shape only (the paper-comparable measure) and with attributes."""
    from matplotlib.patches import Patch
    runs = sorted(select(runs), key=_porder)
    fig, (ax,) = _figure("E4 — cf. paper Fig. 12: similarity to the production reference", 1, PANEL, final=True)
    w = 0.38
    for x, r in enumerate(runs):
        c = PLATFORM_COLOURS.get(r["platform"], _SLOTS[3])
        pc = r.get("paper_comparable") or {}
        for dx, v, var, kw in ((-w / 2, pc.get("similarity"), pc.get("variant"), {"color": c}),
                               (w / 2, r.get("similarity"), r.get("variant"),
                                {"facecolor": "white", "edgecolor": c, "hatch": "//"})):
            ax.bar(x + dx, v or 0, w * 0.95, **kw)
            ax.annotate(f"{'n/a' if v is None else f'{v:.3f}'}\n{var or ''}", (x + dx, v or 0), xytext=(0, 2),
                        textcoords="offset points", ha="center", va="bottom", fontsize=6.5, color=_TEXT)
    ax.set_xticks(range(len(runs)), [r["platform"] for r in runs])
    ax.set_ylim(0, 1.3)
    ax.set_ylabel("similarity = 1 - GED / max(|V|+|E|)", fontsize=9)
    ax.legend(handles=[Patch(facecolor=_TEXT2, label="shape only (paper-comparable)"),
                       Patch(facecolor="white", edgecolor=_TEXT2, hatch="//",
                             label="also MAC, port names, speed")],
              fontsize=7, frameon=False, loc="upper right", ncols=2)
    _sources(fig, runs, "Reference: lab/topo/production-ref.yml (6 switches, split spine ports). mir deploys "
             "that file, so its 1.0 is by construction. vs/vpp cannot split a port: 'dropped' keeps one link "
             "per port (paper Fig. 11), 'recabled' moves split links to spare ports." + _FINAL_NOTE)
    return fig


def fig_e5_final(runs: list[dict]) -> Figure:
    from mirswitch.exp import e5_paths
    fig = e5_paths.fig_e5(sorted(select(runs), key=_porder))
    fig.set_size_inches(*PANEL)
    _caption(fig, "Flows: 200 UDP flows h1 -> h2; consistent = on the spine the written Alpha32 hash spec "
             "predicts (our spec, not a vendor ASIC)." + _FINAL_NOTE)
    return fig


def fig_e7_final(runs: list[dict]) -> Figure:
    from mirswitch.exp import e7_util
    runs = sorted(select(runs), key=_porder)
    ref = None
    for r in runs:  # as e7_util.chart: every full run sends the same flows
        fj = _abs(r["_path"]).parent / "flows.json"
        if fj.is_file() and r.get("members"):
            pred = {k: v["pred"] for k, v in r["links"].items()}
            ref = e7_util.random_hash_reference(e7_util.load_replays(fj), r["members"], pred)
            break
    fig = e7_util.fig_e7(runs, ref)
    fig.set_size_inches(PANEL[0] * 2, PANEL[1])
    _caption(fig, "Grey band = a per-flow random hash over the same flows, simulated (not measured)."
             + _FINAL_NOTE)
    return fig


def fig_components() -> Figure:
    """The component diagram: what runs in one switch container, upstream vs ours."""
    from matplotlib.patches import FancyBboxPatch
    fig, (ax,) = _figure("MirSwitch-lite: one switch container (platform mir)", 1, PANEL, final=True)
    ax.axis("off")
    ax.set_xlim(0, 10)
    ax.set_ylim(0, 6.6)
    ours, up = PLATFORM_COLOURS["mir"], "#d9d9d9"

    def box(x, y, w, h, text, mine, fs=7):
        ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.02,rounding_size=0.08",
                                    facecolor=ours if mine else up, edgecolor=_TEXT, linewidth=0.6))
        ax.text(x + w / 2, y + h / 2, text, ha="center", va="center", fontsize=fs,
                color="white" if mine else _TEXT)

    def arrow(x1, y1, x2, y2):
        ax.annotate("", (x2, y2), (x1, y1), arrowprops={"arrowstyle": "->", "color": _TEXT, "lw": 0.8})
    box(0.2, 5.5, 6.6, 0.8, "SONiC control plane (stock): FRR bgpd/bfdd, orchagent, syncd, CLI", False)
    box(7.1, 5.5, 2.7, 0.8, "pmon: xcvrd, psud,\nthermalctld (stock)", False)
    box(0.2, 4.1, 3.1, 0.9, "SAI-VPP (upstream\nsonic-platform-vpp)", False)
    box(3.5, 4.1, 3.3, 0.9, "semantic adaptor:\nshadow 2-level FIB, TCAM limit,\nqueue, OpPlan, log", True, 6.5)
    box(7.1, 3.4, 2.7, 1.6, "environment adaptor:\nfake ONIE EEPROM,\nONIE step, all-BSP image,\nfans, PSUs, optics,\nport breakout",
        True, 6.3)
    box(0.2, 2.5, 3.1, 0.9, "VPP (upstream) +\naf_packet ports", False)
    box(3.5, 2.5, 3.3, 0.9, "eVPP: per-platform hash\nsets; port-status scan (1 s)", True, 6.5)
    box(0.2, 1.1, 6.6, 0.8, "veth pairs (mlab): front-panel ports to other switches and hosts", False)
    box(7.1, 1.1, 2.7, 1.6, "hardware-state file\n(mlab hw, web app)", True)
    arrow(3.5, 5.5, 3.5, 5.0)
    arrow(1.75, 4.1, 1.75, 3.4)
    arrow(5.15, 4.1, 5.15, 3.4)
    arrow(3.5, 2.5, 3.5, 1.9)
    arrow(8.45, 2.7, 8.45, 3.4)
    arrow(8.45, 5.0, 8.45, 5.5)
    ax.text(0.2, 0.05, "orange = built in this project (patches to SAI-VPP and VPP, the platform package, mlab);\n"
            "grey = upstream. Stock vpp runs the grey parts only; stock vs has no VPP: its data plane is the kernel.",
            fontsize=6.5, color=_TEXT2)
    return fig


# name -> (results dir, builder, title of the "no run" placeholder). Order = rows of figure-map.md.
FINAL_FIGURES: dict[str, tuple[str, Callable[[list[dict]], Figure], str]] = {
    "fig-e1-checklist": ("e1_features", fig_e1, "E1 — cf. paper Table 2"),
    "fig-e2-pps": ("e2_pps", fig_e2, "E2 — cf. paper Fig. 8a/8b"),
    "fig-e3-scale": ("e3_scale", lambda r: fig_e3(r, final=True), "E3 — cf. paper Fig. 9a/9b/9c"),
    "fig-e8-construction": ("e3_scale", lambda r: fig_e8(r, final=True), "E8 — cf. paper Fig. 10"),
    "fig-e4-ged": ("e4_ged", fig_e4, "E4 — cf. paper Fig. 12"),
    "fig-e5-ecmp": ("e5_paths", fig_e5_final, "E5 — cf. paper Fig. 13"),
    "fig-e6-bfd": ("e6_bfd", lambda r: fig_e6(r, final=True), "E6 — cf. paper §2.2.1"),
    "fig-e7-imbalance": ("e7_util", fig_e7_final, "E7 — cf. paper Fig. 14"),
}


def figures(root: Path | str = FINAL_ROOT, out: Path | str = FIGURES) -> list[Path]:
    """Write one PNG per FINAL_FIGURES row (a "no run" panel if the root has none) and the component
    diagram. Returns the paths."""
    root, skipped, made = Path(root), [], []
    for name, (exp, build, title) in FINAL_FIGURES.items():
        runs = load_runs(exp, root=root, skipped=skipped)
        fig = build(runs) if select(runs) else _no_runs(title, exp, root)
        made.append(_save(fig, Path(out), name + ".png"))
    made.append(_save(fig_components(), Path(out), "fig-components.png"))
    for path, why in dict.fromkeys(skipped):
        print(f"charts: skipped {path} ({why})", file=sys.stderr)
    return made


# ---------------------------------------------------------------- tables
def _f(v, nd: int = 1) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(round(v, nd))
    return str(v)


def _rng(vals, nd: int = 2) -> str:
    """'lo-hi %', or one value when they are equal (a single pair or trial)."""
    lo, hi = _f(min(vals), nd), _f(max(vals), nd)
    return f"{lo} %" if lo == hi else f"{lo}-{hi} %"


def _md(head: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


def _cite(r: dict) -> str:
    return f"`{r['_path']}`"


def _sources_line(runs: list[dict]) -> str:
    return "Sources: " + ("; ".join(f"{r['platform']} {_cite(r)}" for r in runs) or "none (no complete full run)")


def _none(exp: str) -> str:
    return f"*No complete full run of {exp} under this root.*"


def table_pins(root: Path) -> str:
    rows = []
    for line in (REPO_ROOT / "build" / "sonic" / "PINNED").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            rows.append([k.strip(), f"`{v.strip()}`"])
    return _md(["pinned source", "commit"], rows) + "\n\nSource: `build/sonic/PINNED` (image ids are in its comment lines)."


_TABLE_EXPS = ("e1_features", "e2_pps", "e3_scale", "e4_ged", "e5_paths", "e6_bfd", "e7_util")


def table_provenance(root: Path) -> str:
    rows = []
    for exp in _TABLE_EXPS:
        for r in sorted(final_runs(exp, root), key=_porder):
            rows.append([exp, label(r), _f(r.get("status", "ok")), _f(r.get("git_rev")), _f(r.get("git_dirty")),
                         _cite(r)])
    text = _md(["experiment", "run", "status", "git_rev", "git_dirty", "summary"], rows)
    ra = Path(root) / "run-all.json"
    if ra.is_file():
        d = json.loads(ra.read_text(encoding="utf-8"))
        text += (f"\n\n`run-all.sh`: started {d.get('started')}, finished {d.get('finished')}, git_rev "
                 f"{d.get('git_rev')}, quick {_f(d.get('quick'))} (`{_rel(ra)}`).")
    else:
        text += f"\n\nNo `run-all.json` under `{_rel(Path(root))}`: these runs were not made by `run-all.sh`."
    return text


def table_e1(root: Path) -> str:
    from mirswitch.exp import e1_features as e1
    runs = sorted(final_runs(e1.EXP, root), key=_porder)
    if not runs:
        return _none("E1")
    return e1.markdown_table({r["platform"]: r["features"] for r in runs}).rstrip("\n") + "\n\n" + _sources_line(runs)


def _e2_runs(root: Path) -> list[dict]:
    return sorted(final_runs("e2_pps", root), key=_porder)


def table_e2a(root: Path) -> str:
    runs = _e2_runs(root)
    if not runs:
        return _none("E2")
    lengths = sorted({x["length"] for r in runs for x in r.get("e2a", [])})
    rows = []
    for n in lengths:
        row = [f"{n} B"]
        for r in runs:
            x = next((x for x in r.get("e2a", []) if x["length"] == n), None)
            ok = _ok_trials(x.get("trials", [])) if x else []
            if not ok:
                row.append("-" if x is None else f"0/{len(x.get('trials', []))} trials ok")
                continue
            med = statistics.median(t["rx_pps"] for t in ok)
            loss = [t["lost_pct"] for t in ok]
            cpu = [t["cpu_busy_pct"] for t in ok if t.get("cpu_busy_pct") is not None]
            cell = f"{_f(med)} ({_rng(loss)}; {_f(statistics.median(cpu)) if cpu else '-'})"
            if len(ok) < len(x["trials"]):
                cell += f" [{len(ok)}/{len(x['trials'])} trials ok]"
            row.append(cell)
        rows.append(row)
    return _md(["payload", *(label(r) for r in runs)], rows) + "\n\n" + _sources_line(runs)


def table_e2b(root: Path) -> str:
    runs = _e2_runs(root)
    if not runs:
        return _none("E2")
    ports = sorted({x["ports"] for r in runs for x in r.get("e2b", [])})
    rows = []
    for n in ports:
        row = [str(n)]
        for r in runs:
            x = next((x for x in r.get("e2b", []) if x["ports"] == n), None)
            if x is None:
                row.append("-")
                continue
            ok = [p for p in x.get("per_pair", []) if p.get("lost_pct") is not None]
            pairs = x.get("pairs") or len(x.get("per_pair", []))
            loss = _rng([p["lost_pct"] for p in ok]) if ok else "-"
            if x.get("rx_pps_total") is None:
                s = sum(p["rx_pps"] for p in ok if p.get("rx_pps") is not None)
                row.append(f"none: {len(ok)}/{pairs} pairs ok (ok pairs sum {_f(s)}; {_f(x.get('cpu_busy_pct'))}; {loss})")
            else:
                row.append(f"{_f(x['rx_pps_total'])} ({_f(x.get('cpu_busy_pct'))}; {loss})")
        rows.append(row)
    return _md(["ports", *(label(r) for r in runs)], rows) + "\n\n" + _sources_line(runs)


def table_e2_runs(root: Path) -> str:
    """Every full E2 run under root (not only the newest per platform): run-to-run spread."""
    runs = sorted(load_runs("e2_pps", root=Path(root)), key=_porder)
    if not runs:
        return _none("E2")
    rows = []
    for r in runs:
        row = [r["platform"], _cite(r), _f(r.get("status", "ok"))]
        for n in _E2_RUNS_LENGTHS:
            x = next((x for x in r.get("e2a", []) if x["length"] == n), None)
            ok = _ok_trials(x.get("trials", [])) if x else []
            row.append(f"{_f(statistics.median(t['rx_pps'] for t in ok))} ({_rng([t['lost_pct'] for t in ok])})"
                       if ok else "-" if x is None else f"0/{len(x.get('trials', []))} trials ok")
        for n in _E2_RUNS_PORTS:
            xb = next((x for x in r.get("e2b", []) if x["ports"] == n), None)
            if xb is None:
                row.append("-")
            elif xb.get("rx_pps_total") is not None:
                row.append(f"{_f(xb['rx_pps_total'])} ({_f(xb.get('cpu_busy_pct'))} % CPU)")
            else:
                ok = [p for p in xb.get("per_pair", []) if p.get("lost_pct") is not None]
                row.append(f"none ({len(ok)}/{xb.get('pairs') or len(xb.get('per_pair', []))} pairs ok)")
        rows.append(row)
    head = ["platform", "run (summary)", "status",
            *(f"E2a {n} B: median pps (loss min-max)" for n in _E2_RUNS_LENGTHS),
            *(f"E2b {n} ports: total pps (whole-VM CPU)" for n in _E2_RUNS_PORTS)]
    return _md(head, rows)


_E2_RUNS_LENGTHS = (64, 128, 1024, 1400)
_E2_RUNS_PORTS = (8, 16)


def table_pmon(root: Path) -> str:
    """mir's shortened pmon polls minus stock (measured; always read from docs/results)."""
    runs = load_runs("pmon_load", "mir", root=RESULTS)
    if not runs:
        return _none("pmon_load on mir")
    r = runs[-1]
    d = r.get("shipped_minus_stock") or {}
    keys = ("xcvrd_cpu_pct", "thermalctld_cpu_pct", "psud_cpu_pct", "container_cpu_pct", "syslog_lines_per_min")
    return _md(["shipped minus stock, per switch", *keys], [[f"mir {_cite(r)}", *(_f(d.get(k), 3) for k in keys)]])


def table_e3(root: Path) -> str:
    runs = sorted(final_runs("e3_scale", root), key=_porder)
    if not runs:
        return _none("E3")
    rows = []
    for r in runs:
        for z in _sizes(r):
            st = z.get("status", "ok")
            if st == "refused_ram":
                st += f" (need {_f(z.get('need_mb'))} MB, have {_f(z.get('have_mb'))} MB)"
            host = _get(z, "host_used_mib", "idle_median_delta")
            rows.append([r["platform"], _sz(z), st, _f(_get(z, "idle_mean", "cpu_pct"), 2),
                         _f(_get(z, "load_mean_path", "cpu_pct"), 2), _f(host),
                         _f(round(host / z["n_switches"])) if host is not None else "-",
                         _f(_get(z, "idle_mean", "mem_mib")), _f(z.get("mem_available_mib_min")),
                         _f(z.get("swap_growth_mib")), _f(_get(z, "flow", "lost_pct"), 2)])
    head = ["platform", "size", "status", "idle CPU %/switch", "load CPU %, flow path", "host RAM delta, idle (MiB)",
            "per switch (MiB)", "docker MiB/switch", "min MemAvailable (MiB)", "swap growth (MiB)", "loss %"]
    return _md(head, rows) + "\n\n" + _sources_line(runs) + " (per size also `size-SxL.json` beside each)."


def table_e3_checks(root: Path) -> str:
    """The semantic adaptor per E3 size (mir only): parked, TableFull lines, /var/run filesystem."""
    rows = []
    runs = sorted(final_runs("e3_scale", root), key=_porder)
    for r in runs:
        for z in _sizes(r):
            for key, when in (("semantic_before_idle", "before idle sampling"), ("semantic_after_load", "after load")):
                s = z.get(key)
                if not s:
                    continue
                sw = list(s.get("switches", {}).values())
                bad = sum(1 for x in sw if "error" in x)

                def agg(f, key):  # None (shown "-") when any switch's probe failed
                    vals = [x.get(key) for x in sw]
                    return None if bad or any(v is None for v in vals) or not vals else f(vals)
                fs = sorted({str(x.get("var_run_fs")) for x in sw if "error" not in x})
                rows.append([r["platform"], _sz(z), when, f"{len(sw)} / {z.get('n_switches', '?')}"
                             + (f" ({bad} probe errors)" if bad else ""), _f(s.get("clean")),
                             _f(agg(max, "parked")), _f(agg(sum, "tablefull_lines")),
                             _f(agg(max, "log_bytes")), ", ".join(fs) or "-"])
    if not rows:
        return "*No E3 run under this root recorded the semantic-adaptor check (it exists on mir only).*"
    return _md(["platform", "size", "when", "switches checked / deployed", "clean (parked 0, no TableFull)",
                "max parked", "TableFull lines, all switches", "max adaptor log bytes", "/var/run filesystem"],
               rows) + "\n\n" + \
        _sources_line([r for r in runs if any(z.get("semantic_before_idle") for z in _sizes(r))])


def table_e8(root: Path) -> str:
    runs = sorted(final_runs("e3_scale", root), key=_porder)
    if not runs:
        return _none("E8")
    sizes: dict = {}
    for r in runs:
        for z in _sizes(r):
            sizes.setdefault((z["n_switches"], _sz(z)), {})[label(r)] = z
    rows = []
    for (n, sz), by in sorted(sizes.items()):
        row = [f"{n} ({sz})"]
        for r in runs:
            z = by.get(label(r))
            d = (z or {}).get("deploy") or {}
            if z is None:
                row.append("not run")
            elif d.get("links_s") is None or d.get("nodes_s") is None:
                row.append(z.get("status", "-"))
            else:
                st = z.get("status", "ok")
                row.append(f"{_f(d['links_s'] + d['nodes_s'])} (links {_f(d['links_s'], 2)})"
                           + ("" if st == "ok" else f" **{_STOP_LABEL.get(st, st)}**"))
        rows.append(row)
    return (_md(["switches (size)", *(f"{label(r)}: links_s+nodes_s (s)" for r in runs)], rows)
            + "\n\n" + _sources_line(runs))


def table_e4(root: Path) -> str:
    runs = sorted(final_runs("e4_ged", root), key=_porder)
    if not runs:
        return _none("E4")
    rows = []
    for r in runs:
        pc = r.get("paper_comparable") or {}
        rows.append([r["platform"], _f(pc.get("variant")), _f(pc.get("similarity"), 4),
                     f"{_f(pc.get('ged'))} / {_f(r.get('norm'))}", f"{_f(pc.get('ee'))} / {_f(pc.get('ep'))}",
                     _f(r.get("variant")), _f(r.get("similarity"), 4), f"{_f(r.get('ged'))} / {_f(r.get('norm'))}",
                     _cite(r)])
    head = ["platform", "comparable variant", "similarity, shape only", "GED / norm", "links observed / reference",
            "attribute variant", "similarity, with MAC/ports/speed", "GED / norm", "source"]
    return _md(head, rows)


def _nh_key(a: str):
    """Next hops in numeric order (10.0.0.4 before 10.0.0.12), the same for the header and the rows."""
    return (0, tuple(int(o) for o in a.split("."))) if a.count(".") == 3 and a.replace(".", "").isdigit() else (1, (a,))


def table_e5(root: Path) -> str:
    runs = sorted(final_runs("e5_paths", root), key=_porder)
    if not runs:
        return _none("E5")
    rows = []
    for r in runs:
        ps = r.get("per_spine") or {}
        nhs = sorted((ps.get("actual") or {}), key=_nh_key)
        split = lambda d: " / ".join(_f((d or {}).get(k)) for k in nhs) or "-"  # noqa: E731
        att = (r.get("n") or 0) - (r.get("unattributed") or 0)
        rows.append([r["platform"], f"{_f(r.get('consistent'))} / {_f(att)}", _f(r.get("rate"), 3),
                     _f(r.get("unattributed")), _f(r.get("idle_delta_max")), split(ps.get("actual")),
                     split(ps.get("predicted")), _cite(r)])
    nh = " / ".join(sorted({k for r in runs for k in ((r.get("per_spine") or {}).get("actual") or {})}, key=_nh_key))
    head = ["platform", "consistent / attributed", "rate", "unattributed", "idle counter delta max",
            f"actual split {nh}", "predicted split", "source"]
    return _md(head, rows)


def table_e6(root: Path) -> str:
    runs = sorted(final_runs("e6_bfd", root), key=_porder)
    if not runs:
        return _none("E6")
    rows = []
    for r in runs:
        ph, fo = r.get("phases") or {}, r.get("failover") or {}
        ld = _get(ph, "load", "load") or {}
        rows.append([r["platform"], _f(r.get("bfd_up_s"), 2),
                     f"{_f(_get(ph, 'idle', 'state_changes'))} / {_f(_get(ph, 'idle', 'counter_events'))}",
                     f"{_f(_get(ph, 'load', 'state_changes'))} / {_f(_get(ph, 'load', 'counter_events'))}",
                     f"{_f(ld.get('rx_pps'))} / {_f(ld.get('lost_pct'), 2)} %",
                     f"{_f(_get(fo, 'detection_ms', 'median'))} / {_f(_get(fo, 'detection_ms', 'max'))} "
                     f"(n={_f(_get(fo, 'detection_ms', 'n'))})",
                     f"{_f(_get(fo, 'reroute_gap_ms', 'median'))} / {_f(_get(fo, 'reroute_gap_ms', 'max'))}",
                     _f(fo.get("poll_period_ms_median")), _cite(r)])
    head = ["platform", "BFD up after deploy (s)", "idle 300 s: state changes / bfdd events",
            "load 300 s: state changes / bfdd events", "load achieved: rx pps / loss",
            "detection ms median / max", "reroute gap ms median / max", "poll period ms", "source"]
    return _md(head, rows)


def table_e7(root: Path) -> str:
    runs = sorted(final_runs("e7_util", root), key=_porder)
    if not runs:
        return _none("E7")
    links = sorted({k for r in runs for k in r.get("links", {})})
    rows = []
    for r in runs:
        dirs = r.get("directions") or {}
        rows.append([r["platform"], _f(r.get("std_dev_pp"), 3),
                     *(_f(_get(dirs, d, "std_dev_pp"), 3) for d in ("h1->h2", "h2->h1")),
                     " / ".join(_f(_get(r, "links", k, "meas"), 3) for k in links),
                     " / ".join(_f(_get(r, "links", k, "pred"), 3) for k in links),
                     _f(r.get("even_split_baseline_pp"), 3), _cite(r)])
    head = ["platform", "std. dev. (pp)", "h1 -> h2", "h2 -> h1", f"measured share % ({', '.join(links)})",
            "predicted share %", "even-split baseline (pp)", "source"]
    return _md(head, rows)


TABLES: dict[str, Callable[[Path], str]] = {
    "pins": table_pins, "provenance": table_provenance, "e1": table_e1, "e2a": table_e2a, "e2b": table_e2b,
    "e2_runs": table_e2_runs, "pmon": table_pmon, "e3": table_e3, "e3_checks": table_e3_checks, "e8": table_e8, "e4": table_e4, "e5": table_e5, "e6": table_e6, "e7": table_e7}
_BLOCK = re.compile(r"(<!-- table:([a-z0-9_]+) -->\n)(.*?)(<!-- /table:\2 -->)", re.S)
_ROOT_LINE = re.compile(r"<!-- tables-root: (.*?) -->")


def readme_root(text: str) -> Path:
    m = _ROOT_LINE.search(text)
    return _abs(m.group(1)) if m else FINAL_ROOT


def tables(readme: Path | str = README, root: Path | str | None = None) -> list[str]:
    """Rewrite every table block of `readme` from `root` (default: the README's tables-root line, else
    final/). Records the root in the tables-root line. Returns the table names written."""
    readme = Path(readme)
    text = readme.read_text(encoding="utf-8")
    root = Path(root) if root is not None else readme_root(text)
    names = [m.group(2) for m in _BLOCK.finditer(text)]
    unknown = sorted(set(names) - set(TABLES))
    if unknown:
        raise SystemExit(f"charts: unknown table block(s) {', '.join(unknown)} in {readme} (known: {', '.join(TABLES)})")
    text = _BLOCK.sub(lambda m: f"{m.group(1)}{TABLES[m.group(2)](root).rstrip()}\n{m.group(4)}", text)
    line = f"<!-- tables-root: {_rel(root)} -->"
    text = _ROOT_LINE.sub(line, text) if _ROOT_LINE.search(text) else line + "\n" + text
    tmp = readme.with_suffix(".md.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(readme)
    return names


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("figures", "tables"):
        ap = argparse.ArgumentParser(prog=f"python -m mlab.exp.charts {argv[0]}")
        ap.add_argument("--root", type=Path, default=None,
                        help="results root (default: docs/results/final; tables: the README's tables-root)")
        if argv[0] == "figures":
            ap.add_argument("--out", type=Path, default=FIGURES, help="output dir (default docs/results/figures)")
        else:
            ap.add_argument("--readme", type=Path, default=README, help="default docs/results/README.md")
        a = ap.parse_args(argv[1:])
        if argv[0] == "figures":
            for p in figures(a.root or FINAL_ROOT, a.out):
                print(p)
        else:
            print("charts: tables " + ", ".join(tables(a.readme, a.root)) + f" in {a.readme}")
        return 0
    return _legacy_main(argv)


def _legacy_main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m mlab.exp.charts", description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=FIGURES, help="output dir (default docs/results/figures)")
    ap.add_argument("--root", type=Path, default=RESULTS, help="results root (default docs/results)")
    ap.add_argument("--e2-runs", nargs="+", metavar="PLATFORM/RUN_ID",
                    help="chart only these E2 runs (default: the newest per platform and poll-sleep). "
                         "the baseline figures name their three runs so a later rerun does not replace them")
    ap.add_argument("--only", choices=("all", "e2"), default="all", help="make only the E2 charts")
    a = ap.parse_args(argv)
    skipped: list = []
    e2 = load_runs("e2_pps", root=a.root, skipped=skipped)
    if a.e2_runs:
        e2 = pick(e2, a.e2_runs)
    made = [e2a(e2, a.out), e2b(e2, a.out)]
    if a.only == "all":
        e3_runs = load_runs("e3_scale", root=a.root, skipped=skipped)
        made += [e3(e3_runs, a.out), e8(e3_runs, a.out),
                 e6(load_runs("e6_bfd", root=a.root, skipped=skipped), a.out),
                 vpp_idle(load_vpp_idle(a.root), a.out),
                 vpp_txoff(load_runs("vpp-txoff", root=a.root, skipped=skipped), a.out)]
    for path, why in skipped:
        print(f"charts: skipped {path} ({why})", file=sys.stderr)
    for p in made:
        print(p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
