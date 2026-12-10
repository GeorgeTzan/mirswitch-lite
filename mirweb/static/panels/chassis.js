// The Chassis room (mir only): a drawn 1U switch per mir switch, and the switch's own reaction.
// - Front: the platform's port cages (mirswitch.env.platforms via GET /api/hw/{sw}); a port's
//   LED follows its link's oper state (/api/links), cabled ports show the cable and its peer;
//   the EEPROM label carries the topology's hardware block (what mlab wrote into the EEPROM).
// - Rear: fan trays whose blades turn at the speed SONiC reports (`show platform fan`, Speed %),
//   LEDs in the colour it reports; PSUs likewise from `show platform psustatus`.
// - Inject a fan or PSU failure by dragging the tray down (or Enter): POST /api/hw sets its status
//   to fail, which the BSP reports. It is a failure, not a removal: hw-state has no presence bit,
//   so SONiC still says "Present". Drag it up (or Enter) to clear it (status ok). Drag the optic RX power (-40..+5 dBm), or let it
//   flicker; try a breakout (through the restricted console) and read SONiC's answer.
// - Beside it, refreshed every 2 s: show platform fan / psustatus / transceiver DOM and the last
//   20 syslog lines of thermalctld|psud|xcvrd|mirsw, as the switch prints them.
import { runLine, describe } from "./oneshot.js";

