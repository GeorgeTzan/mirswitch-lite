// The Oracle room (the paper's Fig. 13 as a game): does the emulated leaf put a flow on the
// spine the hardware it stands for would pick?
// - Build a flow (source/destination port sliders, or roll the dice) and send it, or fire a
//   volley of 20 (E5's flow generator with a random seed).
// - POST /api/flows runs the job; GET /api/flows/{job} fills in as it goes. For each flow the
//   hardware model's choice (ecmp.select on leaf1's real next hops) arrives first and is drawn
//   as a dashed ghost; then the packets go and the uplink whose TX counter took them lights up,
//   per deployed fabric (mir: fabric-mir; vs: fabric-b, else fabric), with a ✓/✗ stamp.
// - Dots on a lit path: one per 10 packets the uplink counter actually rose by.
// - The scoreboard counts measured, attributed flows only; an unattributed flow gets "?".
// Nothing is drawn for a fabric that is not deployed: it says so.

const COLS = [
  { id: "mir", label: "mir", wants: [["fabric-mir", "mir"]] },
  { id: "vs", label: "vs", wants: [["fabric-b", "vs"], ["fabric", "vs"]] },
];
const POLL_MS = 350;
const GONE_MAX = 4; // a job id 404s this many polls in a row: the server forgot it (restart)
const PKTS_PER_DOT = 10;
const SCORE_KEY = "mirweb.oracle.score";
const POS = { spine1: [92, 46], spine2: [268, 46], leaf1: [92, 156], leaf2: [268, 156], h1: [92, 236], h2: [268, 236] };

function loadScore() {
  try {
    const s = JSON.parse(sessionStorage.getItem(SCORE_KEY));
    if (s && s.mir && s.vs && Array.isArray(s.ledger)) return s;
  } catch { /* fresh */ }
  return { mir: { k: 0, n: 0, u: 0 }, vs: { k: 0, n: 0, u: 0 }, ledger: [], counted: {} };
}

