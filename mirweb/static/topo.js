// Layered layout of a topology (GET /api/topology/{stem}): spines in row 1, leaves in row 2,
// hosts in row 3, evenly spaced; hosts sorted under the leaf they hang off. Pure geometry, no
// state: the rooms draw it (Fabric now; Oracle later).

const ROW = { spine: 0, leaf: 1 };

export const SWITCH_W = 150;
export const SWITCH_H = 60;
export const HOST_R = 24;

/** {nodes: Map(name -> {name, node, x, y, kind, w, h, r}), links: [{...link, key, pa, pb, x1, y1, x2, y2, len}]}
 *  for a box of w x h with the given margins. `platform` picks the port names. */
export function layout(topology, platform, w, h, m = { top: 96, bottom: 96, left: 40, right: 40 }) {
  const switches = topology.nodes.filter((n) => n.kind === "switch");
  const hosts = topology.nodes.filter((n) => n.kind === "host");
  const rows = [[], [], []];
  for (const s of switches) rows[ROW[s.role] ?? 1].push(s);
  const attached = (host) => {
    const l = topology.links.find((k) => k.a === host.name || k.b === host.name);
    return l ? (l.a === host.name ? l.b : l.a) : null;
  };
  const used = rows.map((r, i) => (i < 2 ? r : null)).filter((r) => r && r.length);
  const nRows = used.length + (hosts.length ? 1 : 0);
  const scale = Math.max(0.72, Math.min(1, (w - m.left - m.right) / (Math.max(...used.map((r) => r.length), hosts.length, 1) * (SWITCH_W + 70))));
  const sw = SWITCH_W * scale, sh = SWITCH_H * scale, hr = HOST_R * Math.max(scale, 0.85);
  const ys = (i) => (nRows <= 1 ? (m.top + h - m.bottom) / 2
    : m.top + sh / 2 + (i * (h - m.top - m.bottom - sh)) / (nRows - 1));
  const nodes = new Map();
  const place = (list, row, kind) => {
    const span = w - m.left - m.right;
    list.forEach((n, i) => {
      const x = m.left + (span * (i + 0.5)) / list.length;
      nodes.set(n.name, { name: n.name, node: n, kind, x, y: ys(row), w: sw, h: sh, r: hr });
    });
  };
  used.forEach((r, i) => place(r, i, "switch"));
  if (hosts.length) {
    const order = [...hosts].sort((p, q) => (nodes.get(attached(p))?.x ?? 0) - (nodes.get(attached(q))?.x ?? 0));
    place(order, used.length, "host");
    // a host sits under its leaf when that leaf has one host only
    for (const hn of order) {
      const leaf = nodes.get(attached(hn));
      const sibs = order.filter((o) => attached(o) === attached(hn));
      if (leaf && sibs.length === 1) nodes.get(hn.name).x = leaf.x;
    }
  }
  const links = topology.links.map((l) => {
    const ports = (l.ports && l.ports[platform]) || {};
    const A = nodes.get(l.a), B = nodes.get(l.b);
    const [x1, y1] = edge(A, B.x, B.y);
    const [x2, y2] = edge(B, A.x, A.y);
    return { ...l, pa: ports.a, pb: ports.b, key: `${l.a}:${ports.a}|${l.b}:${ports.b}`,
             x1, y1, x2, y2, len: Math.hypot(x2 - x1, y2 - y1) };
  });
  return { nodes, links, scale };
}

/** Where the segment from node n's centre towards (tx, ty) leaves n's outline. */
function edge(n, tx, ty) {
  const dx = tx - n.x, dy = ty - n.y;
  const d = Math.hypot(dx, dy) || 1;
  if (n.kind === "host") return [n.x + (dx / d) * (n.r + 2), n.y + (dy / d) * (n.r + 2)];
  const hw = n.w / 2 + 2, hh = n.h / 2 + 2;
  const t = Math.min(hw / Math.abs(dx || 1e-9), hh / Math.abs(dy || 1e-9));
  return [n.x + dx * t, n.y + dy * t];
}

/** Fraction along p1->p2 where it crosses q1->q2, or null. */
export function crossing(p1, p2, q1, q2) {
  const r = [p2[0] - p1[0], p2[1] - p1[1]], s = [q2[0] - q1[0], q2[1] - q1[1]];
  const den = r[0] * s[1] - r[1] * s[0];
  if (Math.abs(den) < 1e-9) return null;
  const qp = [q1[0] - p1[0], q1[1] - p1[1]];
  const t = (qp[0] * s[1] - qp[1] * s[0]) / den;
  const u = (qp[0] * r[1] - qp[1] * r[0]) / den;
  return t >= 0 && t <= 1 && u >= 0 && u <= 1 ? u : null;
}

/** 1, 2, 5, 10, 20, 50 ... at or above v. */
export function nice125(v) {
  if (!(v > 1)) return 1;
  const e = Math.pow(10, Math.floor(Math.log10(v)));
  for (const k of [1, 2, 5, 10]) if (k * e >= v) return k * e;
  return 10 * e;
}

export function fmtRate(v, unit) {
  if (v === null || v === undefined) return "—";
  const a = Math.abs(v);
  if (a >= 1e9) return `${(v / 1e9).toFixed(2)} G${unit}`;
  if (a >= 1e6) return `${(v / 1e6).toFixed(2)} M${unit}`;
  if (a >= 1e3) return `${(v / 1e3).toFixed(1)} k${unit}`;
  if (a >= 10) return `${v.toFixed(0)} ${unit}`;
  return `${v.toFixed(1)} ${unit}`;
}

export function fmtMs(ms) {
  if (ms === null || ms === undefined) return "—";
  if (ms >= 1000) return `${(ms / 1000).toFixed(ms >= 10000 ? 1 : 2)} s`;
  return `${ms.toFixed(ms < 10 ? 1 : 0)} ms`;
}
