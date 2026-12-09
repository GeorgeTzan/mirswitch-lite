// The console drawer: the restricted switch console (WS /ws/console/{topo}/{platform}/{switch}),
// one tab per switch, history with the arrow keys, Tab completes from the server's allowlist
// (the forms console.py accepts; the server still checks every line).

const ETH = "$eth"; // completes with this switch's port names
const TREE = {
  show: {
    ip: { route: {}, bgp: { summary: {}, neighbors: {} }, interfaces: {} },
    ipv6: { route: {}, bgp: { summary: {} } },
    interfaces: { status: {}, counters: {}, description: {}, transceiver: { presence: {}, eeprom: {} } },
    version: {}, arp: {}, ndp: {}, mac: {}, vlan: { brief: {} },
    lldp: { neighbors: {}, table: {} },
    platform: { summary: {}, syseeprom: {}, fan: {}, psustatus: {}, temperature: {} },
    "system-memory": {}, processes: { cpu: {}, summary: {} }, uptime: {},
    runningconfiguration: { all: {}, bgp: {}, interfaces: {} },
  },
  ping: {}, traceroute: {},
  vtysh: { "-c": { show: { ip: { bgp: { summary: {}, neighbors: {} }, route: {} },
                           bgp: { summary: {} }, bfd: { peers: { counters: {} } }, "running-config": {} } } },
  config: {
    interface: { shutdown: ETH, startup: ETH, breakout: ETH },
    route: { add: { prefix: {} }, del: { prefix: {} } },
    vlan: { add: {}, del: {}, member: { add: {}, del: {} } },
  },
  sfputil: { show: { eeprom: {}, presence: {}, lpmode: {} } },
  psuutil: { status: {}, version: {}, numpsus: {} },
  "decode-syseeprom": {},
  // vppctl: the server's fixed table (console.py _vpp_form); nothing else after `show`
  vppctl: { show: { int: { addr: {} }, interface: {}, hardware: {}, "hardware-interfaces": {},
                    ip: { fib: {} }, ip6: { fib: {} }, version: { verbose: {} }, errors: {},
                    runtime: {}, trace: {}, "acl-plugin": { acl: {} }, bfd: { sessions: {} } } },
};
const RULES = {
  length: "longer than 200 characters",
  charset: "only letters, digits, space and . _ : / , = - are allowed (no shell syntax)",
  path: "no absolute paths or ..",
  command: "not one of the allowed commands (Tab shows them)",
  rate: "more than 30 lines a minute; wait a little",
  busy: "a command of yours is still running, or the lab's console slots are full; try again",
  format: "malformed message",
  locked: "config commands wait while a lab job, a cable-cut measurement or an Oracle volley runs (show commands still work)",
};
const KEEP_NODES = 600;

function commonPrefix(words) {
  if (!words.length) return "";
  let p = words[0];
  for (const w of words) while (!w.startsWith(p)) p = p.slice(0, -1);
  return p;
}

export class ConsoleDrawer {
  constructor(el, ctx) {
    this.el = el; this.ctx = ctx;
    this.tabsEl = el.querySelector(".tabs");
    this.out = el.querySelector(".out");
    this.form = el.querySelector("form");
    this.input = this.form.querySelector("input");
    this.prompt = this.form.querySelector(".prompt");
    this.comp = el.querySelector(".completions");
    this.handle = el.querySelector(".handle");
    this.tabs = new Map();
    this.cur = null;
    this.handle.addEventListener("click", () => this.toggle());
    this.form.addEventListener("submit", (e) => { e.preventDefault(); this.submit(); });
    this.input.addEventListener("keydown", (e) => this.key(e));
    this.input.addEventListener("input", () => { this.comp.textContent = ""; });
    ctx.bus.addEventListener("fabric", () => this.fabricChanged());
  }

  get isOpen() { return this.el.classList.contains("open"); }

  toggle(force) {
    const open = force ?? !this.isOpen;
    this.el.classList.toggle("open", open);
    this.handle.setAttribute("aria-expanded", String(open));
    this.handle.querySelector(".caret").textContent = open ? "▼" : "▲";
    if (open) this.input.focus();
  }

