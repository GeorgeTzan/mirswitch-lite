"""Figures for the printed report: the same data and builders as mlab/exp/charts.py, without the
titles and source footers, drawn at the size they are printed so the font sizes are real.
Sources of every number: docs/results/README.md. Run from the repo root:
    .venv/bin/python docs/report/print_figures.py
"""
import re
import statistics
from pathlib import Path

from matplotlib.figure import Figure
from matplotlib.patches import FancyBboxPatch
from matplotlib.text import Text
from PIL import Image

from mlab.exp import charts
from mirswitch.exp import e7_util

OUT = Path(__file__).parent / "figures"
charts._sources = lambda *a, **k: None
charts._caption = lambda *a, **k: None


def finish(fig, name, size):
    fig.set_size_inches(*size)
    if fig._suptitle:
        fig._suptitle.remove()
        fig._suptitle = None
    if fig._supxlabel:
        fig._supxlabel.remove()
        fig._supxlabel = None
    for t in fig.findobj(Text):
        t.set_fontsize(7)
        t.set_text(re.sub(r" \(20\d{6}T\d{6}Z[^)]*\)", "", t.get_text()))
    fig.savefig(OUT / name, dpi=300, facecolor="white")


def first_runs(a1, a2, runs):
    """The superseded first final runs, dashed, to show the run-to-run spread."""
    used = {r["_path"] for r in charts.select(runs)}
    old = [r for r in runs if r["_path"] not in used]
    assert sorted(r["platform"] for r in old) == ["mir", "vpp"], old
    for r in old:
        kw = dict(color=charts._color(r, 0), linestyle="--", linewidth=1, marker="o", markersize=4,
                  markerfacecolor="white")
        pts = []
        for x in sorted(r["e2a"], key=lambda x: x["length"]):
            ok = charts._ok_trials(x.get("trials", []))
            if ok:
                pts.append((x["length"], statistics.median(t["rx_pps"] / 1000 for t in ok)))
        a1.plot(*zip(*pts), **kw)
        a2.plot(*zip(*[(x["ports"], float("nan") if x.get("rx_pps_total") is None else x["rx_pps_total"] / 1000)
                       for x in sorted(r["e2b"], key=lambda x: x["ports"])]), **kw)


def e2():
    runs = charts.load_runs("e2_pps", root=charts.FINAL_ROOT)
    fig = charts.fig_e2(runs)
    a1, a2 = fig.axes[:2]
    a1.set_title("(a) one UDP flow across the 2x2 fabric")
    a2.set_title("(b) one switch, 128 B")
    a1.set_ylabel("received kpps (median, min/max)")
    a2.set_xlabel("front-panel ports in use")
    first_runs(a1, a2, runs)
    finish(fig, "fig-e2-pps.png", (7.0, 2.5))


def e7():
    runs = charts.select(charts.load_runs("e7_util", root=charts.FINAL_ROOT))
    fig = charts.fig_e7_final(runs)
    a1, a2 = fig.axes[:2]
    a1.set_title("(a) deviation from the prediction")
    a2.set_title("(b) measured share per spine-leaf link")
    a1.set_ylabel("std. dev. (pp)")
    a2.set_ylabel("share of bytes (%)")
    a2.set_ylim(0, 85)  # room for the legend above the bars
    exact = {f"{r['std_dev_pp']:.2f} pp": f"{r['std_dev_pp']:.3f} pp" for r in runs}
    for t in a1.texts:
        t.set_text(exact.get(t.get_text(), t.get_text()))
    finish(fig, "fig-e7-imbalance.png", (7.0, 2.6))


def components():
    """One switch container, drawn at column width: what runs in it, upstream (grey) vs ours (orange)."""
    fig = Figure(figsize=(3.5, 2.55))
    ax = fig.add_axes((0, 0, 1, 1))
    ax.axis("off")
    ax.set_xlim(0, 10)
    ax.set_ylim(0, 7.3)
    ours, grey = charts.PLATFORM_COLOURS["mir"], "#d9d9d9"

    def box(x, y, w, h, text, mine=False):
        ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.02,rounding_size=0.12",
                                    facecolor=ours if mine else grey, edgecolor="#222222", linewidth=0.6))
        ax.text(x + w / 2, y + h / 2, text, ha="center", va="center", fontsize=6.5,
                color="white" if mine else "#111111")

    def arrow(x1, y1, x2, y2):
        ax.annotate("", (x2, y2), (x1, y1), arrowprops={"arrowstyle": "<->", "color": "#222222", "lw": 0.7})

    box(0.1, 6.1, 6.4, 1.1, "SONiC control plane (stock):\nrouting, orchagent, syncd")
    box(6.9, 6.1, 3.0, 1.1, "platform monitor\ndaemons (stock)")
    box(0.1, 4.1, 3.0, 1.4, "SAI-VPP\n(upstream)")
    box(3.5, 4.1, 3.0, 1.4, "semantic\nadaptor: FIB,\nTCAM limit, log", True)
    box(6.9, 2.9, 3.0, 2.6, "environment\nadaptor:\nfake EEPROM,\nBSP, port\nbreakout", True)
    box(0.1, 2.1, 3.0, 1.4, "VPP (upstream)")
    box(3.5, 2.1, 3.0, 1.4, "eVPP hash sets,\nport scan", True)
    box(0.1, 0.3, 6.4, 1.1, "virtual Ethernet links to switches and hosts")
    box(6.9, 0.3, 3.0, 1.8, "hardware-state\nfile (faults\ninjected here)", True)
    arrow(1.6, 6.1, 1.6, 5.5)
    arrow(3.1, 4.8, 3.5, 4.8)
    arrow(1.6, 4.1, 1.6, 3.5)
    arrow(3.1, 2.8, 3.5, 2.8)
    arrow(1.6, 2.1, 1.6, 1.4)
    arrow(8.4, 2.1, 8.4, 2.9)
    arrow(8.4, 5.5, 8.4, 6.1)
    fig.savefig(OUT / "fig-components.png", dpi=300, facecolor="white")


def web():
    """The Oracle screenshot without the app's sidebar and header, so it prints larger."""
    src = OUT.parents[1] / "results" / "ui-screenshots" / "1280-oracle-20-flows-mir-vs-scoreboard.jpg"
    im = Image.open(src)
    w, h = im.width / 800, im.height / 450
    im.crop((round(50 * w), round(84 * h), round(795 * w), round(408 * h))).save(OUT / "fig-web-oracle.jpg", quality=95)


if __name__ == "__main__":
    web()
    e2()
    e7()
    components()
