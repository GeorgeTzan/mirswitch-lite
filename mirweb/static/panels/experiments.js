// The Lab room's experiment cards. Each card: the experiment, the paper figure it
// corresponds to, its committed runs as a strip of beads (platform colour; hollow = quick run,
// red ring = failed), the selected run's figure (drawn by the server from that run with the
// project's own chart code) or its numbers, a raw-data download, and run buttons.
// Nothing here is invented: every number, bead and figure comes from a summary.json on the VM.
// An experiment deploys its own fabric: it needs an empty lab, takes the lab lock and runs as a
// job whose log is the experiment process's own output.
const POLL_MS = 1500;

export function mountExperiments(root, ctx) {
  const { api, toast, tick, store } = ctx;
  const h = (tag, cls, parent, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    if (parent) parent.append(e);
    return e;
  };
  const head = h("div", "exphead", root);
  h("h3", "", head, "Experiments");
  const gate = h("div", "expgate", head);
  const live = h("div", "explive", root);
  const grid = h("div", "expgrid", root);

  let alive = true;
  let cat = [];
  let running = null;      // {job, name, platform, quick}
  let jobView = null;
  let timer = 0;
  let clearArmed = false;
  const runs = new Map();  // name -> runs[]
  const pick = new Map();  // name -> {run_id, platform, fig}
  const armed = new Map(); // name -> platform armed for a full run
  const plat = new Map();  // name -> platform chosen for runs

  // the server's own check (GET /api/lab `clean`: no mlab container at all, stopped switches
  // and host-only leftovers included), not just "a fabric is up"
  const labClean = () => store.lab?.clean === true;
  let notClean = false;    // a start was refused "lab not clean": Clear shows at once
  const fmtDur = (s) => (s == null ? "?" : s < 90 ? `${s} s` : s < 5400 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} h`);
  const stamp = (id) => `${id.slice(0, 4)}-${id.slice(4, 6)}-${id.slice(6, 8)} ${id.slice(9, 11)}:${id.slice(11, 13)}Z`;

  async function load() {
    try {
      const d = (await api("/api/exp")).data;
      cat = d.experiments;
      running = d.running;
    } catch (e) { grid.replaceChildren(); h("p", "warnc", grid, `experiments unreadable: ${e.message}`); return; }
    await Promise.all(cat.map(async (x) => {
      try { runs.set(x.name, (await api(`/api/exp/${encodeURIComponent(x.name)}/runs`)).data); } catch { runs.set(x.name, null); }
    }));
    if (!alive) return;
    renderGate(); renderAll(); if (running) pollJob();
  }

  function renderGate() {
    gate.replaceChildren();
    if (running) { h("span", "warn", gate, `${running.name} on ${running.platform} is running: the lab is locked until it ends`); return; }
    if (labClean() && !notClean) { h("span", "note", gate, "The lab is empty: an experiment can run (it deploys its own fabric, measures, then destroys it)."); return; }
    const lab = store.lab;
    const live = (lab?.deployed || []).filter((d) => d.state !== "down").map((d) => `${d.topo} on ${d.platform}`);
    const why = !lab || lab.clean == null ? "the lab's state is unknown" + (lab?.error ? ` (${lab.error})` : "")
      : live.length ? `now up: ${live.join(", ")}`
      : `${lab.containers || "some"} leftover mlab container${lab.containers === 1 ? "" : "s"}: stopped switches or hosts of an interrupted run`;
    h("span", "warn", gate, `Experiments need an empty lab (${why}).`);
    const b = h("button", `btn ${clearArmed ? "danger" : ""}`, gate, clearArmed ? "confirm: destroy everything" : "Clear the lab");
    b.type = "button";
    b.addEventListener("click", async () => {
      if (!clearArmed) { clearArmed = true; renderGate(); return; }
      clearArmed = false;
      try {
        const r = await api("/api/lab/clear", { method: "POST", ok409: true });
        if (r.status === 409) { toast(ctx.busyText(r.data, "another lab job"), "fault"); renderGate(); return; }
        notClean = false;
        tick(`clear the lab: job ${r.data.job}`, "job");
        ctx.followJob?.(r.data.job);
      } catch (e) { toast(`clear refused: ${e.message}`, "fault"); }
      renderGate();
    });
  }

  function renderAll() {
    grid.replaceChildren(...cat.map(card));
  }

  function card(x) {
    const c = h("article", "expcard panel");
    c.dataset.exp = x.name;
    const top = h("header", "", c);
    const badge = h("div", "paper", top);
    h("span", "k", badge, "paper");
    h("span", "v", badge, x.paper);
    const tt = h("div", "tt", top);
    h("h4", "", tt, x.title);
    h("code", "", tt, x.name);
    h("p", "about", c, x.about);
    const rs = runs.get(x.name);
    if (rs === null) { h("p", "warnc", c, "runs unreadable"); return c; }
    // the run strip
    const strip = h("div", "beads", c);
    strip.setAttribute("role", "listbox");
    strip.setAttribute("aria-label", `${x.name} runs`);
    let sel = pick.get(x.name);
    if (!sel || !rs.some((r) => r.run_id === sel.run_id && r.platform === sel.platform)) {
      const best = [...rs].reverse().find((r) => r.status !== "error" && !r.quick) || [...rs].reverse().find((r) => r.status !== "error") || rs[rs.length - 1];
      sel = best ? { run_id: best.run_id, platform: best.platform, fig: 0 } : null;
      if (sel) pick.set(x.name, sel);
    }
    if (!rs.length) h("span", "note", strip, "no runs yet");
    for (const r of rs) {
      const b = h("button", `bead ${r.quick ? "quick" : ""} ${r.status}`, strip);
      b.type = "button";
      b.dataset.platform = r.platform;
      b.setAttribute("role", "option");
      b.setAttribute("aria-selected", String(sel && sel.run_id === r.run_id && sel.platform === r.platform));
      b.title = `${r.platform} · ${stamp(r.run_id)} · ${r.quick ? "quick" : "full"} · ${r.status} · ${fmtDur(r.duration_s)}`;
      b.setAttribute("aria-label", b.title);
      b.addEventListener("click", () => { pick.set(x.name, { run_id: r.run_id, platform: r.platform, fig: 0 }); c.replaceWith(card(x)); });
    }
    const run = sel && rs.find((r) => r.run_id === sel.run_id && r.platform === sel.platform);
    if (run) {
      const meta = h("div", "meta", c);
      meta.dataset.platform = run.platform;
      h("span", "pl", meta, run.platform);
      h("span", "mono", meta, stamp(run.run_id));
      h("span", `st ${run.status}`, meta, run.status);
      h("span", "note", meta, `${run.quick ? "quick" : "full"} · took ${fmtDur(run.duration_s)}${run.git_rev ? ` · ${run.git_rev}` : ""}`);
      const nums = h("dl", "nums", c);
      for (const [k, v] of Object.entries(run.highlights || {})) {
        const kv = h("div", "kv", nums);
        h("dt", "", kv, k.replaceAll("_", " "));
        h("dd", "mono", kv, typeof v === "number" ? (Number.isInteger(v) ? String(v) : v.toFixed(3)) : String(v));
      }
      if (run.error) h("p", "warnc", c, `error: ${run.error}`);
      const fig = h("figure", "fig", c);
      if (x.figures.length && run.status !== "error") {
        if (x.figures.length > 1) {
          const tabs = h("div", "figtabs", fig);
          x.figures.forEach((lbl, i) => {
            const t = h("button", "", tabs, lbl);
            t.type = "button";
            t.setAttribute("aria-pressed", String(sel.fig === i));
            t.addEventListener("click", () => { sel.fig = i; c.replaceWith(card(x)); });
          });
        }
        const q = `?platform=${encodeURIComponent(run.platform)}&fig=${sel.fig}`;
        const img = h("img", "", fig);
        img.loading = "lazy";
        img.alt = `${x.figures[sel.fig]} drawn from ${x.name} run ${run.run_id} on ${run.platform}`;
        img.src = `/api/exp/${encodeURIComponent(x.name)}/runs/${run.run_id}/figure.png${q}`;
        const cap = h("figcaption", "note", fig, "drawing from summary.json…");
        img.addEventListener("load", () => { cap.textContent = `${x.figures[sel.fig]}, drawn from this run only (the project's chart code) · cf. paper ${x.paper}`; });
        img.addEventListener("error", () => { img.remove(); cap.textContent = "no figure could be drawn from this run (its summary lacks what the chart needs)"; cap.className = "warnc"; });
        img.addEventListener("click", () => window.open(img.src, "_blank", "noopener"));
      } else {
        h("figcaption", "note", fig, x.figures.length ? "failed run: nothing to draw" : `a table, not a chart: the numbers above are from this run (paper ${x.paper})`);
      }
      const dl = h("a", "btn dl", c, "⇩ raw data (.tar.gz)");
      dl.href = `/api/exp/${encodeURIComponent(x.name)}/runs/${run.run_id}/raw.tar.gz?platform=${encodeURIComponent(run.platform)}`;
      dl.setAttribute("download", "");
    }
    // run controls
    const ctl = h("div", "runctl", c);
    const chosen = plat.get(x.name) || x.platforms[x.platforms.length - 1];
    const seg = h("div", "seg", ctl);
    seg.setAttribute("role", "group");
    seg.setAttribute("aria-label", "platform");
    for (const p of x.platforms) {
      const b = h("button", "", seg, p);
      b.type = "button";
      b.dataset.platform = p;
      b.setAttribute("aria-pressed", String(p === chosen));
      b.addEventListener("click", () => { plat.set(x.name, p); armed.delete(x.name); c.replaceWith(card(x)); });
    }
    const blocked = !!running || !labClean();
    const quick = h("button", "btn primary", ctl, "Run (quick)");
    quick.type = "button";
    quick.disabled = blocked;
    quick.addEventListener("click", () => start(x, chosen, true));
    const isArmed = armed.get(x.name) === chosen;
    const full = h("button", `btn ${isArmed ? "danger" : ""}`, ctl, isArmed ? "confirm full run" : "Run (full)");
    full.type = "button";
    full.disabled = blocked;
    full.addEventListener("click", () => {
      if (!isArmed) { armed.set(x.name, chosen); c.replaceWith(card(x)); return; }
      armed.delete(x.name);
      start(x, chosen, false);
    });
    if (isArmed) {
      const last = [...(rs || [])].reverse().find((r) => !r.quick && r.duration_s != null);
      h("p", "warn", c, `A full run takes long${last ? ` (the last full ${x.name} run here, on ${last.platform}, took ${fmtDur(last.duration_s)})` : ""}. The lab stays locked for everyone until it ends (no deploy, cable cut, volley, hardware change or console config command; show commands still work); quick runs are not charted in the write-up. Click again to start.`);
    }
    return c;
  }

  async function start(x, platform, quick) {
    let r;
    try {
      r = await api(`/api/exp/${encodeURIComponent(x.name)}`, { method: "POST", body: { platform, quick }, ok409: true });
    } catch (e) { toast(`${x.name} refused: ${e.message}`, "fault"); return; }
    if (r.status === 409) {
      toast(r.data.detail ? `${x.name}: ${r.data.detail}` : ctx.busyText(r.data, "another lab job"), "fault");
      if (/not clean|unreadable/.test(r.data.detail || "")) { notClean = true; renderGate(); renderAll(); ctx.refreshLab(); }
      return;
    }
    running = { job: r.data.job, name: x.name, platform, quick };
    notClean = false;
    tick(`experiment ${x.name} on ${platform}${quick ? " (quick)" : ""}: job ${r.data.job}`, "job");
    renderGate(); renderAll(); pollJob();
  }

  async function pollJob() {
    clearTimeout(timer);
    if (!alive || !running) { live.replaceChildren(); return; }
    try { jobView = (await api(`/api/jobs/${encodeURIComponent(running.job)}`)).data; } catch (e) {
      if (e.status === 404) { running = null; jobView = null; renderGate(); renderAll(); live.replaceChildren(); return; }
    }
    renderLive();
    if (jobView && jobView.state !== "running") {
      tick(`experiment ${running.name} ${jobView.state}`, jobView.state === "done" ? "ok" : "fault");
      toast(`${running.name} on ${running.platform}: ${jobView.state}`, jobView.state === "done" ? "ok" : "fault");
      running = null;
      ctx.refreshLab();
      setTimeout(() => { if (alive) load(); }, 300);
      return;
    }
    timer = setTimeout(pollJob, POLL_MS);
  }

  function renderLive() {
    live.replaceChildren();
    if (!running || !jobView) return;
    const box = h("div", "expjob panel", live);
    box.dataset.platform = running.platform;
    const top = h("div", "row", box);
    h("i", `lamp ${jobView.state === "running" ? "partial" : jobView.state === "done" ? "up" : "down"}`, top);
    h("strong", "", top, `${running.name} on ${running.platform}${running.quick ? " · quick" : " · full"}`);
    h("span", `state ${jobView.state}`, top, jobView.state);
    const el = ((jobView.ended || Date.now() / 1000) - jobView.started);
    h("span", "mono", top, fmtDur(Math.round(el)));
    const pre = h("pre", "", box);
    pre.textContent = (jobView.log_tail || []).slice(-14).join("\n") || "(no output yet)";
    pre.scrollTop = pre.scrollHeight;
  }

  const onLab = () => {
    if (!running) renderGate();
    for (const b of grid.querySelectorAll(".runctl .btn")) b.disabled = !!running || !labClean();
  };
  ctx.bus.addEventListener("lab", onLab);
  load();
  return {
    unmount() { alive = false; clearTimeout(timer); ctx.bus.removeEventListener("lab", onLab); },
  };
}
