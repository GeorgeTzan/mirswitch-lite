// The shell: API access, the live lab state (polled), the rooms, the console drawer, the
// command palette (Ctrl+K) and the event ticker. Rooms are modules under panels/ exporting
// mount(root, ctx) -> {unmount()}; they read the shared store and listen on the bus.
import { ConsoleDrawer } from "./panels/console.js";

export const NS = document.getElementById("defs").namespaceURI; // the SVG namespace, no URL typed
export const COLORS = { vs: "#a9b3c1", vpp: "#4f9dff", mir: "#ff8c42", fault: "#ff4d5e",
                        ok: "#3ee08c", warn: "#ffd166", accent: "#6fe3ff", dim: "#7187ad" };
const LAB_POLL_MS = 4000;
const LINKS_POLL_MS = 2100;   // just over the server's 2 s portstat cache: every poll is a new read
const HISTORY_MS = 60000;     // sparklines: the last 60 s of polls

const ROOMS = {
  fabric: { file: "fabric.js", title: "Fabric" },
  oracle: { file: "oracle.js", title: "Oracle" },
  chassis: { file: "chassis.js", title: "Chassis" },
  xray: { file: "xray.js", title: "X-ray" },
  lab: { file: "lab.js", title: "Lab" },
};

const reducedQuery = matchMedia("(prefers-reduced-motion: reduce)");
export const reducedMotion = () => reducedQuery.matches;

// --- API ------------------------------------------------------------------------------------
// who holds a lock, by the `kind` a 409 {busy, kind} names
const BUSY_KIND = {
  lab: "a lab job (deploy, reset, clear or an experiment)",
  faults: "a cable-cut measurement",
  flows: "an Oracle volley",
};

/** The text for a 409 {busy, kind}: `same` names the holder when there is no kind (the
 *  caller's own lock: another job of the same sort). */
export function busyText(d, same = "another job") {
  if (!d || !d.busy) return "busy";
  return `busy: ${d.kind ? BUSY_KIND[d.kind] || d.kind : same} (job ${d.busy}) is running`;
}

export class ApiError extends Error {
  constructor(status, data) {
    super((data && data.busy ? busyText(data)
      : data && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail))) || `HTTP ${status}`);
    this.status = status; this.data = data;
  }
}

/** fetch with the header every request carries; 401 -> the login page. Returns {status, data}.
 *  Any other non-2xx is an ApiError; a caller that reads a 409 {busy} body itself passes
 *  ok409: true and checks r.status. */