  fabricChanged() {
    const f = this.ctx.store.fabric;
    for (const [key, t] of this.tabs) {
      if (!f || !key.startsWith(`${f.stem}/${f.platform}/`)) this.note(t, "the fabric on view changed; this tab still talks to its own switch", "sys");
    }
  }

  /** Open (or focus) the tab of switch `sw` of the fabric on view; optionally prefill or run a line. */
  open(sw, { line, run } = {}) {
    const f = this.ctx.store.fabric;
    if (!f) { this.ctx.toast("No fabric is deployed: the console reaches the switches of a running lab.", "fault"); return; }
    const key = `${f.stem}/${f.platform}/${sw}`;
    let t = this.tabs.get(key);
    if (!t) t = this.addTab(key, f, sw);
    this.select(key);
    this.toggle(true);
    if (line) {
      this.input.value = line;
      if (run) this.submit();
    }
  }

  addTab(key, f, sw) {
    const btn = document.createElement("button");
    btn.type = "button"; btn.className = "tab"; btn.setAttribute("role", "tab");
    btn.dataset.platform = f.platform;
    const st = document.createElement("i"); st.className = "st";
    const x = document.createElement("span"); x.className = "x"; x.textContent = "×"; x.title = "close";
    btn.append(st, `${sw}`, x);
    const box = document.createElement("span");
    const t = { key, sw, stem: f.stem, platform: f.platform, btn, st, box, ws: null, queue: [], hist: [], hidx: -1 };
    btn.addEventListener("click", (e) => { if (e.target === x) this.close(key); else this.select(key); });
    this.tabsEl.append(btn);
    this.tabs.set(key, t);
    this.note(t, `${sw} on ${f.platform} (${f.stem}) — restricted console; Tab completes, ↑/↓ history`, "sys");
    this.connect(t);
    return t;
  }

  connect(t) {
    const ws = new WebSocket(this.ctx.wsURL(`/ws/console/${encodeURIComponent(t.stem)}/${encodeURIComponent(t.platform)}/${encodeURIComponent(t.sw)}`));
    t.ws = ws;
    ws.addEventListener("open", () => {
      t.st.className = "st open";
      for (const line of t.queue.splice(0)) ws.send(JSON.stringify({ line }));
    });
    ws.addEventListener("message", (e) => {
      let m;
      try { m = JSON.parse(e.data); } catch { return; }
      this.receive(t, m);
    });
    ws.addEventListener("close", (e) => {
      t.st.className = "st err";
      if (t.ws === ws) t.ws = null;
      if (e.code === 4401) location.assign("/login");
      else this.note(t, `connection closed${e.code >= 4000 ? ` (${e.code - 4000})` : ""}; the next line reconnects`, "sys");
    });
  }

  receive(t, m) {
    if (m.error) { this.note(t, `error: ${m.error}`, "err"); return; }
    if (m.rejected === "locked") { this.note(t, `rejected (locked: ${this.ctx.busyText(m)}): ${RULES.locked}`, "err"); return; }
    if (m.rejected) { this.note(t, `rejected (${m.rejected}): ${RULES[m.rejected] || ""}`, "err"); return; }
    if (m.argv) { this.note(t, `exec ${m.argv.join(" ")}`, "rc"); return; }
    if ("rc" in m) {
      if (m.stdout) this.note(t, m.stdout.replace(/\n$/, ""), "");
      if (m.stderr) this.note(t, m.stderr.replace(/\n$/, ""), "err");
      this.note(t, `rc ${m.rc}${m.truncated ? " (output cut at 256 KiB)" : ""}`, "rc");
      this.ctx.emit("console-done", { sw: t.sw, rc: m.rc });
    }
  }

  note(t, text, cls) {
    const s = document.createElement("span");
    if (cls) s.className = cls;
    s.textContent = `${text}\n`;
    t.box.append(s);
    while (t.box.childNodes.length > KEEP_NODES) t.box.firstChild.remove();
    if (this.cur === t.key) this.out.scrollTop = this.out.scrollHeight;
  }