const POLL_MS = 2000;
const LINKS_MS = 4000;
const TURNS_PER_PCT = 1.6 / 100; // drawn blade turns per second per reported speed %
const EXTRA_MODES = ["1x100G", "2x100G", "1x200G", "4x50G", "2x50G", "4x25G"];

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
  h("h2", "", head, "Chassis");
  const sub = h("p", "", head, "A mir switch as hardware. Fail a fan or PSU, dim an optic, try a breakout: the switch's own tools report it.");
  const wrap = h("div", "chassis", root);
  wrap.dataset.platform = "mir";
  const tabs = h("div", "swtabs", wrap);
  tabs.setAttribute("role", "tablist");
  const left = h("div", "cleft", wrap);
  const right = h("div", "cright", wrap);

  const frontBox = h("section", "unit panel", left);
  const ftitle = h("header", "", frontBox);
  h("span", "side", ftitle, "front");
  const fname = h("span", "mono", ftitle, "");
  const front = s("svg", { viewBox: "0 0 1000 120", class: "front", role: "group", "aria-label": "Front panel" }, frontBox);
  const rearBox = h("section", "unit panel", left);
  const rtitle = h("header", "", rearBox);
  h("span", "side", rtitle, "rear");
  h("span", "note", rtitle, "drag a fan tray or PSU down to inject a failure (status fail; it stays present, nothing is removed) · drag it up (or Enter) to clear it");
  const rear = s("svg", { viewBox: "0 0 1000 120", class: "rear", role: "group", "aria-label": "Rear panel: fans and PSUs" }, rearBox);

  const ctl = h("section", "ctl panel", left);
  const optic = h("div", "optic", ctl);
  const brk = h("div", "brk", ctl);

  const boxes = {};
  for (const [k, title] of [["fan", "show platform fan"], ["psu", "show platform psustatus"], ["dom", "show interfaces transceiver eeprom --dom"], ["syslog", "syslog: thermalctld | psud | xcvrd | mirsw (last 20)"]]) {
    const b = h("section", `rbox panel ${k}`, right);
    const hd = h("header", "", b);
    h("span", "cmd mono", hd, title);
    const age = h("span", "age mono", hd, "");
    const pre = h("pre", "", b, "");
    boxes[k] = { b, pre, age, title: hd.firstChild, last: [] };
  }
  const veil = h("div", "empty hidden", root);

  // --- state ---------------------------------------------------------------------------------
  let fabric = null;        // {stem}
  let sw = sessionStorage.getItem("mirweb.chassis.sw") || null;
  let hw = null;            // GET /api/hw/{sw}
  let react = null;         // GET /api/hw/{sw}/reaction
  let links = null;         // /api/links for the mir fabric
  let port = null;          // selected front-panel index
  let alive = true, pollT = 0, linksT = 0, raf = 0;
  let fans = [];            // [{g, blades, angle, pct}]
  let armedBreakout = null;

  function mirFabric() {
    const d = (store.lab?.deployed || []).find((x) => x.platform === "mir" && x.state !== "down" && x.known !== false);
    return d ? { stem: d.topo } : null;
  }

  async function switches() {
    if (!fabric) return [];
    try { const t = await ctx.topology(fabric.stem); return t.nodes.filter((n) => n.kind === "switch").map((n) => n.name); }
    catch { return []; }
  }

  async function renderTabs() {
    const names = await switches();
    if (!names.includes(sw)) sw = names.includes("spine1") ? "spine1" : names[0] || null;
    tabs.replaceChildren(...names.map((n) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "swtab"; b.textContent = n;
      b.setAttribute("role", "tab");
      b.setAttribute("aria-selected", String(n === sw));
      b.addEventListener("click", () => { if (n !== sw) { sw = n; sessionStorage.setItem("mirweb.chassis.sw", n); hw = null; react = null; port = null; renderTabs(); refresh(); } });
      return b;
    }));
  }

  // --- data ------------------------------------------------------------------------------------
  async function refresh() {
    clearTimeout(pollT);
    if (!alive) return;
    pollT = setTimeout(refresh, POLL_MS);
    if (!fabric || !sw || document.hidden) return;
    const q = `topo=${encodeURIComponent(fabric.stem)}`;
    const mine = sw;
    try {
      const [a, b] = await Promise.all([
        api(`/api/hw/${encodeURIComponent(mine)}?${q}`),
        port === null ? Promise.resolve(null) : api(`/api/hw/${encodeURIComponent(mine)}/reaction?${q}&port=${encodeURIComponent(portName(port))}`),
      ]);
      if (mine !== sw) return;
      const first = !hw;
      hw = a.data;
      if (port === null) { port = firstCabled(); }
      if (first) drawAll();
      else update();
      if (b) { react = b.data; renderReaction(); }
      else refresh2();
    } catch (e) {
      sub.textContent = `not readable: ${e.message}`;
    }
  }
  function refresh2() { // first round: the port was just chosen
    clearTimeout(pollT);
    pollT = setTimeout(refresh, 50);
  }

  async function pollLinks() {
    clearTimeout(linksT);
    if (!alive) return;
    linksT = setTimeout(pollLinks, LINKS_MS);
    if (!fabric || document.hidden) return;
    try { links = (await api(`/api/links/${encodeURIComponent(fabric.stem)}/mir`)).data; update(); } catch { links = null; }
  }

  const portName = (i) => hw?.platform.ports[i]?.names[0];
  const firstCabled = () => { const p = hw.platform.ports.find((x) => x.link && x.link.peer && !x.link.peer.startsWith("h")) || hw.platform.ports.find((x) => x.link); return p ? p.index : 0; };
  function operOf(p) {
    if (!links || !p.link) return null;
    const names = new Set(p.names);
    const l = links.find((x) => (x.a === sw && names.has(x.a_port)) || (x.b === sw && names.has(x.b_port)));
    return l ? l.oper : null;
  }
  /** Rows of a SONiC tabulate table ("a  b  c" header, dashes, rows; columns 2+ spaces apart). */
  function table(text) {
    const lines = (text || "").split("\n").filter((l) => l.trim());
    const dash = lines.findIndex((l) => /^[-\s]+$/.test(l));
    if (dash < 1) return [];
    const cols = lines[dash - 1].trim().split(/\s{2,}/);
    return lines.slice(dash + 1).map((l) => {
      const v = l.trim().split(/\s{2,}/);
      return Object.fromEntries(cols.map((c, i) => [c, v[i]]));
    });
  }
  function reportedFans() {
    const out = [];
    for (const r of table(react?.fan?.stdout)) {
      const m = /Fan(\d+)/.exec(r.FAN || "");
      if (m) out[+m[1] - 1] = { pct: parseFloat(r.Speed), presence: r.Presence, status: r.Status, led: r.LED };
    }
    return out;
  }
  function reportedPsus() {
    const out = [];
    for (const r of table(react?.psu?.stdout)) {
      const m = /PSU (\d+)/.exec(r.PSU || "");
      if (m) out[+m[1] - 1] = { power: r["Power (W)"], status: r.Status, led: r.LED };
    }
    return out;
  }

  // --- drawing ---------------------------------------------------------------------------------
  function drawAll() {
    const P = hw.platform;
    fname.textContent = `${hw.switch} · ${P.product_name} · ${P.ports.length}×${P.ports[0].speed_g}G`;
    sub.textContent = `${hw.topo} on mir · ${P.name} · values below are what the switch reports`;
    // front
    front.replaceChildren();
    s("rect", { x: 2, y: 4, width: 996, height: 112, rx: 6, class: "chassisbody" }, front);
    s("rect", { x: 2, y: 4, width: 26, height: 112, rx: 4, class: "ear" }, front);
    s("rect", { x: 972, y: 4, width: 26, height: 112, rx: 4, class: "ear" }, front);
    for (const y of [26, 94]) for (const x of [15, 985]) s("circle", { cx: x, cy: y, r: 4, class: "screw" }, front);
    const n = P.ports.length, perRow = Math.ceil(n / 2);
    const x0 = 46, span = 690, cw = span / perRow;
    for (const p of P.ports) {
      const row = p.index % 2, col = Math.floor(p.index / 2);
      const x = x0 + col * cw, y = row ? 66 : 22;
      const g = s("g", { class: "cage", tabindex: 0, role: "button", "data-i": p.index, transform: `translate(${x} ${y})` }, front);
      g.setAttribute("aria-label", `port ${p.index} ${p.names.join(" ")}${p.link ? ` to ${p.link.peer}` : ""}`);
      s("rect", { x: 0, y: 8, width: cw - 6, height: 26, rx: 2, class: "hole" }, g);
      s("rect", { x: 3, y: 0, width: cw - 12, height: 4, rx: 1, class: "led" }, g);
      const t = s("text", { x: (cw - 6) / 2, y: row ? 48 : 46, "text-anchor": "middle", class: "pnum" }, g);
      t.textContent = p.index;
      if (p.link) {
        s("rect", { x: 3, y: 11, width: cw - 12, height: 20, rx: 2, class: "plug" }, g);
        const pl = s("text", { x: (cw - 6) / 2, y: 25, "text-anchor": "middle", class: "peer" }, g);
        pl.textContent = p.link.peer;
      }
      g.addEventListener("click", () => selectPort(p.index));
      g.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); selectPort(p.index); } });
    }
    // EEPROM label
    const lab = s("g", { transform: "translate(752 16)", class: "eeprom" }, front);
    s("rect", { width: 206, height: 88, rx: 3 }, lab);
    const lines = [[P.product_name, "t"], [`P/N ${P.hwsku}`, ""], [`S/N ${hw.hardware.serial}`, ""], [`MAC ${hw.hardware.base_mac}`, ""], [hw.hardware.platform, "s"]];
    lines.forEach(([txt, c], i) => { const t = s("text", { x: 9, y: 17 + i * 16, class: c }, lab); t.textContent = txt; });
    // rear
    rear.replaceChildren();
    s("rect", { x: 2, y: 4, width: 996, height: 112, rx: 6, class: "chassisbody" }, rear);
    fans = [];
    const fw = Math.min(110, 560 / P.n_fans);
    for (let i = 0; i < P.n_fans; i++) {
      const g = s("g", { class: "tray fan", tabindex: 0, role: "button", transform: `translate(${30 + i * (fw + 8)} 12)` }, rear);
      s("rect", { width: fw, height: 96, rx: 5, class: "trayface" }, g);
      s("circle", { cx: fw / 2, cy: 46, r: Math.min(fw, 96) * 0.38, class: "housing" }, g);
      const blades = s("g", { transform: `translate(${fw / 2} 46)` }, g);
      const R = Math.min(fw, 96) * 0.34;
      for (let k = 0; k < 5; k++) {
        s("path", { d: `M0 0 C ${R * 0.25} ${-R * 0.25}, ${R * 0.55} ${-R * 0.6}, ${R * 0.15} ${-R}  C ${-R * 0.12} ${-R * 0.7}, ${-R * 0.1} ${-R * 0.3}, 0 0 Z`, transform: `rotate(${k * 72})`, class: "blade" }, blades);
      }
      s("circle", { cx: fw / 2, cy: 46, r: 6, class: "hub" }, g);
      s("circle", { cx: 10, cy: 86, r: 3.6, class: "trayled" }, g);
      const lbl = s("text", { x: fw - 6, y: 90, "text-anchor": "end", class: "traylbl" }, g);
      lbl.textContent = `FAN${i + 1}`;
      const rd = s("text", { x: fw / 2, y: 10, "text-anchor": "middle", class: "rd" }, g);
      const tip = s("title", {}, g);
      const flag = s("text", { x: fw / 2, y: 82, "text-anchor": "middle", class: "failflag" }, g);
      const f = { g, blades, tip, flag, angle: Math.random() * 72, pct: 0, rd, path: `fans.${i}.status`, kind: "fan", i, base: `translate(${30 + i * (fw + 8)} 12)` };
      fans.push(f);
      dragToFail(f);
    }
    const P0 = 30 + P.n_fans * (fw + 8) + 22;
    for (let i = 0; i < P.n_psus; i++) {
      const base = `translate(${P0 + i * 132} 12)`;
      const g = s("g", { class: "tray psu", tabindex: 0, role: "button", transform: base }, rear);
      s("rect", { width: 122, height: 96, rx: 5, class: "trayface" }, g);
      for (let k = 0; k < 5; k++) s("rect", { x: 12 + k * 12, y: 18, width: 6, height: 50, rx: 2, class: "grille" }, g);
      s("rect", { x: 80, y: 30, width: 30, height: 26, rx: 3, class: "inlet" }, g);
      s("circle", { cx: 10, cy: 86, r: 3.6, class: "trayled" }, g);
      const lbl = s("text", { x: 114, y: 90, "text-anchor": "end", class: "traylbl" }, g);
      lbl.textContent = `PSU${i + 1}`;
      const rd = s("text", { x: 61, y: 10, "text-anchor": "middle", class: "rd" }, g);
      const flag = s("text", { x: 61, y: 82, "text-anchor": "middle", class: "failflag" }, g);
      const f = { g, rd, flag, path: `psus.${i}.status`, kind: "psu", i, base };
      dragToFail(f);
      fans.push(f);
    }
    renderControls();
    update();
  }

  function update() {
    if (!hw) return;
    const P = hw.platform;
    for (const g of front.querySelectorAll(".cage")) {
      const p = P.ports[+g.dataset.i];
      const oper = operOf(p);
      g.classList.toggle("sel", p.index === port);
      g.dataset.oper = p.link ? (oper || "unknown") : "none";
      const sfp = hw.effective.sfps?.[String(p.index)];
      g.classList.toggle("lowrx", !!sfp && Math.min(...sfp.rx_power_dbm) < -20);
    }
    const rf = reportedFans(), rp = reportedPsus();
    for (const f of fans) {
      const st = f.kind === "fan" ? hw.state.fans[f.i] : hw.state.psus[f.i];
      const failed = st && st.status === "fail";
      f.g.classList.toggle("failed", failed);
      if (!f.dragging) f.g.setAttribute("transform", f.base);
      f.flag.textContent = failed ? "FAIL injected" : "";
      const rep = f.kind === "fan" ? rf[f.i] : rp[f.i];
      f.g.dataset.led = rep?.led || "none";
      f.g.setAttribute("aria-label", `${f.kind.toUpperCase()}${f.i + 1}: ${rep ? rep.status : "not reported yet"}; ${failed ? "failure injected (still present); Enter clears it" : "Enter injects a failure (status fail, not a removal)"}`);
      if (f.kind === "fan") {
        f.pct = rep && Number.isFinite(rep.pct) ? rep.pct : 0;
        f.rd.textContent = rep ? `${Number.isFinite(rep.pct) ? `${rep.pct}%` : "N/A"} · ${rep.status}` : "…";
        f.tip.textContent = `FAN${f.i + 1}: SONiC reports ${rep ? `${rep.pct}% ${rep.status} (${rep.presence}, LED ${rep.led})` : "nothing yet"}; hw-state rpm ${hw.effective.fans[f.i].rpm}`;
        if (reducedMotion()) f.blades.setAttribute("transform", `${f.blades.getAttribute("transform").split(" rotate")[0]} rotate(0)`);
      } else {
        f.rd.textContent = rep ? `${rep.power} W · ${rep.status}` : "…";
      }
    }
    renderOpticValue();
  }

  function frame(now) {
    raf = requestAnimationFrame(frame);
    const dt = Math.min(0.25, (now - (frame.t || now)) / 1000);
    frame.t = now;
    for (const f of fans) {
      if (f.kind !== "fan") continue;
      f.angle = (f.angle + dt * f.pct * TURNS_PER_PCT * 360) % 360;
      const tr = f.blades.getAttribute("transform").split(" rotate")[0];
      f.blades.setAttribute("transform", `${tr} rotate(${f.angle.toFixed(1)})`);
    }
  }
  if (!reducedMotion()) raf = requestAnimationFrame(frame);

  // --- inject / clear a failure (drag is only the gesture; the tray springs back: nothing is removed)
  function dragToFail(f) {
    let y0 = null, moved = 0;
    f.g.addEventListener("pointerdown", (e) => { y0 = e.clientY; moved = 0; f.dragging = true; f.g.setPointerCapture(e.pointerId); });
    f.g.addEventListener("pointermove", (e) => {
      if (y0 === null) return;
      const st = (f.kind === "fan" ? hw.state.fans : hw.state.psus)[f.i];
      const rect = rear.getBoundingClientRect();
      const k = 120 / rect.height;
      moved = (e.clientY - y0) * k;
      const off = Math.max(st.status === "fail" ? -20 : 0, Math.min(st.status === "fail" ? 0 : 20, moved));
      f.g.setAttribute("transform", `${f.base} translate(0 ${off})`);
    });
    const end = () => {
      if (y0 === null) return;
      y0 = null; f.dragging = false;
      const st = (f.kind === "fan" ? hw.state.fans : hw.state.psus)[f.i];
      if (st.status !== "fail" && moved > 18) setHw(f.path, "fail", `${f.kind.toUpperCase()}${f.i + 1} failure injected (status fail; not removed)`);
      else if (st.status === "fail" && moved < -12) setHw(f.path, "ok", `${f.kind.toUpperCase()}${f.i + 1} failure cleared (status ok)`);
      update();
    };
    f.g.addEventListener("pointerup", end);
    f.g.addEventListener("pointercancel", end);
    f.g.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault();
      const st = (f.kind === "fan" ? hw.state.fans : hw.state.psus)[f.i];
      setHw(f.path, st.status === "fail" ? "ok" : "fail", `${f.kind.toUpperCase()}${f.i + 1} ${st.status === "fail" ? "failure cleared (status ok)" : "failure injected (status fail; not removed)"}`);
    });
  }

  async function setHw(path, value, what) {
    try {
      const r = await api(`/api/hw/${encodeURIComponent(sw)}`, { method: "POST", body: { path, value, topo: fabric.stem } });
      hw = r.data;
      tick(`${sw}: ${what} (${path} = ${value})`, value === "fail" ? "fault" : "job");
      update();
      clearTimeout(pollT);
      pollT = setTimeout(refresh, 300);
    } catch (e) {
      toast(`${path}: ${e.message}`, "fault");
      update();
    }
  }

  // --- port controls -------------------------------------------------------------------------------
  function selectPort(i) {
    port = i;
    armedBreakout = null;
    react = null;
    renderControls();
    update();
    clearTimeout(pollT);
    pollT = setTimeout(refresh, 30);
  }

  let rxRange, rxNum, flick, rxNow;
  function renderControls() {
    optic.replaceChildren();
    brk.replaceChildren();
    if (!hw || port === null) return;
    const p = hw.platform.ports[port];
    const sfp = hw.state.sfps?.[String(port)];
    h("h3", "", optic, `Port ${port} · ${p.names.join(", ")}${p.link ? ` → ${p.link.peer} ${p.link.peer_port}` : " · no cable"}`);
    if (!sfp) {
      h("p", "note", optic, "No optic in this switch's hw-state: mlab fits optics only to ports in use.");
    } else {
      const row = h("label", "srow", optic);
      h("span", "k", row, "optic RX power");
      rxRange = h("input", "", row);
      Object.assign(rxRange, { type: "range", min: -40, max: 5, step: 0.5, value: sfp.rx_power_dbm[0] });
      rxRange.setAttribute("aria-label", "optic RX power in dBm");
      rxNum = h("span", "num mono", row, "");
      const fr = h("label", "flick", optic);
      flick = h("input", "", fr);
      flick.type = "checkbox";
      flick.checked = !!hw.state.flicker?.[`sfps.${port}.rx_power_dbm`];
      h("span", "", fr, "flicker (square wave: −30 dBm ↔ the slider, 2 s period)");
      rxNow = h("div", "rxnow mono", optic, "");
      const send = () => {
        const v = (+rxRange.value).toFixed(1).replace(/\.0$/, "");
        const value = flick.checked ? `flicker:-30:${v}:2` : v;
        setHw(`sfps.${port}.rx_power_dbm`, value, flick.checked ? `optic ${port} flickering` : `optic ${port} RX ${v} dBm`);
      };
      rxRange.addEventListener("input", () => { rxNum.textContent = `${(+rxRange.value).toFixed(1)} dBm`; });
      rxRange.addEventListener("change", send);
      flick.addEventListener("change", send);
      rxNum.textContent = `${(+rxRange.value).toFixed(1)} dBm`;
    }
    // breakout
    h("h3", "", brk, "Breakout");
    const cur = p.names.length > 1 ? `${p.names.length}x${p.speed_g / p.names.length}G` : `1x${p.speed_g}G`;
    const modes = [...new Set([...p.breakout_modes, ...EXTRA_MODES])];
    const row = h("div", "brow", brk);
    const sel = h("select", "mono", row);
    sel.setAttribute("aria-label", "breakout mode");
    for (const m of modes) {
      const o = h("option", "", sel, `${m}${m === cur ? " (current)" : p.breakout_modes.includes(m) ? " (platform offers)" : ""}`);
      o.value = m;
    }
    sel.value = modes.find((m) => m !== cur && !p.breakout_modes.includes(m)) || modes[0];
    const go = h("button", "btn", row, "Try it");
    go.type = "button";
    const warn = h("p", "note small", brk, `platform.json offers ${p.breakout_modes.join(", ")} on this port; SONiC checks the mode against it.`);
    const out = h("pre", "brkout", brk, "");
    go.addEventListener("click", async () => {
      const mode = sel.value;
      const offered = p.breakout_modes.includes(mode) && mode !== cur;
      if (offered && armedBreakout !== mode) {
        armedBreakout = mode;
        warn.className = "warnc small";
        warn.textContent = `${mode} is offered: SONiC will really re-split ${p.names[0]}${p.link ? " and the cable to " + p.link.peer + " stops working (mlab cannot re-cable a live switch)" : ""}. Click again to run it.`;
        go.textContent = "Really run it";
        return;
      }
      armedBreakout = null;
      go.disabled = true;
      const line = `config interface breakout ${p.names[0]} ${mode} -y -f`;
      out.textContent = `${sw}> ${line}\n…`;
      const r = await runLine(ctx, { topo: fabric.stem, platform: "mir", sw, line });
      go.disabled = false; go.textContent = "Try it";
      out.textContent = `${sw}> ${line}\n${[r.stdout, r.stderr].filter(Boolean).join("\n").trim() || "(no output)"}\n[${describe(r)}]`;
      out.className = `brkout ${r.rc === 0 ? "" : "bad"}`;
      tick(`${sw}: breakout ${p.names[0]} ${mode}: ${describe(r)}`, r.rc === 0 ? "job" : "fault");
    });
  }

  function renderOpticValue() {
    if (!rxNow || port === null || !hw) return;
    const st = hw.state.sfps?.[String(port)], ef = hw.effective.sfps?.[String(port)];
    if (!st) return;
    const fl = hw.state.flicker?.[`sfps.${port}.rx_power_dbm`];
    rxNow.textContent = `stored ${st.rx_power_dbm[0]} dBm${fl ? ` · flickering ${fl.low}↔${fl.high} every ${fl.period_s} s · now ${ef.rx_power_dbm[0]} dBm` : ""}`;
  }

  // --- reaction -----------------------------------------------------------------------------------
  function renderReaction() {
    if (!react) return;
    for (const [k, b] of Object.entries(boxes)) {
      const r = react[k];
      if (!r) continue;
      let text = [r.stdout, r.stderr].filter(Boolean).join("\n").replace(/\s+$/, "");
      if (k === "dom") {
        b.title.textContent = `show interfaces transceiver eeprom --dom ${react.port}`;
        text = text.split("\n").filter((l) => /EEPROM|not present|Power|Bias|Temperature:|Vcc|Vendor (Name|SN)/i.test(l)).map((l) => l.trim()).join("\n");
      }
      const lines = text ? text.split("\n") : [r.rc === null ? "(not run)" : "(no output)"];
      const strip = (l) => l.replace(/\d{8} \d\d:\d\d:\d\d/g, ""); // the table's own timestamps
      const old = new Set(b.last.map(strip));
      b.pre.replaceChildren(...lines.map((l) => {
        const sp = document.createElement("span");
        sp.textContent = `${l}\n`;
        if (b.last.length && !old.has(strip(l))) sp.className = "chg";
        if (/\b(fail\w*|fault|insufficient|warning|not ok|not present|error|red)\b/i.test(l)) sp.classList.add("bad");
        return sp;
      }));
      b.last = lines;
      b.age.textContent = r.rc === 0 || r.rc === undefined ? new Date(react.at * 1000).toLocaleTimeString([], { hour12: false }) : `rc ${r.rc}`;
      if (k === "syslog") b.pre.scrollTop = b.pre.scrollHeight;
    }
    update();
  }

  // --- lifecycle -------------------------------------------------------------------------------------
  async function onLab() {
    const f = mirFabric();
    const changed = (f?.stem || null) !== (fabric?.stem || null);
    fabric = f;
    wrap.classList.toggle("hidden", !f);
    veil.classList.toggle("hidden", !!f);
    if (!f) {
      veil.replaceChildren();
      const card = h("div", "card panel", veil);
      h("h3", "", card, "mir only: no mir fabric is deployed");
      h("p", "", card, "Only mir switches have hardware (an EEPROM, fans, PSUs, optics) to show. vs and vpp have none, so there is nothing to draw for them.");
      const b = h("button", "btn primary", card, "Deploy fabric-mir in the Lab");
      b.type = "button";
      b.dataset.platform = "mir";
      b.addEventListener("click", () => { sessionStorage.setItem("mirweb.labsel", "fabric-mir/mir"); ctx.go("lab"); });
      hw = null;
      return;
    }
    if (changed) { hw = null; react = null; port = null; await renderTabs(); refresh(); pollLinks(); }
  }
  bus.addEventListener("lab", onLab);
  onLab();

  return {
    unmount() {
      alive = false;
      clearTimeout(pollT); clearTimeout(linksT);
      cancelAnimationFrame(raf);
      bus.removeEventListener("lab", onLab);
    },
  };
}
