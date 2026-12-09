// The Lab room (minimal slice): a launch panel for the allowed (topology, platform) pairs with
// deploy/reset, and the real job log (GET /api/jobs/{id}); the Oracle pair; the experiment
// cards (panels/experiments.js).
import { mountExperiments } from "./experiments.js";

const JOB_POLL_MS = 1000;

export function mount(root, ctx) {
  const { store, bus, api, toast, tick } = ctx;
  const h = (tag, cls, parent, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    if (parent) parent.append(e);
    return e;
  };
  const head = h("div", "room-head", root);
  h("h2", "", head, "Lab");
  h("p", "", head, "Deploy or reset a fabric. One lab operation at a time; the log is the job's own.");
  const wrap = h("div", "lab", root);
  const launch = h("section", "launch panel", wrap);
  h("h3", "", launch, "Launch");
  const pads = h("div", "pads", launch);
  const controls = h("div", "controls", launch);
  const logp = h("section", "joblog panel", wrap);
  h("h3", "", logp, "Job log");
  const lhead = h("div", "head", logp);
  const pre = h("pre", "", logp);
  pre.setAttribute("aria-live", "polite");
  // the Oracle compares two fabrics side by side: fabric-mir on mir and fabric-b on vs
  const pair = h("section", "pair panel", wrap);
  const exps = h("section", "exps panel", wrap);

  let sel = sessionStorage.getItem("mirweb.labsel"); // "stem/platform"
  let armed = null;  // "deploy" | "reset": the second click confirms a replacing action
  let job = sessionStorage.getItem("mirweb.job");
  let jobTimer = 0;
  let alive = true;
  let lastState = null;

  function entry(stem, platform) {
    return (store.lab?.deployed || []).find((d) => d.topo === stem && d.platform === platform);
  }

  function render() {
    labSig = JSON.stringify(store.lab?.deployed || []);
    pads.replaceChildren();
    for (const t of store.topologies) {
      for (const p of t.platforms) {
        const key = `${t.name}/${p}`;
        const b = h("button", "pad", pads);
        b.type = "button";
        b.dataset.platform = p;
        b.setAttribute("aria-pressed", String(sel === key));
        const d = entry(t.name, p);
        const lamp = h("i", `lamp ${d ? d.state : ""}`, b);
        lamp.title = d ? d.state : "not deployed";
        h("div", "t", b, t.name);
        h("div", "p", b, p);
        const topo = store.topo.get(t.name);
        const counts = topo ? `${topo.nodes.filter((n) => n.kind === "switch").length} switches · ${topo.nodes.filter((n) => n.kind === "host").length} hosts` : "";
        h("div", "s", b, d ? `${d.state}${counts ? ` · ${counts}` : ""}` : counts || "not deployed");
        b.addEventListener("click", () => { sel = key; armed = null; sessionStorage.setItem("mirweb.labsel", key); render(); });
      }
    }
    renderControls();
    renderPair();
  }

  function renderControls() {
    controls.replaceChildren();
    if (!sel) { h("span", "note", controls, "Pick a topology and platform."); return; }
    const [stem, platform] = sel.split("/");
    const topo = store.topo.get(stem);
    controls.dataset.platform = platform;
    h("span", "sel", controls, `${stem} on ${platform}`);
    const running = lastState === "running";
    // what a deploy replaces: mlab tears down every platform of the same lab name
    const name = topo?.topo_name;
    const replaced = (store.lab?.deployed || []).filter((d) => d.state !== "down" && (d.topo === stem
      || (name && store.topo.get(d.topo)?.topo_name === name)));
    for (const what of ["deploy", "reset"]) {
      const b = h("button", `btn ${armed === what ? "danger" : "primary"}`, controls,
        armed === what ? `confirm ${what}` : what === "deploy" ? "Deploy" : "Reset");
      b.type = "button";
      b.disabled = running;
      b.addEventListener("click", () => {
        if (replaced.length && armed !== what) { armed = what; renderControls(); return; }
        armed = null;
        start(what, stem, platform);
      });
    }
    if (running) h("span", "warn", controls, "a lab job is running; wait for it to end");
    else if (replaced.length) {
      h("span", "warn", controls, `this replaces ${replaced.map((d) => `${d.topo} on ${d.platform}`).join(", ")} (same lab name${name ? ` "${name}"` : ""}); click again to confirm`);
    } else h("span", "note", controls, "Deploy brings it up and turns on port counter polling (for the Fabric room's rates). Reset = destroy, then deploy.");
    ramLine(controls, sel, replaced.length > 0);
  }

  // --- RAM headroom (MemAvailable vs mlab's per-switch estimate; deploy itself checks too) ----
  let mem = null;
  async function loadMem() {
    try { mem = (await api("/api/lab/memory")).data; } catch { mem = null; }
    if (alive) { renderControls(); renderPair(); }
  }
  function ramLine(parent, key, replacing) {
    if (!mem || !mem.needs[key]) return;
    const need = mem.needs[key].mb, have = mem.available_mb;
    const row = h("div", "ram", parent);
    const bar = h("div", "rambar", row);
    const used = mem.total_mb - have;
    const a = h("i", "used", bar); a.style.width = `${(100 * used) / mem.total_mb}%`;
    const b = h("i", `need ${need > have && !replacing ? "over" : ""}`, bar); b.style.width = `${(100 * Math.min(need, have)) / mem.total_mb}%`;
    const fits = need <= have;
    h("span", `mono ${fits || replacing ? "" : "warnc"}`, row,
      `RAM: ${(have / 1024).toFixed(1)} GB available of ${(mem.total_mb / 1024).toFixed(1)} · this needs ≈${(need / 1024).toFixed(1)} GB (${mem.needs[key].per_switch_mb} MB × switches, mlab's estimate)${fits ? "" : replacing ? " · the fabric it replaces gives some back" : " · does not fit"}`);
  }

  function renderPair() {
    pair.replaceChildren();
    h("h3", "", pair, "Oracle pair");
    h("p", "note", pair, "The Oracle sends the same flows through both: fabric-mir (topology fab) on mir and fabric-b (fbb) on vs. Different lab names, so both can run at once; deploy one, then the other.");
    const rows = h("div", "pairrows", pair);
    for (const [stem, p] of [["fabric-mir", "mir"], ["fabric-b", "vs"]]) {
      const d = entry(stem, p);
      const r = h("div", "prow", rows);
      r.dataset.platform = p;
      h("i", `lamp ${d ? d.state : ""}`, r);
      h("span", "mono t", r, `${stem} on ${p}`);
      h("span", "note", r, d ? d.state : "not deployed");
      if (!d) {
        const need = mem?.needs[`${stem}/${p}`]?.mb;
        if (need && mem) h("span", `mono ${need <= mem.available_mb ? "" : "warnc"}`, r, `needs ≈${(need / 1024).toFixed(1)} GB · ${(mem.available_mb / 1024).toFixed(1)} GB free`);
        const b = h("button", "btn", r, "Select");
        b.type = "button";
        b.addEventListener("click", () => { sel = `${stem}/${p}`; armed = null; sessionStorage.setItem("mirweb.labsel", sel); render(); });
      }
    }
    const both = entry("fabric-mir", "mir") && entry("fabric-b", "vs");
    if (both) {
      const go = h("button", "btn primary", pair, "Open the Oracle");
      go.type = "button";
      go.addEventListener("click", () => ctx.go("oracle"));
    }
  }

  async function start(what, stem, platform) {
    let r;
    try {
      r = await api(`/api/lab/${what}`, { method: "POST", body: { topo: stem, platform }, ok409: true });
    } catch (e) {
      toast(`${what} refused: ${e.message}`, "fault");
      return;
    }
    if (r.status === 409 && (r.data.kind === "faults" || r.data.kind === "flows")) {
      toast(`${ctx.busyText(r.data)}; try again once it ends`, "fault");
      return;
    }
    if (r.status === 409) {
      toast(`busy: job ${r.data.busy} is running; showing its log`, "fault");
      follow(r.data.busy);
      return;
    }
    tick(`${what} ${stem} on ${platform}: job ${r.data.job}`, "job");
    follow(r.data.job);
  }

  function follow(id) {
    job = id;
    sessionStorage.setItem("mirweb.job", id);
    lastState = null;
    pollJob();
  }

  async function pollJob() {
    clearTimeout(jobTimer);
    if (!alive || !job) { renderJob(null); return; }
    let j;
    try {
      j = (await api(`/api/jobs/${encodeURIComponent(job)}`)).data;
    } catch (e) {
      if (e.status === 404) { renderJob({ id: job, state: "gone", log_tail: ["this job is no longer known to the server (restarted?)"] }); job = null; sessionStorage.removeItem("mirweb.job"); return; }
      renderJob({ id: job, state: "unreadable", log_tail: [e.message] });
      jobTimer = setTimeout(pollJob, JOB_POLL_MS * 3);
      return;
    }
    if (lastState === "running" && j.state !== "running") {
      tick(`job ${j.kind} ${j.state}`, j.state === "done" ? "ok" : "fault");
      toast(`${j.kind} ${j.state}`, j.state === "done" ? "ok" : "fault");
      ctx.refreshLab();
      loadMem();
    }
    const changed = lastState !== j.state;
    lastState = j.state;
    renderJob(j);
    if (changed) renderControls();
    if (j.state === "running") jobTimer = setTimeout(pollJob, JOB_POLL_MS);
  }

  function renderJob(j) {
    lhead.replaceChildren();
    if (!j) { pre.textContent = "No job yet. Deploy or reset to see its log here."; return; }
    h("span", "", lhead, `${j.kind || "job"} ${j.id}`);
    h("span", `state ${j.state}`, lhead, j.state);
    if (j.started) {
      const end = j.ended || Date.now() / 1000;
      h("span", "note", lhead, `${(end - j.started).toFixed(0)} s`);
    }
    const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 30;
    pre.textContent = (j.log_tail || []).join("\n") || "(no log lines yet)";
    if (j.result?.timings?.total_s) pre.textContent += `\n\ntotal ${j.result.timings.total_s.toFixed?.(1) ?? j.result.timings.total_s} s`;
    if (atBottom) pre.scrollTop = pre.scrollHeight;
  }

  let labSig = null;
  const onLab = () => { // re-draw only on a change: keeps focus and clicks steady between polls
    const sig = JSON.stringify(store.lab?.deployed || []);
    if (sig !== labSig) { labSig = sig; render(); loadMem(); }
  };
  bus.addEventListener("lab", onLab);
  Promise.all(store.topologies.map((t) => ctx.topology(t.name).catch(() => null))).then(() => { if (alive) render(); });
  render();
  pollJob();
  loadMem();
  const expView = mountExperiments(exps, { ...ctx, followJob: (id) => follow(id) });

  return {
    unmount() {
      alive = false;
      expView.unmount();
      clearTimeout(jobTimer);
      bus.removeEventListener("lab", onLab);
    },
  };
}
