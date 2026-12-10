// The X-ray room (mir only): what the semantic adaptor makes of SONiC's SAI calls.
// - The switch exploded into layers: SONiC (orchagent/syncd) -> SAI -> semantic adaptor -> VPP.
//   Each new entry of the adaptor's SAI->VPP log (GET /api/sai/{sw}/log) drops a pulse through
//   the layers it reached: a call with no VPP operation stops at the adaptor; one the adaptor
//   refused (TableFull, MissingDependency, ...) stops there in red. The backlog present when the
//   room opens is listed but not animated: only calls that happen while you watch move.
// - The paper's Fig. 6 layout from the adaptor's snapshot (GET /api/sai/{sw}/tables): the prefix
//   table -> next-hop table / groups; click a prefix to trace it, with an arrow to its VPP FIB
//   entry (GET /api/vppfib/{sw}?prefix=..., `vppctl show ip fib`). TCAM gauge: used / capacity.
// - Provoke calls: shut / start one of the switch's uplinks through the restricted console.
import { runLine, describe } from "./oneshot.js";

const LOG_MS = 2000;
const TABLES_MS = 3000;
const MAX_PULSES = 8;
const LAYERS = [
  { id: "sonic", name: "SONiC", sub: "orchagent → syncd" },
  { id: "sai", name: "SAI", sub: "the call syncd makes" },
  { id: "sem", name: "semantic adaptor", sub: "shadow FIB · TCAM · pending queue" },
  { id: "vpp", name: "VPP", sub: "FIB operations" },
];
const SPECIAL = new Set(["drop", "cpu", "connected"]);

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

  const head = h("div", "room-head", root);
  h("h2", "", head, "X-ray");
  const sub = h("p", "", head, "SONiC's SAI calls, and what the semantic adaptor turned each into in VPP.");
  const wrap = h("div", "xray", root);
  wrap.dataset.platform = "mir";
  const tabs = h("div", "swtabs", wrap);
  const left = h("div", "xleft", wrap);
  const rightCol = h("div", "xright", wrap);

  // layers
  const stackBox = h("section", "stack panel", left);
  const stack = s("svg", { viewBox: "0 0 420 330", class: "layers", role: "img", "aria-label": "Layers: SONiC, SAI, semantic adaptor, VPP" }, stackBox);
  const L = {};
  LAYERS.forEach((ly, i) => {
    const y = 28 + i * 74;
    const g = s("g", { class: `slab ${ly.id}`, transform: `translate(0 ${y})` }, stack);
    s("path", { d: "M70 0 L390 0 L350 46 L30 46 Z", class: "face" }, g);
    const t = s("text", { x: 56, y: 21, class: "lname" }, g); t.textContent = ly.name;
    const st = s("text", { x: 56, y: 36, class: "lsub" }, g); st.textContent = ly.sub;
    const said = s("text", { x: 372, y: 28, "text-anchor": "end", class: "lsaid" }, g);
    L[ly.id] = { g, said, y: y + 23 };
  });
  s("line", { x1: 210, y1: 14, x2: 210, y2: 316, class: "spine" }, stack);
  const gPulse = s("g", {}, stack);
  const logBox = h("section", "xlog panel", left);
  const lh = h("header", "", logBox);
  h("h3", "", lh, "SAI → VPP log");
  const logAge = h("span", "age mono", lh, "");
  const logList = h("ol", "mono", logBox);

  // Fig. 6
  const gauge = h("section", "gauge panel", rightCol);
  const fig = h("section", "fig6 panel", rightCol);
  const fh = h("header", "", fig);
  h("h3", "", fh, "Prefix table → next hops / groups → VPP FIB");
  h("span", "note small", fh, "click a prefix to trace it");
  const grid = h("div", "f6", fig);
  const colP = h("div", "f6col", grid);
  const colN = h("div", "f6col", grid);
  const colV = h("div", "f6col vppcol", grid);
  const wires = s("svg", { class: "f6wires", "aria-hidden": "true" }, grid);
  const provoke = h("section", "provoke panel", rightCol);

  const veil = h("div", "empty hidden", root);

  // --- state -----------------------------------------------------------------------------------
  let fabric = null, sw = sessionStorage.getItem("mirweb.xray.sw") || null;
  let tables = null, log = [], seen = null;
  let picked = sessionStorage.getItem("mirweb.xray.prefix") || "192.168.12.0/24";
  let fib = null, fibFor = null;
  let alive = true, logT = 0, tabT = 0;
  const queue = [];
  let playing = false;

  const q = () => `topo=${encodeURIComponent(fabric.stem)}`;

  async function renderTabs() {
    let names = [];
    try { const t = await ctx.topology(fabric.stem); names = t.nodes.filter((n) => n.kind === "switch").map((n) => n.name); } catch { /* none */ }
    if (!names.includes(sw)) sw = names.includes("leaf1") ? "leaf1" : names[0] || null;
    tabs.replaceChildren(...names.map((n) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "swtab"; b.textContent = n;
      b.setAttribute("aria-selected", String(n === sw));
      b.addEventListener("click", () => {
        if (n === sw) return;
        sw = n; sessionStorage.setItem("mirweb.xray.sw", n);
        tables = null; log = []; seen = null; fib = null; fibFor = null;
        renderTabs(); pollLog(); pollTables();
      });
      return b;
    }));
  }

  // --- log and pulses ---------------------------------------------------------------------------
  const key = (e) => `${e.ts}|${e.sai}|${e.status}`;
  async function pollLog() {
    clearTimeout(logT);
    if (!alive) return;
    logT = setTimeout(pollLog, LOG_MS);
    if (!fabric || !sw || document.hidden) return;
    const mine = sw;
    let data;
    try { data = (await api(`/api/sai/${encodeURIComponent(mine)}/log?tail=50&${q()}`)).data; }
    catch (e) { logAge.textContent = `unreadable: ${e.message}`; return; }
    if (mine !== sw) return;
    const fresh = [];
    if (seen === null) seen = new Set(data.map(key));
    else for (const e of data) if (!seen.has(key(e))) { seen.add(key(e)); fresh.push(e); }
    if (seen.size > 2000) seen = new Set(data.map(key));
    log = data;
    logAge.textContent = `${data.length} newest · ${new Date().toLocaleTimeString([], { hour12: false })}`;
    renderLog(new Set(fresh.map(key)));
    if (fresh.length) {
      for (const e of fresh.slice(-MAX_PULSES)) queue.push(e);
      if (fresh.length > MAX_PULSES) tick(`${sw}: ${fresh.length} SAI calls (showing the last ${MAX_PULSES})`, "job");
      for (const e of fresh.slice(-3)) tick(`${sw} SAI ${e.sai} → ${e.status}${e.vpp?.length ? ` · VPP ${e.vpp.map((o) => `${o.kind} ${o.prefix}`).join(", ")}` : ""}`, e.status === "Ok" ? "job" : "fault");
      play();
      pollTables(); // the snapshot changed with them
    }
  }

  function renderLog(fresh) {
    logList.replaceChildren(...[...log].reverse().map((e) => {
      const li = document.createElement("li");
      if (fresh.has(key(e))) li.className = "new";
      if (e.status !== "Ok") li.classList.add("bad");
      const t = h("time", "", li, new Date(e.ts).toLocaleTimeString([], { hour12: false }));
      t.title = String(e.ts);
      h("span", "call", li, e.sai);
      h("span", "st", li, e.status);
      const ops = (e.vpp || []).map((o) => `${o.kind} ${o.prefix} → ${o.paths.map((p) => p.ip).join(", ")}`);
      if (e.steps?.length) ops.push(`${e.steps.length} plan steps`);
      if (e.missing) ops.push(`missing ${e.missing}`);
      h("span", "ops", li, ops.join(" · ") || "no VPP op");
      li.addEventListener("click", () => { const p = e.vpp?.[0]?.prefix || (e.sai.match(/ROUTE_ENTRY (\S+)/) || [])[1]; if (p) pick(p); });
      return li;
    }));
  }

  function says(e) {
    const [op, obj, ...rest] = e.sai.split(" ");
    return {
      sonic: `${op} ${rest.join(" ") || obj}`,
      sai: `sai_${op}_${obj.toLowerCase()}`,
      sem: e.status,
      vpp: (e.vpp || []).map((o) => `${o.kind} ${o.prefix}`).join(", ") || (e.steps?.length ? `${e.steps.length} steps` : ""),
    };
  }

  async function play() {
    if (playing) return;
    playing = true;
    while (queue.length && alive) {
      const e = queue.shift();
      const sy = says(e);
      const ok = e.status === "Ok";
      const reach = ["sonic", "sai", "sem"];
      if (ok && (e.vpp?.length || e.steps?.length)) reach.push("vpp");
      for (const id of Object.keys(L)) { L[id].said.textContent = ""; L[id].g.classList.remove("hit", "bad"); }
      const bead = s("circle", { cx: 210, cy: L.sonic.y, r: 7, class: `bead ${ok ? "" : "bad"}` }, gPulse);
      const trail = s("line", { x1: 210, y1: L.sonic.y, x2: 210, y2: L.sonic.y, class: `trail ${ok ? "" : "bad"}` }, gPulse);
      for (let i = 0; i < reach.length; i++) {
        const id = reach[i];
        const y = L[id].y;
        if (!reducedMotion() && i > 0) await glide(bead, trail, L[reach[i - 1]].y, y, 260);
        else { bead.setAttribute("cy", y); trail.setAttribute("y2", y); }
        L[id].g.classList.add("hit");
        if (!ok && id === "sem") L[id].g.classList.add("bad");
        L[id].said.textContent = sy[id] || "";
      }
      if (reach.length === 3 && ok) L.vpp.said.textContent = "(no VPP op)";
      await wait(reducedMotion() ? 600 : 420);
      bead.remove(); trail.remove();
    }
    playing = false;
  }
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  function glide(bead, trail, y0, y1, ms) {
    return new Promise((res) => {
      const t0 = performance.now();
      const step = (now) => {
        const f = Math.min(1, (now - t0) / ms);
        const y = y0 + (y1 - y0) * (1 - (1 - f) * (1 - f));
        bead.setAttribute("cy", y); trail.setAttribute("y2", y);
        if (f < 1 && alive) requestAnimationFrame(step); else res();
      };
      requestAnimationFrame(step);
    });
  }

  // --- tables (Fig. 6) ----------------------------------------------------------------------------
  async function pollTables() {
    clearTimeout(tabT);
    if (!alive) return;
    tabT = setTimeout(pollTables, TABLES_MS);
    if (!fabric || !sw || document.hidden) return;
    const mine = sw;
    try {
      const d = (await api(`/api/sai/${encodeURIComponent(mine)}/tables?${q()}`)).data;
      if (mine !== sw) return;
      const sig = JSON.stringify(d);
      if (sig !== renderTables.sig) { renderTables.sig = sig; tables = d; renderTables(); }
    } catch (e) {
      gauge.replaceChildren();
      h("p", "warnc", gauge, `tables unreadable: ${e.message}`);
    }
  }

  function renderGauge() {
    gauge.replaceChildren();
    const used = tables.used, cap = tables.capacity;
    const gh = h("header", "", gauge);
    h("h3", "", gh, "TCAM");
    h("span", "mono", gh, `${used} / ${cap} routes${tables.parked ? ` · ${tables.parked} parked` : ""}`);
    const bar = h("div", "tbar", gauge);
    const fill = h("i", "", bar);
    fill.style.width = `${Math.min(100, (100 * used) / Math.max(1, cap))}%`;
    if (used >= cap) bar.classList.add("full");
    const ticks = h("div", "tticks mono", gauge);
    h("span", "", ticks, "0");
    h("span", "", ticks, `capacity ${cap} (/etc/mirswitch/semantic.json)`);
  }

  function renderTables() {
    renderGauge();
    const nh = new Map(tables.nexthops.map((n) => [n.index, n]));
    const groups = new Map(tables.groups.map((g) => [g.id, g]));
    colP.replaceChildren(); colN.replaceChildren();
    h("h4", "", colP, `Prefix table (${tables.prefixes.length})`);
    const pl = h("ul", "rows mono", colP);
    for (const p of tables.prefixes) {
      const li = h("li", "", pl);
      li.tabIndex = 0;
      li.dataset.prefix = p.prefix;
      h("span", "", li, p.prefix);
      h("span", "ref", li, p.group ? `group ${p.group.replace("oid:0x", "")}` : `nh #${p.nh_index}`);
      li.addEventListener("click", () => pick(p.prefix));
      li.addEventListener("keydown", (e) => { if (e.key === "Enter") pick(p.prefix); });
    }
    h("h4", "", colN, `Next-hop table (${tables.nexthops.length})`);
    const nl = h("ul", "rows mono", colN);
    for (const n of tables.nexthops) {
      const li = h("li", SPECIAL.has(n.ip) ? "special" : "", nl);
      li.dataset.nh = n.index;
      li.dataset.ip = n.ip;
      h("span", "", li, `#${n.index} ${n.ip}`);
      h("span", "ref", li, n.rif === "oid:0x0" ? "" : `rif ${n.rif.replace("oid:0x", "")}`);
    }
    h("h4", "", colN, `Groups (${tables.groups.length})`);
    const gl = h("ul", "rows mono", colN);
    for (const g of tables.groups) {
      const li = h("li", "", gl);
      li.dataset.group = g.id;
      h("span", "", li, g.id.replace("oid:0x", "grp "));
      h("span", "ref", li, g.members.map((m) => `#${m.nh_index}`).join(" "));
    }
    if (!groups.size) h("p", "note small", colN, "no ECMP groups");
    renderProvoke();
    highlight();
  }

  function pick(prefix) {
    picked = prefix;
    sessionStorage.setItem("mirweb.xray.prefix", prefix);
    fib = null;
    highlight();
    loadFib();
  }

  async function loadFib() {
    colV.replaceChildren();
    h("h4", "", colV, "VPP FIB");
    if (!picked) return;
    const want = picked, mine = sw;
    const box = h("div", "fibcard", colV);
    h("div", "pfx mono", box, picked);
    h("p", "note small", box, "vppctl show ip fib …");
    try {
      const d = (await api(`/api/vppfib/${encodeURIComponent(mine)}?prefix=${encodeURIComponent(want)}&${q()}`)).data;
      if (want !== picked || mine !== sw) return;
      fib = d; fibFor = want;
      box.replaceChildren();
      h("div", "pfx mono", box, d.prefix);
      h("p", "note small mono", box, d.argv.join(" "));
      if (d.buckets.length) {
        h("div", "k", box, `load-balance: ${d.buckets.length} bucket${d.buckets.length > 1 ? "s" : ""}`);
        const ul = h("ul", "buckets mono", box);
        for (const b of d.buckets) { const li = h("li", "", ul); li.dataset.via = b.via; h("span", "", li, `[${b.bucket}]`); h("span", "", li, `via ${b.via}`); h("span", "ref", li, b.iface); }
      } else h("div", "k", box, "no load-balance buckets (drop, punt or receive)");
      const det = h("details", "", box);
      h("summary", "", det, "raw output");
      h("pre", "", det, d.text || d.stderr || "(empty)");
      highlight();
    } catch (e) {
      if (want !== picked) return;
      box.replaceChildren();
      h("p", "warnc", box, `${want}: ${e.message}`);
    }
  }

  function highlight() {
    for (const el of grid.querySelectorAll(".on")) el.classList.remove("on");
    wires.replaceChildren();
    if (!tables || !picked) return;
    const p = tables.prefixes.find((x) => x.prefix === picked);
    const pEl = colP.querySelector(`li[data-prefix="${CSS.escape(picked)}"]`);
    if (!p || !pEl) return;
    pEl.classList.add("on");
    const targets = [];
    if (p.group) {
      const gEl = colN.querySelector(`li[data-group="${CSS.escape(p.group)}"]`);
      if (gEl) { gEl.classList.add("on"); targets.push([pEl, gEl]); }
      const g = tables.groups.find((x) => x.id === p.group);
      for (const m of g?.members || []) {
        const nEl = colN.querySelector(`li[data-nh="${m.nh_index}"]`);
        if (nEl) { nEl.classList.add("on"); if (gEl) targets.push([gEl, nEl, "in"]); }
      }
    } else {
      const nEl = colN.querySelector(`li[data-nh="${p.nh_index}"]`);
      if (nEl) { nEl.classList.add("on"); targets.push([pEl, nEl]); }
    }
    const card = colV.querySelector(".fibcard");
    if (card && fibFor === picked) {
      for (const nEl of colN.querySelectorAll("li.on[data-nh]")) {
        const ip = nEl.dataset.ip;
        const bEl = colV.querySelector(`li[data-via="${CSS.escape(ip)}"]`);
        targets.push([nEl, bEl || card, "vpp"]);
        if (bEl) bEl.classList.add("on");
      }
      if (!colN.querySelector("li.on[data-nh]")) targets.push([pEl, card, "vpp"]);
    }
    drawWires(targets);
  }

  function drawWires(pairs) {
    const g = grid.getBoundingClientRect();
    wires.setAttribute("viewBox", `0 0 ${g.width} ${g.height}`);
    for (const [a, b, kind] of pairs) {
      const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
      if (!ra.height || !rb.height) continue;
      let x1 = ra.right - g.left, y1 = ra.top + ra.height / 2 - g.top;
      let x2 = rb.left - g.left, y2 = rb.top + rb.height / 2 - g.top;
      if (kind === "in") { x1 = ra.left - g.left + 6; x2 = rb.left - g.left + 6; }
      const d = kind === "in"
        ? `M${x1} ${y1} C ${x1 - 26} ${y1}, ${x2 - 26} ${y2}, ${x2} ${y2}`
        : `M${x1} ${y1} C ${x1 + 40} ${y1}, ${x2 - 40} ${y2}, ${x2} ${y2}`;
      s("path", { d, class: kind === "vpp" ? "vpp" : "" }, wires);
      s("circle", { cx: x2, cy: y2, r: 3 }, wires);
    }
  }

  // --- provoke ------------------------------------------------------------------------------------
  // A static route would be the gentlest trigger, but on this image `config route add` stops
  // in CONFIG_DB: bgpcfgd's vtysh needs FRR's mgmtd, which does not run (checked live), so no
  // SAI call follows. Flapping one of the switch's uplinks makes real ones: BGP withdraws the
  // routes over it and the adaptor shrinks (then regrows) the ECMP groups.
  let provokeOut = "";
  function renderProvoke() {
    provoke.replaceChildren();
    h("h3", "", provoke, "Provoke SAI calls");
    const topo = store.topo.get(fabric.stem);
    const sws = new Set((topo?.nodes || []).filter((n) => n.kind === "switch").map((n) => n.name));
    const l = (topo?.links || []).find((x) => (x.a === sw && sws.has(x.b)) || (x.b === sw && sws.has(x.a)));
    if (!l) { h("p", "note", provoke, "this switch has no switch-facing port to flap."); return; }
    const mine = l.a === sw ? l.ports.mir.a : l.ports.mir.b;
    const peer = l.a === sw ? l.b : l.a;
    h("p", "note small", provoke, `Flap ${sw} ${mine} (to ${peer}) with config interface shutdown / startup: BGP withdraws what it learnt there and the adaptor rewrites the ECMP routes. Watch the calls drop through the layers. Start it again when done.`);
    const row = h("div", "obtns", provoke);
    const out = h("pre", "brkout", provoke, provokeOut);
    for (const [verb, label, cls] of [["shutdown", `Shut ${mine}`, "danger"], ["startup", `Start ${mine}`, "primary"]]) {
      const b = h("button", `btn ${cls}`, row, label);
      b.type = "button";
      b.addEventListener("click", async () => {
        b.disabled = true;
        const line = `config interface ${verb} ${mine}`;
        out.textContent = `${sw}> ${line}\n…`;
        const r = await runLine(ctx, { topo: fabric.stem, platform: "mir", sw, line });
        b.disabled = false;
        provokeOut = out.textContent = `${sw}> ${line}\n${[r.stdout, r.stderr].filter(Boolean).join("\n").trim() || "(no output)"}\n[${describe(r)}]`;
        tick(`${sw}: ${line}: ${describe(r)}`, verb === "shutdown" ? "fault" : "job");
        clearTimeout(logT); logT = setTimeout(pollLog, 500);
      });
    }
  }

  // --- lifecycle -------------------------------------------------------------------------------------
  async function onLab() {
    const d = (store.lab?.deployed || []).find((x) => x.platform === "mir" && x.state !== "down" && x.known !== false);
    const changed = (d?.topo || null) !== (fabric?.stem || null);
    fabric = d ? { stem: d.topo } : null;
    wrap.classList.toggle("hidden", !fabric);
    veil.classList.toggle("hidden", !!fabric);
    if (!fabric) {
      veil.replaceChildren();
      const card = h("div", "card panel", veil);
      h("h3", "", card, "mir only: no mir fabric is deployed");
      h("p", "", card, "The semantic adaptor sits between SAI and VPP in mir's syncd. vs has no VPP, and plain vpp has no adaptor, so there is nothing to look into on them.");
      const b = h("button", "btn primary", card, "Deploy fabric-mir in the Lab");
      b.type = "button"; b.dataset.platform = "mir";
      b.addEventListener("click", () => { sessionStorage.setItem("mirweb.labsel", "fabric-mir/mir"); ctx.go("lab"); });
      return;
    }
    if (changed) {
      sub.textContent = `${fabric.stem} on mir: SONiC's SAI calls, and what the semantic adaptor turned each into in VPP.`;
      await renderTabs();
      pollLog(); await pollTables(); loadFib();
    }
  }
  const onResize = () => highlight();
  window.addEventListener("resize", onResize);
  bus.addEventListener("lab", onLab);
  onLab();

  return {
    unmount() {
      alive = false;
      clearTimeout(logT); clearTimeout(tabT);
      window.removeEventListener("resize", onResize);
      bus.removeEventListener("lab", onLab);
    },
  };
}