export function mount(root, ctx) {
  const { store, bus, api, toast, tick, NS, reducedMotion } = ctx;
  const h = (tag, cls, parent, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    if (parent) parent.append(e);
    return e;
  };
  const s = (tag, attrs, parent) => {
    const e = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
    if (parent) parent.append(e);
    return e;
  };

  const score = loadScore();
  const save = () => { score.ledger = score.ledger.slice(0, 60); sessionStorage.setItem(SCORE_KEY, JSON.stringify(score)); };

  // --- DOM ------------------------------------------------------------------------------
  const head = h("div", "room-head", root);
  h("h2", "", head, "Oracle");
  h("p", "", head, "Does the emulated leaf put a flow where the hardware would? The model draws its guess; leaf1's uplink counters say where the packets went.");
  const wrap = h("div", "oracle", root);
  const arenas = h("div", "arenas", wrap);
  const side = h("div", "oside", wrap);

  const A = {};
  for (const c of COLS) {
    const el = h("section", "arena panel", arenas);
    el.dataset.platform = c.id;
    const top = h("header", "", el);
    h("span", "plat", top, c.label);
    const fab = h("span", "fab", top, "");
    const chip = h("span", "chip", top, "");
    const board = h("div", "board", el);
    const big = h("div", "big", board, "—");
    const frac = h("div", "frac", board, "");
    const svg = s("svg", { viewBox: "0 0 360 270", class: "mini", role: "img" }, el);
    const gWire = s("g", {}, svg), gGhost = s("g", {}, svg), gLit = s("g", {}, svg), gDots = s("g", {}, svg), gNode = s("g", {}, svg);
    const stamp = h("div", "stamp", el);
    const info = h("div", "info", el);
    const veil = h("div", "veil hidden", el);
    A[c.id] = { c, el, fab, chip, big, frac, svg, gWire, gGhost, gLit, gDots, gNode, stamp, info, veil, dots: [] };
    drawFabric(A[c.id]);
  }

  // builder
  const builder = h("section", "builder panel", side);
  h("h3", "", builder, "Build a flow");
  const fl = h("div", "flowline mono", builder);
  const fSrc = h("span", "ep", fl, "h1");
  h("span", "arrow", fl, "→");
  const fDst = h("span", "ep", fl, "h2");
  h("span", "proto", fl, "udp");
  const sliders = {};
  for (const [k, lbl, lo, hi] of [["sport", "source port", 1024, 65535], ["dport", "destination port", 1, 65535]]) {
    const row = h("label", "srow", builder);
    h("span", "k", row, lbl);
    const range = h("input", "", row);
    Object.assign(range, { type: "range", min: lo, max: hi, step: 1 });
    const num = h("input", "num mono", row);
    Object.assign(num, { type: "number", min: lo, max: hi, step: 1 });
    range.setAttribute("aria-label", lbl);
    num.setAttribute("aria-label", `${lbl} (number)`);
    range.addEventListener("input", () => { num.value = range.value; });
    num.addEventListener("change", () => { const v = Math.max(lo, Math.min(hi, Math.round(+num.value || lo))); num.value = v; range.value = v; });
    sliders[k] = { range, num, lo, hi };
  }
  const setPorts = (sp, dp) => {
    sliders.sport.range.value = sliders.sport.num.value = sp;
    sliders.dport.range.value = sliders.dport.num.value = dp;
  };
  setPorts(40000 + Math.floor(Math.random() * 20000), [53, 80, 443, 4789, 8080][Math.floor(Math.random() * 5)]);
  const btns = h("div", "obtns", builder);
  const dice = h("button", "btn dice", btns);
  dice.type = "button";
  dice.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="4"/><circle cx="8" cy="8" r="1.4"/><circle cx="16" cy="16" r="1.4"/><circle cx="12" cy="12" r="1.4"/></svg>Roll';
  dice.title = "random source and destination ports";
  const sendBtn = h("button", "btn primary", btns, "Send this flow");
  sendBtn.type = "button";
  const volley = h("button", "btn", btns, "Fire 20");
  volley.type = "button";
  volley.title = "20 flows from E5's generator with a random seed";
  const status = h("p", "ostatus", builder, "");
  status.setAttribute("aria-live", "polite");
  const legend = h("div", "olegend", builder);
  legend.innerHTML = '<span><i class="lg ghost"></i>model\'s prediction</span><span><i class="lg lit"></i>measured at leaf1\'s uplink</span><span><i class="lg dot"></i>1 dot = 10 packets counted</span>';

  const ledgerEl = h("section", "ledger panel", side);
  const lhead = h("header", "", ledgerEl);
  h("h3", "", lhead, "Flows");
  const resetBtn = h("button", "linkbtn", lhead, "reset score");
  resetBtn.type = "button";
  const table = h("table", "mono", ledgerEl);
  const thead = h("thead", "", table);
  const tr0 = h("tr", "", thead);
  for (const t of ["sport", "dport", "model", "mir", "vs"]) h("th", "", tr0, t);
  const tbody = h("tbody", "", table);
  h("p", "note small", ledgerEl, "Scored: flows whose packets one uplink took (≥ 150 of 200). Unattributed flows (?) are not scored.");

  // --- fabric drawing ---------------------------------------------------------------------
  function drawFabric(a) {
    const L = [["spine1", "leaf1"], ["spine1", "leaf2"], ["spine2", "leaf1"], ["spine2", "leaf2"], ["leaf1", "h1"], ["leaf2", "h2"]];
    for (const [p, q] of L) s("line", { x1: POS[p][0], y1: POS[p][1], x2: POS[q][0], y2: POS[q][1], class: "w" }, a.gWire);
    for (const [n, [x, y]] of Object.entries(POS)) {
      const g = s("g", { class: n.startsWith("h") ? "hnode" : "snode", transform: `translate(${x} ${y})` }, a.gNode);
      if (n.startsWith("h")) s("circle", { r: 15 }, g);
      else s("rect", { x: -40, y: -15, width: 80, height: 30, rx: 6 }, g);
      const t = s("text", { "text-anchor": "middle", dy: 4 }, g);
      t.textContent = n;
    }
  }
  const pathPts = (spine) => [POS.h1, POS.leaf1, POS[spine], POS.leaf2, POS.h2];
  const ptsAttr = (pts) => pts.map((p) => p.join(",")).join(" ");

  function ghost(a, spine) {
    a.gGhost.replaceChildren();
    if (!spine) return;
    s("polyline", { points: ptsAttr(pathPts(spine)), class: "ghost" }, a.gGhost);
  }

  function lit(a, path, match) {
    a.gLit.replaceChildren();
    a.gLit.classList.remove("prev");
    a.gDots.classList.remove("prev");
    a.gDots.replaceChildren();
    a.dots = [];
    if (!path || typeof path !== "object" || !path.spine) return;
    const meas = [POS.h1, POS.leaf1, POS[path.spine]];
    const rest = [POS[path.spine], POS.leaf2, POS.h2];
    s("polyline", { points: ptsAttr(meas), class: `lit ${match === false ? "miss" : ""}` }, a.gLit);
    s("polyline", { points: ptsAttr(rest), class: "after" }, a.gLit);
    const counted = path.iface && path.delta ? path.delta[path.iface] : 0;
    const n = Math.max(1, Math.round(counted / PKTS_PER_DOT));
    if (reducedMotion()) {
      for (let i = 0; i < n; i++) {
        const [x, y] = along(meas, (i + 0.5) / n);
        s("circle", { cx: x, cy: y, r: 2.4, class: "pkt" }, a.gDots);
      }
      return;
    }
    const t0 = performance.now();
    for (let i = 0; i < n; i++) a.dots.push({ el: s("circle", { r: 2.4, class: "pkt", opacity: 0 }, a.gDots), t0: t0 + i * 55, pts: meas });
  }

  function along(pts, f) {
    const seg = [];
    let tot = 0;
    for (let i = 1; i < pts.length; i++) { const d = Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]); seg.push(d); tot += d; }
    let d = f * tot;
    for (let i = 0; i < seg.length; i++) {
      if (d <= seg[i]) { const k = d / seg[i]; return [pts[i][0] + (pts[i + 1][0] - pts[i][0]) * k, pts[i][1] + (pts[i + 1][1] - pts[i][1]) * k]; }
      d -= seg[i];
    }
    return pts[pts.length - 1];
  }

  let raf = 0;
  function frame(now) {
    raf = requestAnimationFrame(frame);
    for (const a of Object.values(A)) {
      for (const d of a.dots) {
        const f = (now - d.t0) / 900;
        if (f < 0) continue;
        if (f > 1) { d.el.setAttribute("opacity", 0); continue; }
        const [x, y] = along(d.pts, f);
        d.el.setAttribute("cx", x); d.el.setAttribute("cy", y); d.el.setAttribute("opacity", 1);
      }
    }
  }
  if (!reducedMotion()) raf = requestAnimationFrame(frame);

  function stampIt(a, kind, text) {
    a.stamp.className = `stamp ${kind}`;
    a.stamp.textContent = text;
    void a.stamp.offsetWidth; // restart the CSS animation
    a.stamp.classList.add("on");
  }

  // --- availability -------------------------------------------------------------------------
  function running(stem, plat) {
    return (store.lab?.deployed || []).some((d) => d.topo === stem && d.platform === plat && d.state !== "down");
  }
  function colTarget(c) {
    const hit = c.wants.find(([st, p]) => running(st, p));
    return hit ? { stem: hit[0], platform: hit[1] } : null;
  }
  let jobRunning = false;
  function renderAvail() {
    let any = false;
    for (const c of COLS) {
      const a = A[c.id];
      const t = colTarget(c);
      a.el.classList.toggle("off", !t);
      a.veil.classList.toggle("hidden", !!t);
      if (t) { any = true; a.fab.textContent = `${t.stem}`; a.chip.textContent = "deployed"; a.chip.className = "chip up"; }
      else {
        a.fab.textContent = c.wants.map(([st]) => st).join(" / ");
        a.chip.textContent = "not deployed"; a.chip.className = "chip";
        a.veil.replaceChildren();
        h("b", "", a.veil, "not deployed");
        h("span", "", a.veil, `${c.wants[0][0]} on ${c.wants[0][1]} is not running, so ${c.label} has no column in this run.`);
        const go = h("button", "btn", a.veil, "Deploy it in the Lab");
        go.type = "button";
        go.addEventListener("click", () => { sessionStorage.setItem("mirweb.labsel", `${c.wants[0][0]}/${c.wants[0][1]}`); ctx.go("lab"); });
      }
    }
    for (const b of [sendBtn, volley]) b.disabled = !any || jobRunning;
    if (!any && !jobRunning) status.textContent = "No fabric to measure: deploy fabric-mir on mir and/or fabric-b on vs in the Lab room.";
    else if (!jobRunning && !status.dataset.sticky) status.textContent = "";
  }

  function renderBoard() {
    for (const c of COLS) {
      const sc = score[c.id], a = A[c.id];
      a.big.textContent = sc.n ? `${Math.round((100 * sc.k) / sc.n)}%` : "—";
      a.frac.textContent = sc.n || sc.u ? `${sc.k}/${sc.n} on the predicted spine${sc.u ? ` · ${sc.u} unattributed` : ""}` : "no scored flows yet";
    }
    tbody.replaceChildren();
    for (const r of score.ledger) {
      const tr = h("tr", "", tbody);
      h("td", "", tr, r.sport);
      h("td", "", tr, r.dport);
      h("td", "", tr, (r.model || "—").replace("spine", "s"));
      for (const c of COLS) {
        const v = r[c.id];
        const td = h("td", `res ${v?.cls || ""}`, tr, v ? v.text : "");
        if (v?.title) td.title = v.title;
      }
    }
  }

  // --- the run ------------------------------------------------------------------------------
  let job = null, pollT = 0, alive = true, gone = 0; // gone: 404s in a row for `job`
  const seen = new Map(); // `${job}:${i}:${col}` -> rendered phase

  async function start(body) {
    let r;
    try { r = await api("/api/flows", { method: "POST", body, ok409: true }); }
    catch (e) { toast(`flows refused: ${e.message}`, "fault"); return; }
    if (r.status === 409) {
      toast(r.data?.busy ? ctx.busyText(r.data, "another flows run") : `flows refused: ${r.data?.detail || "busy"}`, "fault");
      return;
    }
    job = r.data.job;
    gone = 0;
    sessionStorage.setItem("mirweb.oracle.job", job);
    jobRunning = true;
    status.dataset.sticky = "";
    status.textContent = body.n > 1 ? `volley of ${body.n} (seed ${body.seed}): preparing…` : `sport ${body.sport} → dport ${body.dport}: preparing…`;
    tick(`oracle: ${body.n} flow${body.n > 1 ? "s" : ""} (job ${job})`, "job");
    renderAvail();
    poll();
  }

  async function poll() {
    clearTimeout(pollT);
    if (!alive || !job) return;
    let v;
    try { v = (await api(`/api/flows/${encodeURIComponent(job)}`)).data; gone = 0; }
    catch (e) {
      if (e.status === 404) {
        if (++gone < GONE_MAX) { pollT = setTimeout(poll, POLL_MS); return; }
        // the server no longer knows the run (it restarted): stop, free the buttons, say so
        job = null; gone = 0;
        jobRunning = false;
        sessionStorage.removeItem("mirweb.oracle.job");
        status.dataset.sticky = "1";
        status.textContent = "This run is no longer known to the server (restarted?); start a new one.";
        renderAvail();
        return;
      }
      status.textContent = `unreadable: ${e.message}`; pollT = setTimeout(poll, POLL_MS * 3); return;
    }
    apply(v);
    if (v.state === "running") pollT = setTimeout(poll, POLL_MS);
    else {
      jobRunning = false;
      status.dataset.sticky = "1";
      if (v.state === "failed") { status.textContent = `failed: ${v.error}`; toast(`flows failed: ${v.error}`, "fault"); }
      else status.textContent = `done: ${v.flows.length} flow${v.flows.length === 1 ? "" : "s"} measured (${v.pkts_per_flow} packets each).`;
      renderAvail();
    }
  }

  function apply(v) {
    for (const c of COLS) {
      const f = v.fabrics?.[c.id];
      const a = A[c.id];
      if (!f) continue;
      a.info.replaceChildren();
      if (f.state === "ready") {
        const sp = Object.entries(f.members || {}).map(([nh, ifc]) => `${f.spine_of?.[nh] || nh} via ${ifc}`).join(" · ");
        h("div", "", a.info, `${f.topo} · next hops ${sp}`);
        const hp = (f.hash_platform || "").replace(/^x86_64-|-r0$/g, "");
        const hl = h("div", "", a.info, `model: ${hp} hash (${f.hash_platform_source})`);
        if (f.hash_loaded === true) h("span", "loaded", hl, " · leaf1 logged loading it");
        else if (f.hash_loaded === false) h("span", "warnc", hl, " · leaf1 did NOT log loading it");
      } else if (f.state === "error") {
        h("div", "warnc", a.info, `${f.topo}: ${f.error}`);
      }
    }
    const last = v.flows[v.flows.length - 1];
    if (!last) { status.textContent = v.state === "running" ? "reading leaf1's next hops and counters…" : status.textContent; return; }
    if (v.state === "running") status.textContent = `flow ${last.i + 1} of ${v.n}: sport ${last.flow.src_port} → dport ${last.flow.dst_port}`;
    const newest = {}, justLit = {};
    for (const c of COLS) newest[c.id] = Math.max(-1, ...v.flows.filter((r) => r[`${c.id}_path`] && typeof r[`${c.id}_path`] === "object").map((r) => r.i));
    for (const rec of v.flows) {
      const key = `${v.id}:${rec.i}`;
      let row = score.ledger.find((r) => r.key === key);
      if (!row) {
        row = { key, sport: rec.flow.src_port, dport: rec.flow.dst_port, model: rec.model_path?.spine };
        score.ledger.unshift(row);
      }
      for (const c of COLS) {
        const p = rec[`${c.id}_path`], m = rec[`${c.id}_match`];
        const model = (rec.model_paths?.[c.id] || rec.model_path)?.spine;
        const a = A[c.id];
        const phase = p === null ? "ghost" : typeof p === "string" ? p : "done";
        const sk = `${key}:${c.id}`;
        if (seen.get(sk) === phase) continue;
        seen.set(sk, phase);
        const isLast = rec.i === last.i;
        // the newest measured flow of this column: between two polls the job may measure one flow and
        // queue the next, so "last" alone would never light it; the next flow's ghost, if already queued, stays
        const isNewest = rec.i === newest[c.id];
        const pending = last[`${c.id}_path`] === null && !isLast;
        if (phase === "ghost") {
          // the previous flow's measured path and stamp stay, dimmed, until this one is measured
          if (isLast) {
            ghost(a, model);
            // (a result that only just arrived in this same poll stays bright until the next poll)
            if (!justLit[c.id]) { a.gLit.classList.add("prev"); a.gDots.classList.add("prev"); a.stamp.classList.add("old"); }
          }
          row[c.id] = { text: "…", cls: "pending" };
        } else if (phase === "not deployed" || phase === "error") {
          row[c.id] = { text: phase === "error" ? "err" : "—", cls: "na", title: phase };
        } else {
          if (isNewest) {
            if (!pending) ghost(a, model);
            lit(a, p, m);
            justLit[c.id] = true;
          }
          if (p.error) { row[c.id] = { text: "err", cls: "na", title: p.error }; if (isNewest) stampIt(a, "unk", "err"); }
          else if (m === null) {
            row[c.id] = { text: "?", cls: "unk", title: `unattributed: ${p.unattributed} (${JSON.stringify(p.delta)})` };
            if (isNewest) stampIt(a, "unk", "?");
          } else {
            row[c.id] = { text: `${m ? "✓" : "✗"} ${p.spine.replace("spine", "s")}`, cls: m ? "ok" : "bad", title: `uplink ${p.iface}: TX +${p.delta?.[p.iface]}` };
            if (isNewest) stampIt(a, m ? "ok" : "bad", m ? "✓" : "✗");
          }
          if (!score.counted[sk]) {
            score.counted[sk] = 1;
            if (!p.error) { if (m === null) score[c.id].u++; else { score[c.id].n++; if (m) score[c.id].k++; } }
          }
        }
      }
    }
    const keys = Object.keys(score.counted);
    if (keys.length > 400) for (const k of keys.slice(0, keys.length - 400)) delete score.counted[k];
    save();
    renderBoard();
  }

  // --- controls -----------------------------------------------------------------------------
  dice.addEventListener("click", () => {
    setPorts(20000 + Math.floor(Math.random() * 41000), 1024 + Math.floor(Math.random() * 64512));
    if (!reducedMotion()) { dice.classList.remove("roll"); void dice.offsetWidth; dice.classList.add("roll"); }
  });
  sendBtn.addEventListener("click", () => start({ n: 1, seed: 0, sport: +sliders.sport.num.value, dport: +sliders.dport.num.value }));
  volley.addEventListener("click", () => start({ n: 20, seed: Math.floor(Math.random() * 2 ** 31) }));
  resetBtn.addEventListener("click", () => {
    for (const c of COLS) score[c.id] = { k: 0, n: 0, u: 0 };
    score.ledger = []; score.counted = {};
    save(); renderBoard();
  });

  const onLab = () => renderAvail();
  bus.addEventListener("lab", onLab);
  ctx.topology("fabric-mir").then((t) => {
    const ip = (n) => t.nodes.find((x) => x.name === n)?.ip?.split("/")[0];
    fSrc.textContent = `h1 ${ip("h1") || ""}`; fDst.textContent = `h2 ${ip("h2") || ""}`;
  }).catch(() => {});
  renderAvail();
  renderBoard();
  // a run started before leaving the room: pick it up again (scores are counted once)
  const resume = sessionStorage.getItem("mirweb.oracle.job");
  if (resume) {
    job = resume;
    api(`/api/flows/${encodeURIComponent(job)}`).then(({ data }) => {
      if (!alive) return;
      if (data.state === "running") { jobRunning = true; renderAvail(); }
      apply(data);
      if (data.state === "running") poll(); else sessionStorage.removeItem("mirweb.oracle.job");
    }).catch(() => sessionStorage.removeItem("mirweb.oracle.job"));
  }

  return {
    unmount() {
      alive = false;
      clearTimeout(pollT);
      cancelAnimationFrame(raf);
      bus.removeEventListener("lab", onLab);
    },
  };
}
