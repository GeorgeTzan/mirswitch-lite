// The Fabric room: the topology as a living map.
// - Particles stream along each link in each direction; how many per second leave an end is
//   proportional to that direction's measured packets/s (/api/links, portstat RX_OK/TX_OK
//   deltas). One scale for all links ("1 dot = N packets", in the legend); speed is constant,
//   so only density carries data. No rates (counters not polled, first read, lab down): no dots.
// - Swipe across a switch-switch cable (or use its card) to cut it: POST /api/faults/link runs
//   `config interface shutdown`; the cable snaps when the port's oper change is measured, and a
//   stopwatch stamps each measured event (port, BFD, BGP) as /ws/faults/{job} reports it.
//   Click the broken ends to splice it back (`config interface startup`).
// - Click a switch to open its console.
import { crossing, fmtMs, fmtRate, layout, nice125 } from "../topo.js";

const SPEED = 150;            // px per second, the same on every link
const MAX_DOTS_S = 260;       // the scale keeps the whole map under this many dots per second
const MAX_DOTS_LINK_S = 42;   // ... and the busiest direction of a link under this
const LANE = 3.4;             // px between the two directions of a link
const GAP = 44;               // px between the ends of a cut cable
const SPARKLINE_MS = 60000;

export function mount(root, ctx) {
  const { store, bus, NS, COLORS, api, toast, tick } = ctx;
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

  // --- DOM ------------------------------------------------------------------------------
  const wrap = h("div", "fabric", root);
  const svg = s("svg", { class: "map", role: "img", "aria-label": "Fabric topology" }, wrap);
  const gWires = s("g", {}, svg), gLabels = s("g", {}, svg), gNodes = s("g", {}, svg), gHandles = s("g", {}, svg);
  const canvas = h("canvas", "flow", wrap);
  const g2 = canvas.getContext("2d");
  const head = h("div", "room-head", wrap);
  const title = h("h2", "", head, "Fabric");
  const sub = h("p", "", head, "");
  const legend = h("div", "legend panel", wrap);
  const hint = h("div", "hint", wrap);
  hint.innerHTML = "swipe across a cable to <b>cut</b> it · click the broken ends to <b>splice</b><br>click a switch for its console · <kbd>Ctrl</kbd> <kbd>K</kbd> for everything";
  const card = h("div", "hovercard panel hidden", wrap);
  const empty = h("div", "empty hidden", wrap);
  const watchEl = h("section", "stopwatch panel hidden", wrap);
  watchEl.setAttribute("aria-label", "Cut timeline");

  // --- state ----------------------------------------------------------------------------
  let W = 0, H = 0, Z = 1, dpr = 1;
  let geo = null;            // layout()
  let shown = null;          // "stem/platform" or "blueprint:stem"
  const V = new Map();       // link key -> view state
  let particles = [];
  let sparks = [];
  let blade = [];            // pointer trail [{x, y, t}]
  let swipe = null;          // {points, cut: bool, start}
  let scaleN = 1;
  let alive = true;
  let raf = 0, last = 0;
  let dirty = true;
  let cardKey = null, cardPinned = false, hideTimer = 0;
  const reduced = () => ctx.reducedMotion();
  const plat = () => store.fabric?.platform;
  const platColor = () => COLORS[plat()] || COLORS.accent;

  // --- layout and SVG -------------------------------------------------------------------
  function currentTopo() {
    const stem = store.fabric ? store.fabric.stem : store.blueprint;
    const t = store.topo.get(stem);
    if (!t) ctx.topology(stem).then(() => { if (alive) rebuild(); }, () => {});
    return t;
  }

  function rebuild() {
    const t = currentTopo();
    const r = wrap.getBoundingClientRect();
    // the map is drawn in logical px (W x H) and zoomed by Z on big screens (projector, 1080p)
    const PW = Math.max(320, r.width), PH = Math.max(240, r.height);
    Z = Math.min(1.6, Math.max(1, Math.min(PW / 1150, PH / 600)));
    W = PW / Z; H = PH / Z;
    dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(PW * dpr); canvas.height = Math.round(PH * dpr);
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    for (const g of [gWires, gLabels, gNodes, gHandles]) g.replaceChildren();
    particles = []; sparks = [];
    if (!cardPinned) hideCard(); // its cable is redrawn: no pointerleave will come
    if (!t) { geo = null; return; }
    const platform = store.fabric ? store.fabric.platform : t.platforms[0];
    shown = store.fabric ? `${store.fabric.stem}/${store.fabric.platform}` : `blueprint:${t.name}`;
    // the open stopwatch takes the top right: the map moves over rather than hide under it
    const right = watchEl.classList.contains("hidden") ? 36 : Math.min(W * 0.45, (watchEl.offsetWidth + 28) / Z);
    geo = layout(t, platform, W, H, { top: H < 640 ? 92 : 112, bottom: H < 640 ? 104 : 124, left: 36, right });
    const keep = new Map(V);
    V.clear();
    for (const l of geo.links) {
      const old = keep.get(l.key);
      const v = { l, data: null, acc: [Math.random(), Math.random()], gap: old?.gap ?? 0, gapV: 0,
                  cut: old?.cut ?? null, frac: old?.frac ?? 0.5, switchLink: isSwitch(l.a) && isSwitch(l.b) };
      v.wire = s("path", { class: "wire", d: `M${l.x1},${l.y1}L${l.x2},${l.y2}` }, gWires);
      v.stubA = s("path", { class: "stub", visibility: "hidden" }, gWires);
      v.stubB = s("path", { class: "stub", visibility: "hidden" }, gWires);
      v.pend = s("circle", { class: "pending", r: 9, visibility: "hidden" }, gHandles);
      v.hit = s("path", { class: "hit", d: `M${l.x1},${l.y1}L${l.x2},${l.y2}`, tabindex: 0, role: "button",
                          "aria-label": `cable ${l.a} ${l.pa} to ${l.b} ${l.pb}` }, gWires);
      v.splice = s("circle", { class: "splice", r: 11, tabindex: 0, role: "button", visibility: "hidden",
                               "aria-label": `splice ${l.a} ${l.pa} to ${l.b} ${l.pb}` }, gHandles);
      s("title", {}, v.splice).textContent = "splice: config interface startup";
      const mx = l.x1 + (l.x2 - l.x1) * 0.6, my = l.y1 + (l.y2 - l.y1) * 0.6; // off the crossing of the diagonals
      const nx = -(l.y2 - l.y1) / l.len, ny = (l.x2 - l.x1) / l.len;
      const side = nx < 0 ? -1 : 1; // labels to the right of the cable
      v.label = s("text", { class: "rate", x: mx + side * nx * 12, y: my + side * ny * 12 + 4,
                            "text-anchor": side * nx >= 0 ? "start" : "end" }, gLabels);
      if (l.pa) s("text", { class: "port", x: l.x1 + (l.x2 - l.x1) * 0.12 + 5, y: l.y1 + (l.y2 - l.y1) * 0.12 }, gLabels).textContent = l.pa.replace("Ethernet", "E");
      if (l.pb) s("text", { class: "port", x: l.x2 - (l.x2 - l.x1) * 0.12 + 5, y: l.y2 - (l.y2 - l.y1) * 0.12 }, gLabels).textContent = l.pb.replace("Ethernet", "E");
      wireEvents(v);
      V.set(l.key, v);
    }
    for (const n of geo.nodes.values()) drawNode(n);
    applyData();
  }

  function isSwitch(name) {
    return geo?.nodes.get(name)?.kind === "switch";
  }

  function drawNode(n) {
    const g = s("g", { class: n.kind === "switch" ? "node" : "host", tabindex: 0, role: "button",
                       transform: `translate(${n.x},${n.y})` }, gNodes);
    n.g = g;
    if (n.kind === "switch") {
      g.setAttribute("aria-label", `switch ${n.name}: open its console`);
      s("rect", { class: "body", x: -n.w / 2, y: -n.h / 2, width: n.w, height: n.h, rx: 9 }, g);
      s("text", { class: "name", x: -n.w / 2 + 12, y: -n.h / 2 + 21 }, g).textContent = n.name;
      s("text", { class: "meta", x: -n.w / 2 + 12, y: -n.h / 2 + 36 }, g).textContent =
        `${n.node.role} · AS${n.node.asn}`;
      n.leds = new Map();
      const ports = [];
      for (const l of geo.links) {
        if (l.a === n.name) ports.push([l.key, l.pa]);
        if (l.b === n.name) ports.push([l.key, l.pb]);
      }
      ports.forEach(([key, p], i) => {
        const c = s("circle", { class: "led", cx: -n.w / 2 + 15 + i * 11, cy: n.h / 2 - 11, r: 3.2, fill: COLORS.dim }, g);
        s("title", {}, c).textContent = p || "";
        n.leds.set(key, c);
      });
      if (n.node.hw_platform) {
        s("text", { class: "meta", x: n.w / 2 - 10, y: n.h / 2 - 7, "text-anchor": "end" }, g).textContent =
          n.node.hw_platform.replace(/^x86_64-|-r0$/g, "");
      }
      const open = () => {
        if (!store.fabric) { toast("Nothing is deployed: the console reaches the switches of a running lab.", "fault"); return; }
        ctx.openConsole(n.name);
      };
      g.addEventListener("click", open);
      g.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } });
    } else {
      g.setAttribute("aria-label", `host ${n.name}`);
      s("circle", { class: "body", r: n.r }, g);
      s("text", { class: "name", y: 4, "text-anchor": "middle" }, g).textContent = n.name;
      s("text", { class: "meta", y: n.r + 15, "text-anchor": "middle" }, g).textContent = n.node.ip || "";
      g.addEventListener("click", () => toast(`${n.name} is a host: the console reaches switches only (traffic: ping/iperf from the hosts).`));
    }
  }

  // --- data -> view ---------------------------------------------------------------------
  function applyData() {
    const f = store.fabric;
    const links = f ? store.links : null;
    const byKey = new Map((links || []).map((l) => [ctx.linkKey(l), l]));
    let maxDir = 0, total = 0;
    for (const v of V.values()) {
      v.data = byKey.get(v.l.key) || null;
      const d = v.data;
      if (d && d.oper === "up") for (const r of [d.ab, d.ba]) if (r !== null) { maxDir = Math.max(maxDir, r); total += r; }
      // once the poll agrees with the measured cut/splice, the poll carries the state; a poll
      // that still disagrees well after the window (someone else acted) wins too
      if (d && v.cut && !d.error && (v.cut.state === "snapped" || v.cut.state === "spliced")) {
        const agrees = d.oper === (v.cut.state === "snapped" ? "down" : "up");
        const stale = !v.cut.inflight && Date.now() - (v.cut.endedAt || 0) > 6000;
        if (agrees || stale) v.cut = null;
      }
    }
    scaleN = nice125(Math.max(1, total / MAX_DOTS_S, maxDir / MAX_DOTS_LINK_S));
    for (const v of V.values()) styleLink(v);
    for (const n of geo ? geo.nodes.values() : []) {
      if (n.kind !== "switch") continue;
      const st = f?.switches?.[n.name];
      n.g.classList.toggle("blueprint", !f);
      n.g.classList.toggle("down", !!f && st === "down");
      for (const [key, c] of n.leds) {
        const d = V.get(key)?.data;
        c.setAttribute("fill", !d ? COLORS.dim : d.oper === "up" ? platColor() : COLORS.fault);
      }
    }
    for (const n of geo ? geo.nodes.values() : []) if (n.kind === "host") n.g.classList.toggle("blueprint", !f);
    renderHead();
    renderLegend();
    if (cardKey) renderCard();
    dirty = true;
  }

  function broken(v) {
    if (!v.switchLink) return false;
    if (v.cut?.state === "snapped") return true;
    if (v.cut?.state === "spliced") return false;
    return v.data?.oper === "down" && !v.data.error;
  }

  function styleLink(v) {
    const d = v.data;
    let cls = "wire";
    if (!store.fabric) cls += " blueprint";
    else if (!d || d.error) cls += " unknown";
    else cls += d.oper === "up" ? " up" : " down";
    if (d && (d.ab > 0 || d.ba > 0) && d.oper === "up") cls += " hot";
    v.wire.setAttribute("class", cls);
    const pend = v.cut?.state === "pending";
    const cp = point(v, v.frac);
    v.pend.setAttribute("cx", cp[0]); v.pend.setAttribute("cy", cp[1]);
    v.pend.setAttribute("visibility", pend ? "visible" : "hidden");
    const showSplice = store.fabric && broken(v) && !pend;
    v.splice.setAttribute("cx", cp[0]); v.splice.setAttribute("cy", cp[1]);
    v.splice.setAttribute("visibility", showSplice ? "visible" : "hidden");
    if (reduced()) v.gap = broken(v) ? GAP : 0;
    drawStubs(v);
    let txt = "";
    if (d && !d.error && d.oper === "up") {
      if (d.ab === null && d.ba === null) txt = store.linksAt && d.rx_pps === null && anyRates() ? "…" : "";
      else txt = `${fmtRate(d.ab, "")}↓ ${fmtRate(d.ba, "")}↑ pps`.replace(/ +↓/, "↓").replace(/ +↑/, "↑");
    }
    if (d && d.oper === "down" && v.switchLink) txt = "cut";
    v.label.textContent = txt;
    v.label.setAttribute("class", `rate${d && (d.ab > 0 || d.ba > 0) ? " hot" : ""}`);
  }

  function anyRates() {
    return (store.links || []).some((l) => l.ab !== null || l.ba !== null);
  }

  function point(v, f) {
    return [v.l.x1 + (v.l.x2 - v.l.x1) * f, v.l.y1 + (v.l.y2 - v.l.y1) * f];
  }

  function drawStubs(v) {
    const show = v.gap > 0.5;
    v.wire.setAttribute("visibility", show ? "hidden" : "visible");
    v.stubA.setAttribute("visibility", show ? "visible" : "hidden");
    v.stubB.setAttribute("visibility", show ? "visible" : "hidden");
    if (!show) return;
    const g = Math.max(0, v.gap) / v.l.len / 2;
    const a = point(v, Math.max(0, v.frac - g)), b = point(v, Math.min(1, v.frac + g));
    v.stubA.setAttribute("d", `M${v.l.x1},${v.l.y1}L${a[0]},${a[1]}`);
    v.stubB.setAttribute("d", `M${b[0]},${b[1]}L${v.l.x2},${v.l.y2}`);
  }

  function renderHead() {
    hint.classList.toggle("hidden", !store.fabric); // nothing to cut or open without a lab
    const f = store.fabric;
    if (f) {
      title.textContent = `Fabric · ${f.stem} on ${f.platform}`;
      sub.textContent = f.state === "up" ? "Live: every dot is measured traffic." : `Partly up: ${Object.entries(f.switches || {}).filter(([, s]) => s !== "up").map(([n]) => n).join(", ")} not running.`;
      empty.classList.add("hidden");
    } else {
      title.textContent = "Fabric";
      sub.textContent = `Blueprint of ${store.blueprint}: drawn from the topology file, no live state.`;
      empty.classList.remove("hidden");
      empty.replaceChildren();
      const c = h("div", "card panel", empty);
      h("h3", "", c, store.labError ? "Lab status unreadable" : "Lab not running");
      h("p", "", c, store.labError ? store.labError
        : "No fabric is deployed, so nothing moves: there is no traffic to show and no cable to cut. Deploy one from the Lab room.");
      const b = h("button", "btn primary", c, "Open the Lab room");
      b.type = "button";
      b.addEventListener("click", () => ctx.go("lab"));
      empty.style.pointerEvents = "none";
      c.style.pointerEvents = "auto";
    }
  }

  function renderLegend() {
    legend.replaceChildren();
    const f = store.fabric;
    const row = (cls) => h("div", `row ${cls || ""}`, legend);
    if (!f) {
      h("span", "", row(), "blueprint: dashed = from the topology file only");
      return;
    }
    legend.dataset.platform = f.platform;
    const r1 = row();
    const sw = h("span", "swatch", r1);
    for (let i = 0; i < 4; i++) { const d = h("i", "", sw); d.style.left = `${i * 7}px`; }
    const t = h("span", "", r1);
    t.append("1 dot ≈ ");
    h("b", "", t, `${scaleN} packet${scaleN === 1 ? "" : "s"}`);
    t.append(" · density ∝ measured pps");
    h("span", "note", row(), "per direction, from portstat RX_OK/TX_OK over the 2 s poll; speed carries no data");
    const r3 = row();
    if (store.linksError) { r3.classList.add("warn"); r3.textContent = `links unreadable: ${store.linksError}`; }
    else if (!store.links) r3.textContent = "reading the switches…";
    else if (store.links.every((l) => l.rx_pps === null && l.tx_pps === null)) {
      r3.classList.add("warn");
      r3.textContent = rateReads < 4 ? "measuring: rates need two reads of the counters"
        : "port counters not polled on this lab: no rates, so no dots. A deploy/reset from the Lab room turns them on.";
    } else {
      const age = (Date.now() - store.linksAt) / 1000;
      r3.className = "row note";
      r3.textContent = `updated ${age.toFixed(0)} s ago · ${store.links.filter((l) => l.oper === "up").length}/${store.links.length} links up`;
    }
  }
  let rateReads = 0;

  // --- hover card -----------------------------------------------------------------------
  function wireEvents(v) {
    v.hit.addEventListener("pointerenter", (e) => { if (!swipe?.moved) showCard(v.l.key, e.clientX, e.clientY, false); });
    v.hit.addEventListener("pointerleave", () => scheduleHide());
    v.hit.addEventListener("focus", () => { const [x, y] = point(v, 0.5).map((q) => q * Z); showCard(v.l.key, x + wrap.getBoundingClientRect().left, y + wrap.getBoundingClientRect().top, true); });
    v.hit.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); cardPinned = true; card.querySelector("button")?.focus(); }
      if (e.key === "Escape") hideCard();
    });
    v.splice.addEventListener("click", (e) => { e.stopPropagation(); doCut(v.l.key, "up"); });
    v.splice.addEventListener("pointerdown", (e) => e.stopPropagation());
    v.splice.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); doCut(v.l.key, "up"); } });
  }
  card.addEventListener("pointerenter", () => clearTimeout(hideTimer));
  card.addEventListener("pointerleave", () => { if (!cardPinned) scheduleHide(); });
  card.addEventListener("keydown", (e) => { if (e.key === "Escape") { const v = V.get(cardKey); hideCard(); v?.hit.focus(); } });

  function showCard(key, cx, cy, pinned) {
    clearTimeout(hideTimer);
    cardKey = key;
    cardPinned = pinned;
    renderCard();
    card.classList.remove("hidden");
    const r = wrap.getBoundingClientRect();
    const x = Math.min(Math.max(8, cx - r.left + 16), r.width - card.offsetWidth - 8);
    const y = Math.min(Math.max(8, cy - r.top + 16), r.height - card.offsetHeight - 40);
    card.style.left = `${x}px`; card.style.top = `${y}px`;
  }
  function scheduleHide() {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => { if (!cardPinned) hideCard(); }, 280);
  }
  function hideCard() { card.classList.add("hidden"); cardKey = null; cardPinned = false; }

  function renderCard() {
    const v = V.get(cardKey);
    if (!v) { hideCard(); return; }
    const l = v.l, d = v.data;
    card.replaceChildren();
    card.dataset.platform = plat() || "";
    h("h4", "", card, `${l.a} ${l.pa || ""} ↔ ${l.b} ${l.pb || ""}`);
    const st = h("div", "", card);
    if (!store.fabric) st.textContent = "not deployed";
    else if (!d) st.textContent = "no reading yet";
    else if (d.error) { st.className = "state-down"; st.textContent = d.error; }
    else {
      h("span", "k", st, "oper ");
      h("span", d.oper === "up" ? "state-up" : "state-down", st, d.oper); // up in the platform colour: green is for verified matches only
      if (l.subnet) h("span", "k", st, `  ·  ${l.subnet}`);
    }
    const g = h("div", "dir", card);
    for (const [from, to, pps, bps] of [[l.a, l.b, d?.ab, d?.abBps], [l.b, l.a, d?.ba, d?.baBps]]) {
      h("span", "", g, `${from} → ${to}`);
      h("span", "", g, fmtRate(pps ?? null, "pps"));
      h("span", "", g, fmtRate(bps ?? null, "bit/s"));
    }
    const cv = h("canvas", "", card);
    drawSpark(cv, store.history.get(l.key) || []);
    h("div", "k", card, d && d.rx_pps === null && d.tx_pps === null && d.oper === "up"
      ? "no packet rate: counters not polled or first read" : "last 60 s · solid a→b, dashed b→a");
    const acts = h("div", "actions", card);
    if (store.fabric && v.switchLink) {
      if (!broken(v) && v.cut?.state !== "pending") {
        const b = h("button", "btn danger", acts, "✂ cut cable");
        b.type = "button";
        b.title = `config interface shutdown ${l.pa} on ${l.a}`;
        b.addEventListener("click", () => { doCut(l.key, "down"); hideCard(); });
      } else if (broken(v)) {
        const b = h("button", "btn", acts, "splice");
        b.type = "button";
        b.addEventListener("click", () => { doCut(l.key, "up"); hideCard(); });
      }
    }
    if (store.fabric) {
      for (const n of [l.a, l.b]) {
        if (!isSwitch(n)) continue;
        const b = h("button", "btn", acts, `${n} console`);
        b.type = "button";
        b.addEventListener("click", () => { ctx.openConsole(n); hideCard(); });
      }
    }
    if (!v.switchLink) h("div", "k", card, "host cable: only switch-switch cables can be cut");
  }

  function drawSpark(cv, hist) {
    const w = 272, ht = 54;
    cv.width = w * dpr; cv.height = ht * dpr;
    const c = cv.getContext("2d");
    c.scale(dpr, dpr);
    const now = Date.now();
    const vals = hist.flatMap((p) => [p.ab, p.ba]).filter((x) => x !== null && x !== undefined);
    const max = Math.max(1, ...vals);
    c.strokeStyle = "rgba(42,61,96,.6)";
    c.beginPath(); c.moveTo(0, ht - 0.5); c.lineTo(w, ht - 0.5); c.stroke();
    c.fillStyle = COLORS.dim; c.font = "10px ui-monospace, monospace";
    c.fillText(fmtRate(max, "pps"), 2, 10);
    if (!vals.length) { c.fillText("no rate samples yet", 2, ht - 8); return; }
    for (const [k, dash, col] of [["ab", [], platColor()], ["ba", [4, 3], "#d3e2ff"]]) {
      c.setLineDash(dash); c.strokeStyle = col; c.lineWidth = 1.5;
      c.beginPath();
      let pen = false;
      for (const p of hist) {
        const x = w - ((now - p.t) / SPARKLINE_MS) * w;
        if (p[k] === null || p[k] === undefined) { pen = false; continue; }
        const y = ht - 3 - (p[k] / max) * (ht - 16);
        if (pen) c.lineTo(x, y); else c.moveTo(x, y);
        pen = true;
      }
      c.stroke();
    }
    c.setLineDash([]);
  }

  // --- swipe to cut ---------------------------------------------------------------------
  const local = (e) => { const r = svg.getBoundingClientRect(); return [(e.clientX - r.left) / Z, (e.clientY - r.top) / Z]; };
  svg.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || e.target.closest?.(".node, .host, .splice")) return;
    const [x, y] = local(e);
    swipe = { points: [[x, y]], moved: false, cut: false, onHit: e.target.classList?.contains("hit") ? e.target : null };
    blade = [{ x, y, t: performance.now() }];
    svg.setPointerCapture(e.pointerId);
  });
  svg.addEventListener("pointermove", (e) => {
    if (!swipe) return;
    const [x, y] = local(e);
    const p0 = swipe.points[swipe.points.length - 1];
    if (Math.hypot(x - swipe.points[0][0], y - swipe.points[0][1]) > 6) { swipe.moved = true; if (!cardPinned) hideCard(); }
    swipe.points.push([x, y]);
    blade.push({ x, y, t: performance.now() });
    dirty = true;
    if (swipe.cut || !store.fabric) return;
    for (const v of V.values()) {
      const u = crossing(p0, [x, y], [v.l.x1, v.l.y1], [v.l.x2, v.l.y2]);
      if (u === null || u < 0.08 || u > 0.92) continue;
      if (!v.switchLink) { if (!swipe.hostWarned) { toast("That is a host cable: only switch-switch cables can be cut."); swipe.hostWarned = true; } continue; }
      if (broken(v) || v.cut?.state === "pending" || v.data?.oper !== "up") continue;
      swipe.cut = true;
      v.frac = u;
      doCut(v.l.key, "down");
      break;
    }
  });
  const endSwipe = () => {
    if (swipe && !swipe.moved && swipe.onHit) {
      const v = [...V.values()].find((x) => x.hit === swipe.onHit);
      if (v) { const [x, y] = swipe.points[0]; const r = svg.getBoundingClientRect(); showCard(v.l.key, x * Z + r.left, y * Z + r.top, true); }
    } else if (swipe && !swipe.moved && !cardPinned) hideCard();
    else if (swipe && !swipe.moved && cardPinned) hideCard();
    swipe = null;
  };
  svg.addEventListener("pointerup", endSwipe);
  svg.addEventListener("pointercancel", endSwipe);

  // --- cut / splice ---------------------------------------------------------------------
  async function doCut(key, action) {
    const v = V.get(key);
    const f = store.fabric;
    if (!v || !f) return;
    if (watch.running) { toast("A cut is still being timed (15 s window); one at a time.", "fault"); return; }
    let sw = v.l.a, port = v.l.pa;
    const rec = store.cuts.get(key);
    if (action === "up" && rec) { sw = rec.switch; port = rec.port; }
    const prev = v.cut;
    v.cut = { state: "pending", action, inflight: true };
    styleLink(v); dirty = true;
    let r;
    try {
      r = await api("/api/faults/link", { method: "POST", body: { topo: f.stem, platform: f.platform, switch: sw, port, action }, ok409: true });
    } catch (e) {
      v.cut = prev; styleLink(v);
      toast(`${action === "down" ? "cut" : "splice"} refused: ${e.message}`, "fault");
      return;
    }
    if (r.status === 409) {
      v.cut = prev; styleLink(v);
      toast(ctx.busyText(r.data, "another cable cut"), "fault");
      return;
    }
    if (action === "down") store.cuts.set(key, { switch: sw, port });
    tick(`${action === "down" ? "cut" : "splice"} ${v.l.a} ${v.l.pa} ↔ ${v.l.b} ${v.l.pb}: config interface ${action === "down" ? "shutdown" : "startup"} ${port} on ${sw}`, "job");
    watch.start(r.data.job, v, action, sw, port);
  }

  /** A measured port change on the cut link: the cable snaps (down) or joins (up). */
  function portMeasured(v, to, action) {
    if (!v.cut || v.cut.measured) return;
    if (action === "down" && to === "down") {
      v.cut = { state: "snapped", action, inflight: true, measured: true };
      if (!reduced()) burst(point(v, v.frac));
    } else if (action === "up" && to === "up") {
      v.cut = { state: "spliced", action, inflight: true, measured: true };
      store.cuts.delete(v.l.key);
    } else return;
    styleLink(v); dirty = true;
  }

  function burst([x, y]) {
    for (let i = 0; i < 26; i++) {
      const a = Math.random() * Math.PI * 2, sp = 40 + Math.random() * 160;
      sparks.push({ x, y, vx: Math.cos(a) * sp, vy: Math.sin(a) * sp, life: 0.5 + Math.random() * 0.5, age: 0 });
    }
  }

  // --- stopwatch ------------------------------------------------------------------------
  const watch = {
    running: false, ws: null, events: [], t0: 0, done: null, key: null, action: null,
    get v() { return this.key ? V.get(this.key) : null; }, // by key: a relayout replaces the view objects
    timer: 0,
    start(job, v, action, sw, port) {
      this.close(true);
      this.running = true; this.events = []; this.done = null; this.key = v.l.key; this.action = action;
      this.t0 = performance.now();
      this.label = `${action === "down" ? "cut" : "splice"} ${v.l.a} ${v.l.pa} ↔ ${v.l.b} ${v.l.pb} · config interface ${action === "down" ? "shutdown" : "startup"} ${port} on ${sw}`;
      this.render(true);
      const ws = new WebSocket(ctx.wsURL(`/ws/faults/${encodeURIComponent(job)}`));
      this.ws = ws;
      ws.addEventListener("message", (e) => {
        let m; try { m = JSON.parse(e.data); } catch { return; }
        if (m.event) this.event(m.event);
        else if (m.done) this.finish(m.done);
        else if (m.error) this.finish({ state: "failed", errors: [m.error] });
      });
      // the stream dropped before the end: read the whole timeline over HTTP instead
      ws.addEventListener("close", () => { if (this.running && this.ws === ws) this.fallback(job); });
      this.timer = setInterval(() => this.tickClock(), reduced() ? 1000 : 47);
    },
    event(e) {
      this.events.push(e);
      if (e.what === "port" && e.switch && this.v) portMeasured(this.v, e.to, this.action);
      if (["port", "bgp", "bfd"].includes(e.what)) {
        tick(`+${fmtMs(e.t_ms)} ${e.switch} ${e.what === "port" ? "port" : e.what.toUpperCase()} ${e.from} → ${e.to}`, isDown(e) ? "fault" : "ok");
      }
      this.render(false);
    },
    async fallback(job) {
      this.ws = null;
      while (this.running && alive) {
        let t;
        try { t = (await api(`/api/faults/${encodeURIComponent(job)}`)).data; } catch (e) {
          this.finish({ state: "failed", errors: [`timeline unreadable: ${e.message}`] });
          return;
        }
        const id = (e) => `${e.what}|${e.switch}|${e.t_ms}|${e.to}`;
        const seen = new Set(this.events.map(id));
        for (const e of t.events) if (!seen.has(id(e))) this.event(e);
        if (t.state !== "running") { const { events, ...done } = t; this.finish(done); return; }
        await new Promise((r) => setTimeout(r, 250));
      }
    },
    finish(done) {
      this.running = false;
      this.done = done;
      clearInterval(this.timer);
      if (this.v && this.v.cut) {
        this.v.cut.inflight = false;
        this.v.cut.endedAt = Date.now();
        if (!this.v.cut.measured) {
          this.v.cut = null;
          toast(`no port change measured within ${done.window_s || 15} s; the map follows the next poll`, "fault");
        }
        styleLink(this.v);
      }
      this.render(false);
      applyData();
    },
    close(silent) {
      if (this.ws) { const w = this.ws; this.ws = null; try { w.close(); } catch { /* closed */ } }
      clearInterval(this.timer);
      if (!silent) { watchEl.classList.add("hidden"); rebuild(); }
    },
    elapsed() {
      if (this.done) {
        const last = this.events.reduce((m, e) => Math.max(m, e.t_ms), 0);
        return Math.max(last, (this.done.window_s || 15) * 1000);
      }
      return performance.now() - this.t0;
    },
    tickClock() {
      if (!this.clockEl) return;
      const ms = this.elapsed();
      this.clockEl.firstChild.textContent = `+${(ms / 1000).toFixed(3)}`;
      if (!reduced()) this.drawAxis();
    },
    render(fresh) {
      const wasHidden = watchEl.classList.contains("hidden");
      watchEl.classList.remove("hidden");
      watchEl.dataset.platform = plat() || "";
      if (fresh || !this.clockEl) {
        watchEl.replaceChildren();
        const hd = h("header", "", watchEl);
        this.clockEl = h("div", "clock", hd);
        this.clockEl.append("+0.000", h("small", "", null, " s"));
        this.whatEl = h("div", "what", hd, "");
        const x = h("button", "close", hd, "×");
        x.type = "button"; x.title = "close the timeline";
        x.setAttribute("aria-label", "close the timeline");
        x.addEventListener("click", () => this.close(false));
        this.axis = h("canvas", "", watchEl);
        this.list = h("ol", "", watchEl);
        this.foot = h("div", "foot", watchEl);
      }
      this.whatEl.textContent = this.label;
      this.list.replaceChildren(...[...this.events].sort((a, b) => a.t_ms - b.t_ms).map((e) => {
        const li = h("li", `${e.what} ${isDown(e) ? "down" : isUp(e) ? "up" : ""}`);
        h("span", "t", li, `+${fmtMs(e.t_ms)}`);
        h("span", "sw", li, e.switch || "");
        h("span", "ev", li, describe(e));
        return li;
      }));
      this.list.scrollTop = this.list.scrollHeight;
      const ft = [];
      if (this.done) {
        const pp = this.done.poll_period_ms || {};
        const per = Object.entries(pp).map(([k, v]) => `${k} ${fmtMs(v)}`).join(", ");
        ft.push(`${this.done.state === "done" ? "window closed" : this.done.state}: ${this.done.window_s || 15} s polled${per ? ` · sample period ${per}` : ""}`);
        if (this.done.bfd === false) ft.push("BFD not enabled in this topology (not polled)");
        for (const er of this.done.errors || []) ft.push(er);
      } else ft.push("listening: port oper, BGP and BFD state polled on both ends (≈100 ms)…");
      ft.push("each time is when a poll saw the change: at most one sample period (gap) late");
      this.foot.textContent = ft.join(" · ");
      this.tickClock();
      this.drawAxis();
      if (wasHidden) rebuild();
    },
    drawAxis() {
      const cv = this.axis;
      if (!cv) return;
      const w = cv.clientWidth || 520, ht = 66;
      if (cv.width !== Math.round(w * dpr)) { cv.width = Math.round(w * dpr); cv.height = Math.round(ht * dpr); }
      const c = cv.getContext("2d");
      c.setTransform(dpr, 0, 0, dpr, 0, 0);
      c.clearRect(0, 0, w, ht);
      // log time axis: 1 ms .. 20 s; t = 0 (the command) at the left edge
      const L0 = 18, R = w - 8, lo = 0, hi = Math.log10(20000);
      const X = (ms) => (ms <= 1 ? L0 : L0 + ((Math.log10(ms) - lo) / (hi - lo)) * (R - L0));
      const base = 36;
      c.strokeStyle = "rgba(111,227,255,.25)"; c.lineWidth = 1;
      c.beginPath(); c.moveTo(4, base); c.lineTo(R, base); c.stroke();
      c.fillStyle = COLORS.dim; c.font = "10px ui-monospace, monospace"; c.textAlign = "center";
      for (const [ms, lbl] of [[1, "1ms"], [10, "10ms"], [100, "100ms"], [1000, "1s"], [10000, "10s"]]) {
        c.fillRect(X(ms), base - 3, 1, 6);
        c.fillText(lbl, X(ms), base + 16);
      }
      c.fillStyle = COLORS.accent; c.fillText("0", 6, base + 16);
      // sweep: the local elapsed clock (real time since the request), behind the stamps
      const el = this.elapsed();
      const gx = X(el);
      const grad = c.createLinearGradient(L0, 0, gx, 0);
      grad.addColorStop(0, "rgba(111,227,255,0)"); grad.addColorStop(1, "rgba(111,227,255,.35)");
      c.fillStyle = grad; c.fillRect(L0, base - 2, Math.max(0, gx - L0), 4);
      // stamps: measured events
      const evs = [...this.events].sort((a, b) => a.t_ms - b.t_ms);
      const lanes = [-1e9, -1e9]; // right edge of the last label in each lane: labels never overlap
      for (const e of evs) {
        const x = e.what === "command" ? 6 : X(e.t_ms);
        const col = e.what === "command" || e.what === "returned" ? COLORS.accent : isDown(e) ? COLORS.fault : isUp(e) ? platColor() : COLORS.warn;
        c.strokeStyle = col; c.fillStyle = col;
        c.beginPath(); c.moveTo(x, base - 12); c.lineTo(x, base + 4); c.stroke();
        c.beginPath(); c.arc(x, base - 14, 3, 0, Math.PI * 2); c.fill();
        if (e.what === "command") continue;
        const txt = `${e.what === "returned" ? "rc" : e.what} ${e.switch?.replace(/(spine|leaf)/, (m) => m[0]) || ""}`;
        const tw = c.measureText(txt).width;
        const right = x > w - tw - 10;
        const x0 = right ? x - 4 - tw : x + 4;
        const k = lanes.findIndex((edge) => x0 > edge + 6);
        if (k < 0) continue; // crowded: the list below has every event
        c.textAlign = "left";
        c.fillText(txt, x0, 10 + k * 11);
        lanes[k] = x0 + tw;
      }
    },
  };

  function isDown(e) { return ["down", "Idle", "Active", "Connect", "OpenSent", "OpenConfirm", "Clearing", "Deleted"].includes(e.to); }
  function isUp(e) { return ["up", "Established"].includes(e.to); }
  function describe(e) {
    if (e.what === "command") return `sent: ${e.detail}`;
    if (e.what === "returned") return `command returned rc ${e.rc}${e.detail ? `: ${e.detail}` : ""}`;
    const name = e.what === "port" ? "port oper" : e.what === "bgp" ? "BGP" : "BFD";
    return `${name} ${e.from} → ${e.to}${e.sample_gap_ms ? `  (±${fmtMs(e.sample_gap_ms)})` : ""}`;
  }

  // --- animation ------------------------------------------------------------------------
  function frame(ts) {
    if (!alive) return;
    raf = requestAnimationFrame(frame);
    const dt = Math.min(0.25, (ts - (last || ts)) / 1000); // time-true down to 4 fps
    last = ts;
    if (document.hidden) return;
    const moving = !reduced();
    if (moving) step(dt); else if (!dirty) return;
    draw(moving);
    dirty = false;
  }

  function step(dt) {
    for (const v of V.values()) {
      // the cable's gap follows a spring toward its measured state
      const target = broken(v) ? GAP : 0;
      if (Math.abs(target - v.gap) > 0.05 || Math.abs(v.gapV) > 0.05) {
        const n = Math.ceil(dt / 0.005); // small steps: stable at any frame rate
        for (let k = 0; k < n; k++) {
          const a = 340 * (target - v.gap) - 17 * v.gapV;
          v.gapV += a * (dt / n); v.gap += v.gapV * (dt / n);
          if (v.gap < 0) { v.gap = 0; v.gapV = 0; }
        }
        if (!Number.isFinite(v.gap)) { v.gap = target; v.gapV = 0; }
        drawStubs(v);
      }
      const d = v.data;
      if (!d || d.oper !== "up" || broken(v) || !store.fabric) continue;
      [d.ab, d.ba].forEach((r, i) => {
        if (r === null || r === undefined || r <= 0) return;
        v.acc[i] += (r / scaleN) * dt;
        while (v.acc[i] >= 1) {
          v.acc[i] -= 1;
          // left an end acc/(dots per s) seconds ago: placed where it would be by now
          particles.push({ v, dir: i, s: ((v.acc[i] / (r / scaleN)) * SPEED) / v.l.len });
        }
      });
    }
    const keep = [];
    for (const p of particles) {
      p.s += (SPEED * dt) / p.v.l.len;
      if (p.s >= 1 || !V.has(p.v.l.key) || V.get(p.v.l.key) !== p.v) continue;
      if (broken(p.v)) { // the cable is cut: what is in flight falls out of the gap
        const pos = p.dir === 0 ? p.s : 1 - p.s;
        const g = p.v.gap / p.v.l.len / 2;
        if ((p.dir === 0 && pos > p.v.frac - g) || (p.dir === 1 && pos < p.v.frac + g)) continue;
      }
      keep.push(p);
    }
    particles = keep.length > 4000 ? keep.slice(-4000) : keep;
    for (const sp of sparks) { sp.age += dt; sp.x += sp.vx * dt; sp.y += sp.vy * dt; sp.vx *= 0.94; sp.vy *= 0.94; }
    sparks = sparks.filter((sp) => sp.age < sp.life);
  }

  function lanePos(v, dir, s) {
    const l = v.l;
    const f = dir === 0 ? s : 1 - s;
    const nx = -(l.y2 - l.y1) / l.len, ny = (l.x2 - l.x1) / l.len;
    const off = dir === 0 ? LANE : -LANE;
    return [l.x1 + (l.x2 - l.x1) * f + nx * off, l.y1 + (l.y2 - l.y1) * f + ny * off];
  }

  function draw(moving) {
    g2.setTransform(dpr * Z, 0, 0, dpr * Z, 0, 0);
    g2.clearRect(0, 0, W, H);
    g2.globalCompositeOperation = "lighter";
    const col = platColor();
    if (moving) {
      for (const p of particles) {
        const [x, y] = lanePos(p.v, p.dir, p.s);
        const [tx, ty] = lanePos(p.v, p.dir, Math.max(0, p.s - 12 / p.v.l.len));
        g2.strokeStyle = col; g2.globalAlpha = 0.35; g2.lineWidth = 2;
        g2.beginPath(); g2.moveTo(tx, ty); g2.lineTo(x, y); g2.stroke();
        g2.globalAlpha = 0.22; g2.fillStyle = col;
        g2.beginPath(); g2.arc(x, y, 5, 0, Math.PI * 2); g2.fill();
        g2.globalAlpha = 1; g2.fillStyle = "#fff";
        g2.beginPath(); g2.arc(x, y, 1.7, 0, Math.PI * 2); g2.fill();
      }
    } else if (store.fabric) {
      // reduced motion: the same density, standing still
      for (const v of V.values()) {
        const d = v.data;
        if (!d || d.oper !== "up" || broken(v)) continue;
        [d.ab, d.ba].forEach((r, i) => {
          if (!(r > 0)) return;
          const n = Math.min(400, Math.floor(((r / scaleN) / SPEED) * v.l.len));
          for (let k = 0; k < n; k++) {
            const [x, y] = lanePos(v, i, (k + 0.5) / n);
            g2.fillStyle = col; g2.globalAlpha = 0.9;
            g2.beginPath(); g2.arc(x, y, 1.8, 0, Math.PI * 2); g2.fill();
          }
        });
      }
    }
    for (const sp of sparks) {
      const a = 1 - sp.age / sp.life;
      g2.globalAlpha = a; g2.fillStyle = sp.age < 0.12 ? "#fff" : COLORS.fault;
      g2.beginPath(); g2.arc(sp.x, sp.y, 1.6 + a, 0, Math.PI * 2); g2.fill();
    }
    // the blade: the pointer's last 260 ms
    const now = performance.now();
    blade = blade.filter((b) => now - b.t < 260);
    if (blade.length > 1) {
      g2.globalCompositeOperation = "source-over";
      for (let i = 1; i < blade.length; i++) {
        const a = 1 - (now - blade[i].t) / 260;
        g2.strokeStyle = swipe?.cut ? COLORS.fault : COLORS.accent;
        g2.globalAlpha = a * 0.9; g2.lineWidth = 1 + a * 3; g2.lineCap = "round";
        g2.beginPath(); g2.moveTo(blade[i - 1].x, blade[i - 1].y); g2.lineTo(blade[i].x, blade[i].y); g2.stroke();
      }
      dirty = true;
    }
    g2.globalAlpha = 1;
    g2.globalCompositeOperation = "source-over";
  }

  // --- wiring ---------------------------------------------------------------------------
  const onLinks = () => {
    if (store.links && store.links.some((l) => l.rx_pps !== null || l.tx_pps !== null)) rateReads = 4;
    else if (store.links) rateReads++;
    applyData();
  };
  const onFabric = () => { rateReads = 0; rebuild(); };
  const onLab = () => { if (store.fabric) applyData(); else if (!geo || !shown?.startsWith("blueprint:")) rebuild(); else renderHead(); };
  const onCutRequest = () => takePending();
  bus.addEventListener("links", onLinks);
  bus.addEventListener("fabric", onFabric);
  bus.addEventListener("lab", onLab);
  bus.addEventListener("cut-request", onCutRequest);
  const ro = new ResizeObserver(() => rebuild());
  ro.observe(wrap);
  const legendTimer = setInterval(() => { if (store.fabric) renderLegend(); }, 1000);
  const onKey = (e) => { if (e.key === "Escape" && cardKey) hideCard(); };
  document.addEventListener("keydown", onKey);

  function takePending() {
    const p = store.pendingCut;
    if (!p || !geo) return;
    store.pendingCut = null;
    if (V.has(p.key)) doCut(p.key, p.action);
  }

  rebuild();
  takePending();
  raf = requestAnimationFrame(frame);

  return {
    unmount() {
      alive = false;
      cancelAnimationFrame(raf);
      clearInterval(legendTimer);
      watch.close(true);
      ro.disconnect();
      document.removeEventListener("keydown", onKey);
      bus.removeEventListener("links", onLinks);
      bus.removeEventListener("fabric", onFabric);
      bus.removeEventListener("lab", onLab);
      bus.removeEventListener("cut-request", onCutRequest);
    },
  };
}