export async function api(path, { method = "GET", body, ok409 = false } = {}) {
  const headers = { "X-Requested-With": "mirweb" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const r = await fetch(path, { method, credentials: "same-origin", headers,
                                body: body === undefined ? undefined : JSON.stringify(body) });
  if (r.status === 401) { location.assign("/login"); throw new ApiError(401, { detail: "login required" }); }
  let data = null;
  try { data = await r.json(); } catch { data = null; }
  if (!r.ok && !(ok409 && r.status === 409)) throw new ApiError(r.status, data);
  return { status: r.status, data };
}

export function wsURL(path) {
  return `${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}${path}`;
}

// --- store and bus --------------------------------------------------------------------------
export const bus = new EventTarget();
export const emit = (name, detail) => bus.dispatchEvent(new CustomEvent(name, { detail }));

export const store = {
  me: null,
  lab: null,            // GET /api/lab
  labError: null,
  topologies: [],       // GET /api/topologies
  topo: new Map(),      // stem -> GET /api/topology/{stem}
  fabric: null,         // {stem, platform, state, switches} the fabric on view (deployed), or null
  blueprint: "fabric",  // the topology drawn (dim, stateless) when nothing is deployed
  links: null,          // latest /api/links for store.fabric, with ab/ba derived
  linksAt: 0,
  linksError: null,
  history: new Map(),   // link key -> [{t, ab, ba, abBps, baBps}]
  cuts: new Map(),      // link key -> {switch, port} that this browser shut down
  pendingCut: null,
};

export const linkKey = (l) => `${l.a}:${l.a_port}|${l.b}:${l.b_port}`;

export function switchNames(topology) {
  return topology ? topology.nodes.filter((n) => n.kind === "switch").map((n) => n.name) : [];
}

/** Derive per-direction rates. /api/links reports rates as seen from the first switch end:
 *  its tx is that end's outgoing direction. */
function directional(l, switches) {
  const aIsSwitch = switches.has(l.a);
  const pick = (k) => (l[k] === null || l[k] === undefined ? null : l[k]);
  return {
    ...l,
    ab: aIsSwitch ? pick("tx_pps") : pick("rx_pps"),
    ba: aIsSwitch ? pick("rx_pps") : pick("tx_pps"),
    abBps: aIsSwitch ? pick("tx_bps") : pick("rx_bps"),
    baBps: aIsSwitch ? pick("rx_bps") : pick("tx_bps"),
    switchLink: switches.has(l.a) && switches.has(l.b),
  };
}

export async function topology(stem) {
  if (!store.topo.has(stem)) store.topo.set(stem, (await api(`/api/topology/${encodeURIComponent(stem)}`)).data);
  return store.topo.get(stem);
}

// --- lab and links polling ------------------------------------------------------------------
const pill = document.getElementById("labpill");
const fabsel = document.getElementById("fabsel");
let userChoice = sessionStorage.getItem("mirweb.fabric"); // "stem/platform"

function deployedKnown() {
  return (store.lab?.deployed || []).filter((d) => d.known !== false && d.state !== "down");
}

function renderPill() {
  const lab = store.lab;
  if (store.labError) {
    pill.dataset.state = "error";
    pill.querySelector(".txt").textContent = `lab status unreadable: ${store.labError}`;
    return;
  }
  if (!lab) return;
  pill.dataset.state = lab.state;
  const live = (lab.deployed || []).filter((d) => d.state !== "down");
  const txt = live.length === 0 ? (lab.error ? `lab down (${lab.error})` : "lab not running")
    : live.map((d) => {
      const sw = Object.values(d.switches || {});
      return `${d.topo} on ${d.platform} ${sw.filter((s) => s === "up").length}/${sw.length}`;
    }).join(" · ");
  pill.querySelector(".txt").textContent = txt;
  fabsel.replaceChildren(...deployedKnown().map((d) => {
    const b = document.createElement("button");
    b.type = "button";
    b.dataset.platform = d.platform;
    b.textContent = `${d.topo} · ${d.platform}`;
    b.setAttribute("aria-pressed", String(store.fabric?.stem === d.topo && store.fabric?.platform === d.platform));
    b.title = "show this fabric";
    b.addEventListener("click", () => { userChoice = `${d.topo}/${d.platform}`; sessionStorage.setItem("mirweb.fabric", userChoice); pickFabric(); });
    return b;
  }));
}

async function pickFabric() {
  const live = deployedKnown();
  let next = live.find((d) => `${d.topo}/${d.platform}` === userChoice) || live.find((d) => d.state === "up") || live[0] || null;
  const before = store.fabric ? `${store.fabric.stem}/${store.fabric.platform}` : null;
  const after = next ? `${next.topo}/${next.platform}` : null;
  if (next) {
    store.blueprint = next.topo;
    try { await topology(next.topo); } catch (e) { toast(`topology ${next.topo}: ${e.message}`, "fault"); next = null; }
  }
  store.fabric = next ? { stem: next.topo, platform: next.platform, state: next.state, switches: next.switches } : null;
  document.body.dataset.platform = store.fabric ? store.fabric.platform : "";
  if (before !== after) {
    store.links = null; store.linksAt = 0; store.history.clear(); prevOper.clear();
    if (after) tick(`showing ${next.topo} on ${next.platform}`, "job");
    emit("fabric", store.fabric);
    pollLinks();
  }
  renderPill();
}

let lastLabState = null;
let labPolling = false; // one /api/lab read in flight: slow reads must not pile up
async function pollLab() {
  if (labPolling) return;
  labPolling = true;
  try {
    try {
      store.lab = (await api("/api/lab")).data;
      store.labError = null;
      if (lastLabState !== null && lastLabState !== store.lab.state) tick(`lab ${lastLabState} → ${store.lab.state}`, store.lab.state === "up" ? "ok" : "job");
      lastLabState = store.lab.state;
    } catch (e) {
      if (e.status === 401) return;
      store.labError = e.message;
    }
    await pickFabric();
    emit("lab", store.lab);
  } finally {
    labPolling = false;
  }
}

const prevOper = new Map();
let linksTimer = null;
let linksBusy = false;
async function pollLinks() {
  clearTimeout(linksTimer);
  linksTimer = setTimeout(pollLinks, LINKS_POLL_MS);
  const f = store.fabric;
  if (!f || linksBusy || document.hidden) return;
  linksBusy = true;
  try {
    const { data } = await api(`/api/links/${encodeURIComponent(f.stem)}/${encodeURIComponent(f.platform)}`);
    const g = store.fabric;
    if (!g || g.stem !== f.stem || g.platform !== f.platform) return; // the view moved on meanwhile
    const topo = store.topo.get(f.stem);
    const sw = new Set(switchNames(topo));
    const now = Date.now();
    store.links = data.map((l) => directional(l, sw));
    store.linksAt = now;
    store.linksError = null;
    for (const l of store.links) {
      const k = linkKey(l);
      const h = store.history.get(k) || [];
      h.push({ t: now, ab: l.ab, ba: l.ba, abBps: l.abBps, baBps: l.baBps });
      while (h.length && now - h[0].t > HISTORY_MS) h.shift();
      store.history.set(k, h);
      const was = prevOper.get(k);
      if (was && was !== l.oper) {
        tick(`${l.a} ${l.a_port} ↔ ${l.b} ${l.b_port} oper ${l.oper}`, l.oper === "up" ? "ok" : "fault");
      }
      prevOper.set(k, l.oper);
      if (l.oper === "up" && store.cuts.has(k)) store.cuts.delete(k);
    }
    emit("links", store.links);
  } catch (e) {
    store.linksError = e.message;
    emit("links", store.links);
  } finally {
    linksBusy = false;
  }
}

// --- ticker and toasts ----------------------------------------------------------------------
const tickerList = document.querySelector("#ticker ol");
export function tick(text, kind = "") {
  const li = document.createElement("li");
  if (kind) li.className = kind;
  const t = document.createElement("time");
  t.textContent = new Date().toLocaleTimeString([], { hour12: false });
  li.append(t, text);
  tickerList.prepend(li);
  while (tickerList.children.length > 40) tickerList.lastElementChild.remove();
}

export function toast(text, kind = "") {
  const el = document.createElement("div");
  el.className = `toast panel ${kind}`;
  el.setAttribute("role", kind === "fault" ? "alert" : "status");
  el.textContent = text;
  document.getElementById("toasts").append(el);
  setTimeout(() => el.remove(), kind === "fault" ? 9000 : 5000);
}

// --- rooms ----------------------------------------------------------------------------------
const roomEl = document.getElementById("room");
let current = null;
let mountSeq = 0;

export const ctx = {
  api, busyText, bus, emit, store, tick, toast, linkKey, wsURL, NS, COLORS, reducedMotion, topology,
  openConsole: (sw, opts) => drawer.open(sw, opts),
  refreshLab: () => pollLab(),
  go: (room) => { location.hash = `#${room}`; },
};

async function route() {
  const id = (location.hash.slice(1) || "fabric").split("/")[0];
  const room = ROOMS[id] ? id : "fabric";
  const seq = ++mountSeq;
  for (const a of document.querySelectorAll("#rail a")) {
    if (a.dataset.room === room) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  document.title = `${ROOMS[room].title} · MirSwitch-lite`;
  if (current) { try { current.unmount(); } catch (e) { console.warn(e); } current = null; }
  roomEl.replaceChildren();
  const mod = await import(`./panels/${ROOMS[room].file}`);
  if (seq !== mountSeq) return;
  current = mod.mount(roomEl, { ...ctx, room });
}

// --- command palette ------------------------------------------------------------------------
const pal = document.getElementById("palette");
const palInput = pal.querySelector("input");
const palList = pal.querySelector("ul");
let palItems = [];
let palSel = 0;
let palReturn = null;

function paletteItems(q) {
  const items = [];
  for (const [id, r] of Object.entries(ROOMS)) items.push({ kind: "room", label: `Go to ${r.title}`, sub: `#${id}`, run: () => ctx.go(id) });
  const f = store.fabric;
  const topo = f ? store.topo.get(f.stem) : null;
  for (const sw of switchNames(topo)) {
    items.push({ kind: "switch", label: `Open ${sw}`, sub: `console on ${f.platform}`, run: () => drawer.open(sw) });
  }
  for (const l of store.links || []) {
    if (!l.switchLink) continue;
    const name = `${l.a} ${l.a_port} ↔ ${l.b} ${l.b_port}`;
    if (l.oper === "up") items.push({ kind: "cut", label: `Cut ${name}`, sub: "config interface shutdown", danger: true, run: () => requestCut(l, "down") });
    else items.push({ kind: "splice", label: `Splice ${name}`, sub: "config interface startup", run: () => requestCut(l, "up") });
  }
  const m = q.match(/^\s*([A-Za-z0-9_-]+)\s*:\s*(.+)$/);
  if (m && switchNames(topo).includes(m[1])) {
    items.unshift({ kind: "run", label: `Run on ${m[1]}: ${m[2]}`, sub: "restricted console", run: () => drawer.open(m[1], { line: m[2], run: true }) });
    return items.slice(0, 1);
  }
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  return items.filter((it) => words.every((w) => `${it.kind} ${it.label} ${it.sub}`.toLowerCase().includes(w)));
}

function requestCut(l, action) {
  store.pendingCut = { key: linkKey(l), action };
  if ((location.hash.slice(1) || "fabric") !== "fabric") ctx.go("fabric");
  else emit("cut-request", store.pendingCut);
}

function renderPalette() {
  palItems = paletteItems(palInput.value);
  palSel = Math.min(palSel, Math.max(0, palItems.length - 1));
  palList.replaceChildren(...palItems.map((it, i) => {
    const li = document.createElement("li");
    li.setAttribute("role", "option");
    li.setAttribute("aria-selected", String(i === palSel));
    if (it.danger) li.className = "danger";
    const k = document.createElement("span"); k.className = "kind"; k.textContent = it.kind;
    const l = document.createElement("span"); l.className = "lbl"; l.textContent = it.label;
    const s = document.createElement("span"); s.className = "sub"; s.textContent = it.sub;
    li.append(k, l, s);
    li.addEventListener("mousemove", () => { if (palSel !== i) { palSel = i; renderPalette(); } });
    li.addEventListener("click", () => runPalette(i));
    return li;
  }));
  if (!palItems.length) {
    const li = document.createElement("li");
    li.className = "empty-row";
    li.textContent = store.fabric ? "nothing matches; try  leaf1: show ip route" : "nothing matches (no fabric deployed: switches and links appear once one is)";
    palList.append(li);
  }
  palList.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
}

function openPalette() {
  palReturn = document.activeElement;
  pal.classList.remove("hidden");
  palInput.value = "";
  palSel = 0;
  renderPalette();
  palInput.focus();
}
function closePalette() {
  pal.classList.add("hidden");
  palReturn?.focus?.();
}
function runPalette(i) {
  const it = palItems[i];
  closePalette();
  if (it) it.run();
}
palInput.addEventListener("input", () => { palSel = 0; renderPalette(); });
palInput.addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown") { palSel = Math.min(palSel + 1, palItems.length - 1); renderPalette(); e.preventDefault(); }
  else if (e.key === "ArrowUp") { palSel = Math.max(palSel - 1, 0); renderPalette(); e.preventDefault(); }
  else if (e.key === "Enter") { runPalette(palSel); e.preventDefault(); }
  else if (e.key === "Escape") { closePalette(); e.preventDefault(); }
});
pal.addEventListener("mousedown", (e) => { if (e.target === pal) closePalette(); });
document.getElementById("palettebtn").addEventListener("click", openPalette);

// --- keys, logout, boot ---------------------------------------------------------------------
const drawer = new ConsoleDrawer(document.getElementById("drawer"), ctx);
document.getElementById("drawerbtn").addEventListener("click", () => drawer.toggle());

document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    if (pal.classList.contains("hidden")) openPalette(); else closePalette();
    return;
  }
  const typing = e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement;
  if (!typing && e.key === "`") { e.preventDefault(); drawer.toggle(); }
});

document.getElementById("logout").addEventListener("click", async () => {
  try { await api("/api/logout", { method: "POST" }); } finally { location.assign("/login"); }
});

document.addEventListener("visibilitychange", () => { if (!document.hidden) { pollLab(); pollLinks(); } });
window.addEventListener("hashchange", route);

async function boot() {
  try {
    store.me = (await api("/api/me")).data.user;
  } catch { return; }
  document.getElementById("user").textContent = store.me;
  try { store.topologies = (await api("/api/topologies")).data; } catch (e) { toast(e.message, "fault"); }
  await pollLab();
  setInterval(pollLab, LAB_POLL_MS);
  route();
}
boot();