  select(key) {
    const t = this.tabs.get(key);
    if (!t) return;
    this.cur = key;
    for (const o of this.tabs.values()) o.btn.setAttribute("aria-selected", String(o === t));
    this.out.replaceChildren(t.box);
    this.out.scrollTop = this.out.scrollHeight;
    this.prompt.textContent = `${t.sw}>`;
    this.prompt.parentElement.dataset.platform = t.platform;
    this.input.placeholder = "show ip route · show interfaces status · vtysh -c show ip bgp summary";
  }

  close(key) {
    const t = this.tabs.get(key);
    if (!t) return;
    t.ws?.close();
    t.btn.remove();
    this.tabs.delete(key);
    if (this.cur === key) {
      this.cur = null;
      const next = [...this.tabs.keys()].pop();
      if (next) this.select(next);
      else { this.out.replaceChildren(); this.prompt.textContent = "no switch>"; }
    }
  }

  submit() {
    const t = this.tabs.get(this.cur);
    const line = this.input.value.trim();
    if (!t || !line) return;
    this.input.value = "";
    this.comp.textContent = "";
    t.hist.push(line);
    if (t.hist.length > 100) t.hist.shift();
    t.hidx = -1;
    this.note(t, `${t.sw}> ${line}`, "cmd");
    this.ctx.tick(`${t.sw}: ${line}`);
    if (t.ws && t.ws.readyState === WebSocket.OPEN) t.ws.send(JSON.stringify({ line }));
    else { t.queue.push(line); if (!t.ws) this.connect(t); }
  }

  ports(t) {
    const topo = this.ctx.store.topo.get(t.stem);
    const out = new Set();
    for (const l of topo?.links || []) {
      const p = l.ports?.[t.platform];
      if (!p) continue;
      if (l.a === t.sw && p.a) out.add(p.a);
      if (l.b === t.sw && p.b) out.add(p.b);
    }
    return [...out];
  }

  key(e) {
    const t = this.tabs.get(this.cur);
    if (e.key === "Escape") { this.toggle(false); e.preventDefault(); return; }
    if (!t) return;
    if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      if (!t.hist.length) return;
      e.preventDefault();
      if (e.key === "ArrowUp") t.hidx = t.hidx < 0 ? t.hist.length - 1 : Math.max(0, t.hidx - 1);
      else t.hidx = t.hidx < 0 ? -1 : t.hidx + 1;
      if (t.hidx >= t.hist.length) t.hidx = -1;
      this.input.value = t.hidx < 0 ? "" : t.hist[t.hidx];
      return;
    }
    if (e.key === "Tab") {
      e.preventDefault();
      this.complete(t);
    }
  }

  complete(t) {
    const v = this.input.value;
    const words = v.trimStart().split(/\s+/);
    const partial = /\s$/.test(v) || v.trim() === "" ? "" : words.pop();
    if (/\s$/.test(v)) words.pop();
    let node = TREE;
    for (const w of words.filter(Boolean)) {
      if (node === ETH || !node || typeof node !== "object" || !(w in node)) { node = null; break; }
      node = node[w];
    }
    let cands = [];
    if (node === ETH) cands = this.ports(t);
    else if (node && typeof node === "object") cands = Object.keys(node);
    if (words.filter(Boolean).length === 0 && !["mir", "vpp"].includes(t.platform)) cands = cands.filter((c) => c !== "vppctl");
    cands = cands.filter((c) => c.startsWith(partial));
    if (!cands.length) { this.comp.textContent = node === null ? "free-form argument (the server checks it)" : "no completion"; return; }
    const base = v.slice(0, v.length - partial.length);
    if (cands.length === 1) { this.input.value = `${base}${cands[0]} `; this.comp.textContent = ""; return; }
    this.input.value = `${base}${commonPrefix(cands)}`;
    this.comp.textContent = cands.join("  ");
  }
}
