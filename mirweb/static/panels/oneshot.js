// Run one line through the restricted console (WS /ws/console/{topo}/{platform}/{switch}) and
// resolve with the server's answer: {argv, rc, stdout, stderr} | {rejected} | {error}. Rooms
// use it for their own buttons (a breakout attempt, a test route), so every such action goes
// through the same allowlist, rate limit and audit as typed console lines.
import { busyText } from "../app.js";

export function runLine(ctx, { topo, platform, sw, line, timeoutMs = 45000 }) {
  return new Promise((resolve) => {
    const path = `/ws/console/${encodeURIComponent(topo)}/${encodeURIComponent(platform)}/${encodeURIComponent(sw)}`;
    let ws;
    try { ws = new WebSocket(ctx.wsURL(path)); } catch (e) { resolve({ error: String(e.message || e) }); return; }
    let argv = null;
    let done = false;
    const finish = (v) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      try { ws.close(); } catch { /* closed already */ }
      resolve(argv && !v.argv ? { argv, ...v } : v);
    };
    const timer = setTimeout(() => finish({ error: `no answer after ${timeoutMs / 1000} s` }), timeoutMs);
    ws.addEventListener("open", () => ws.send(JSON.stringify({ line })));
    ws.addEventListener("message", (ev) => {
      let m;
      try { m = JSON.parse(ev.data); } catch { return; }
      if (m.argv && m.rc === undefined) { argv = m.argv; return; }
      finish(m);
    });
    ws.addEventListener("close", (ev) => finish({ error: ev.code === 4401 ? "login required" : `console closed (${ev.code})` }));
    ws.addEventListener("error", () => finish({ error: "console connection failed" }));
  });
}

/** A one-line description of a console answer. */
export function describe(r) {
  if (r.rejected === "locked") return `rejected (locked: ${busyText(r)}; config commands wait until it ends)`;
  if (r.rejected) return `rejected (${r.rejected})`;
  if (r.error) return `error: ${r.error}`;
  return `rc ${r.rc}`;
}
