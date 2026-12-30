"use strict";
// Whole-PC map: a zoomable treemap of the filesystem from "/", loaded one folder at a time as you zoom in
// (a folder opens once it is big on screen). Agents colour what they touch; the selected agent's access is
// highlighted and everything it cannot reach is dimmed.
//
// createMap(canvas, hooks)  hooks.overlay() -> {touched, anc, access(path), cursors, owners}
//                           hooks.onSelect(node|null)
// returns {zoomTo(path), fit(), zoomBy(f), select(path), selected(), rectOf(path), redraw(), nodeOf(path)}

function createMap(canvas, hooks) {
  const g = canvas.getContext("2d");
  const WW = 1600, WH = 1000;            // world units; layouts never change once made, so nothing jumps
  const nodes = new Map();
  let cam = {x: 0, y: 0, k: 1}, anim = null, dirty = true, hits = [], sel = null, cw = 0, ch = 0;
  const queue = [], loading = new Set(), waiters = new Map();
  const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";

  // the top is the world ("@"): This PC ("/") next to servers, devices and GitHub (glance/world.py lists those)
  const DEVICE_ICON = {server: "server", tailnet: "phone", router: "router", lan: "lan", printer: "printer",
    bluetooth: "bluetooth", usb: "usb", drive: "drive", repo: "repo"};
  const world = mk("@", "world", true, null, {});
  world.rect = [0, 0, WW, WH];

  function mk(path, name, dir, parent, info) {
    const n = {path, name, dir, parent, info, children: null, state: "idle", rect: null, weight: 1};
    nodes.set(path, n);
    return n;
  }
  const join = (p, name) => (p === "/" ? "/" + name : p + "/" + name);
  const childPath = (n, e) => e.path || join(n.path, e.name);   // world entries may name their own path (This PC = "/")
  const loadable = n => n.dir && !n.info.protected && !n.info.net && !n.info.denied;

  // area = the space it takes on disk (folders not measured yet get the server's estimate)
  function weightOf(e) {
    if (e.used != null) return Math.max(e.used, 4096);
    if (e.dir) return 1 << 20;   // network / virtual / protected folders: a fixed small tile
    return 4096;
  }

  // ---------- loading ----------
  function load(n) {
    if (n.state !== "idle" || !loadable(n)) return;
    n.state = "queued";
    queue.push(n);
    pump();
  }
  function area(n) { const r = screenRect(n); return r ? r[2] * r[3] : 0; }
  function pump() {
    while (loading.size < 4 && queue.length) {
      queue.sort((a, b) => area(b) - area(a));   // the biggest on screen first
      const n = queue.shift();
      loading.add(n);
      n.state = "loading";
      // folders on the way to something interesting are always listed (even past the server's cap)
      const want = wantedChildren(n.path);
      fetch("/api/fs?path=" + encodeURIComponent(n.path) + (want.length ? "&want=" + encodeURIComponent(want.join("/")) : "")).then(async r => {
        const d = await r.json();
        if (!r.ok) { n.state = "error"; n.error = d.error || "cannot open"; return; }
        setChildren(n, d);
        n.state = "done";
        if (sel && nodes.get(sel.path) !== sel) {   // the selection was re-listed: follow it (or drop it)
          sel = nodes.get(sel.path) || null;
          hooks.onSelect && hooks.onSelect(sel);
        }
      }).catch(e => { n.state = "error"; n.error = String(e); })
        .finally(() => {
          loading.delete(n);
          (waiters.get(n.path) || []).forEach(f => f(n));
          waiters.delete(n.path);
          dirty = true; schedule(); pump();
        });
    }
  }
  function loaded(n) {
    if (n.state === "done" || n.state === "error" || !loadable(n)) return Promise.resolve(n);
    return new Promise(res => {
      if (!waiters.has(n.path)) waiters.set(n.path, []);
      waiters.get(n.path).push(res);
      if (n.state === "idle") load(n);
    });
  }
  // a file tile big enough on screen shows the file (web/preview.js): text with agents' edits, images, 3D, thumbnails
  const previews = createPreviews(() => { dirty = true; schedule(); });
  const sessionColour = id => (hooks.colourOfSession ? hooks.colourOfSession(id) : pal.fg);
  let links = [];   // lines the page asked for: [{from, to, colour, icon}] (a repo to its clones and references)
  function interesting() { return (hooks.interesting ? hooks.interesting() : []).concat(targets, links.map(l => l.to)); }
  function wantedChildren(path) {
    const pre = path === "/" ? "/" : path + "/", out = new Set();
    for (const p of interesting()) if (p.startsWith(pre) && p.length > pre.length) out.add(p.slice(pre.length).split("/")[0]);
    return [...out];
  }
  function setChildren(n, d) {
    const kids = d.entries.map(e => { const c = mk(childPath(n, e), e.name, !!e.dir, n, e); c.weight = weightOf(e); return c; });
    // folders leading to home, agents' folders or a zoom target never vanish: at least 4% of the parent
    boost(n, kids);
    if (d.measuring) watchSizes(n);
    if (d.more) {
      const avg = kids.reduce((s, c) => s + c.weight, 0) / Math.max(1, kids.length);
      const c = mk(n.path + "/\u0000more", "+" + d.more.toLocaleString() + " more", false, n, {more: d.more});
      c.weight = Math.max(3, avg * Math.sqrt(d.more) * 3);
      kids.push(c);
    }
    n.children = kids;
    n.info.n = d.entries.length + (d.more || 0);   // the folder's own listing is fresher than its parent's count
    const [x, y, w, h] = n.rect;
    const pad = Math.min(w, h) * 0.012, head = headOf(w, h);
    squarify(kids, x + pad, y + pad + head, w - 2 * pad, h - 2 * pad - head);
  }
  // the band above a folder's contents that holds its name (layout and drawing use the same proportions)
  function headOf(w, h) { return Math.min(h * 0.1, w * 0.12, 8 + Math.min(w, h) * 0.04); }   // big tiles: no huge bands
  function squarify(items, x, y, w, h) {
    const list = items.filter(n => n.weight > 0).sort((a, b) => b.weight - a.weight);
    const total = list.reduce((s, n) => s + n.weight, 0);
    if (!total || w <= 0 || h <= 0) return;
    const scale = w * h / total;
    const worst = (row, side) => {
      const a = row.map(n => n.weight * scale), s = a.reduce((p, q) => p + q, 0);
      return Math.max(side * side * Math.max(...a) / (s * s), s * s / (side * side * Math.min(...a)));
    };
    const place = row => {
      const s = row.reduce((p, n) => p + n.weight * scale, 0);
      if (w >= h) { const cw2 = s / h; let cy = y; for (const n of row) { const nh = n.weight * scale / cw2; n.rect = [x, cy, cw2, nh]; cy += nh; } x += cw2; w -= cw2; }
      else { const rh = s / w; let cx = x; for (const n of row) { const nw = n.weight * scale / rh; n.rect = [cx, y, nw, rh]; cx += nw; } y += rh; h -= rh; }
    };
    let row = [];
    while (list.length) {
      const side = Math.min(w, h), n = list[0];
      if (!row.length || worst([...row, n], side) <= worst(row, side)) { row.push(n); list.shift(); }
      else { place(row); row = []; }
    }
    if (row.length) place(row);
  }

  // folder sizes arrive from the server's background measuring: ask again, re-lay out when they change much
  function watchSizes(n, tries = 0) {
    clearTimeout(n.sizeTimer);
    n.sizeTimer = setTimeout(async () => {
      if (n.state !== "done" || tries > 40) return;
      let d;
      try { d = await (await fetch("/api/fs?path=" + encodeURIComponent(n.path))).json(); } catch (e) { return; }
      const old = new Map((n.children || []).map(c => [c.name, c.weight]));
      const changed = d.entries.some(e => { const w = old.get(e.name); const nw = weightOf(e); return w && Math.abs(nw - w) / Math.max(nw, w) > 0.25; });
      if (changed) relayout(n, d);
      if (d.measuring) watchSizes(n, tries + 1);
    }, 3000 + tries * 1000);
  }
  // new sizes for a folder's children: update them in place and lay the whole loaded subtree out again (nothing
  // loaded is thrown away); the camera follows the tile in the middle of the view so it does not jump
  function relayout(n, d) {
    const anchor = deepestAt(cw / 2, ch / 2), before = anchor && screenRect(anchor);
    const byName = new Map((n.children || []).filter(c => !c.info.more).map(c => [c.name, c]));
    const kids = [];
    for (const e of d.entries) {
      let c = byName.get(e.name);
      if (c) { c.info = Object.assign(c.info, e); c.weight = weightOf(e); byName.delete(e.name); }
      else { c = mk(childPath(n, e), e.name, !!e.dir, n, e); c.weight = weightOf(e); }
      kids.push(c);
    }
    for (const gone of byName.values()) dropSubtree(gone);
    const more = (n.children || []).find(c => c.info.more);
    if (more) kids.push(more);
    n.children = kids;
    boost(n, kids);
    layoutTree(n);
    if (anchor && before && anchor.rect) {   // keep the tile in the middle where it was on screen
      const k = before[2] / anchor.rect[2];
      cam = {k, x: anchor.rect[0] - before[0] / k, y: anchor.rect[1] - before[1] / k};
    }
    dirty = true; schedule();
  }
  function dropSubtree(n) {
    const pre = n.path + "/";
    forget(n.path);
    for (const k of [...nodes.keys()]) if (k.startsWith(pre)) forget(k);
  }
  // tiles that just went (a file moved away) keep their place for a moment: a move flies from there
  const ghosts = new Map();
  function forget(path) {
    const n = nodes.get(path);
    if (n && n.rect) ghosts.set(path, {rect: n.rect, t: performance.now()});
    nodes.delete(path);
  }
  function boost(n, kids) {
    const want = new Set(wantedChildren(n.path));
    const total = kids.reduce((s2, c) => s2 + c.weight, 0);
    for (const c of kids) if (want.has(c.name)) c.weight = Math.max(c.weight, total * 0.04);
  }
  function layoutTree(n) {
    const [x, y, w, h] = n.rect;
    const pad = Math.min(w, h) * 0.012, head = headOf(w, h);
    squarify(n.children, x + pad, y + pad + head, w - 2 * pad, h - 2 * pad - head);
    for (const c of n.children) if (c.children) layoutTree(c);
  }
  function deepestAt(px, py) {
    for (let i = hits.length - 1; i >= 0; i--) {
      const r = screenRect(hits[i]);
      if (r && px >= r[0] && py >= r[1] && px <= r[0] + r[2] && py <= r[1] + r[3]) return hits[i];
    }
    return null;
  }

  // a folder listed before an agent wrote into it: list it again (its sub-folders reload as you zoom)
  function reload(n) {
    if (n.state !== "done") return;
    const pre = n.path === "/" ? "/" : n.path + "/";
    for (const k of [...nodes.keys()]) if (k.startsWith(pre)) forget(k);
    n.children = null;
    n.state = "idle";
    load(n);
  }
  // a path still missing after its folder was listed again (deleted, moved away) is not chased again, unless it is
  // in `fresh` (just created or moved there)
  const chased = new Set();
  function refreshPaths(paths, fresh = []) {
    const stale = new Set();
    for (const p of fresh) chased.delete(p);
    for (const p of paths) previews.forget(p);
    for (const p of paths) {
      if (nodes.has(p) || chased.has(p)) continue;
      // the deepest listed folder on the way to p
      let q = p;
      while (q !== "/") {
        q = q.slice(0, q.lastIndexOf("/")) || "/";
        const n = nodes.get(q);
        if (n && n.state === "done") { stale.add(n); chased.add(p); break; }
        if (n) break;
      }
    }
    stale.forEach(reload);
  }

  // ---------- drawing ----------
  function screenRect(n) {
    if (!n.rect) return null;
    const [x, y, w, h] = n.rect;
    return [(x - cam.x) * cam.k, (y - cam.y) * cam.k, w * cam.k, h * cam.k];
  }
  function schedule() {
    if (schedule.p) return;
    schedule.p = true;
    requestAnimationFrame(() => { schedule.p = false; frame(); });
  }
  function frame() {
    if (anim) {
      const t = Math.min(1, (performance.now() - anim.t0) / anim.ms), e = 1 - Math.pow(1 - t, 3);
      cam = {x: anim.a.x + (anim.b.x - anim.a.x) * e, y: anim.a.y + (anim.b.y - anim.a.y) * e,
        k: Math.exp(Math.log(anim.a.k) + (Math.log(anim.b.k) - Math.log(anim.a.k)) * e)};
      dirty = true;
      if (t >= 1) anim = null; else schedule();
    }
    if (dirty) draw();
  }
  const pal = {};
  function draw() {
    dirty = false;
    const dpr = window.devicePixelRatio || 1;
    cw = canvas.clientWidth; ch = canvas.clientHeight;
    if (canvas.width !== Math.round(cw * dpr) || canvas.height !== Math.round(ch * dpr)) {
      canvas.width = Math.round(cw * dpr); canvas.height = Math.round(ch * dpr);
    }
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    for (const k of ["bg", "panel", "selection", "border", "dim", "fg", "sub", "warn"]) pal[k] = css("--" + k);
    g.fillStyle = pal.bg;
    g.fillRect(0, 0, cw, ch);
    hits = [];
    labels = [];
    const ov = hooks.overlay();
    drawNode(world, 0, ov);
    placeLabels();
    drawTrails(ov);
    drawTalks(ov);
    drawLinks();
    drawFileOps(ov);
    // each agent is the icon of what it is doing now, in its colour, on the tile of the file it is at; agents
    // that are not working sit dimmed where they stopped
    for (const c of ov.cursors || []) {
      const n = deepestDrawn(c.path);
      if (!n) continue;
      const r = screenRect(n), cx = r[0] + r[2] / 2, cy = r[1] + r[3] / 2;
      g.globalAlpha = c.idle ? 0.55 : 1;
      if (!c.idle) {   // a slow pulse so it is findable on a busy map
        g.beginPath(); g.arc(cx, cy, 19 + 2.5 * Math.sin(performance.now() / 250), 0, Math.PI * 2); g.strokeStyle = c.colour; g.lineWidth = 2; g.stroke();
      }
      g.beginPath(); g.arc(cx, cy, 16, 0, Math.PI * 2); g.fillStyle = pal.bg; g.fill();
      g.strokeStyle = c.colour; g.lineWidth = 1.5; g.stroke();
      drawIcon(c.icon || "start", cx, cy, 22, c.colour);
      if (c.label) {   // the task it is on
        g.font = "600 11px system-ui, sans-serif"; g.textBaseline = "middle";
        const tw = g.measureText(c.label).width + 8;
        g.fillStyle = c.colour; g.fillRect(cx - tw / 2, cy - 36, tw, 15);
        g.fillStyle = "#140c0a"; g.fillText(c.label, cx - tw / 2 + 4, cy - 28);
      }
      g.globalAlpha = 1;
      if (!c.idle && c.thought && c.thought.text && r[2] >= 240 && r[3] >= 120) drawThought(c, cx, cy);
    }
    if ((ov.cursors || []).some(c => !c.idle)) setTimeout(() => { dirty = true; schedule(); }, 60);
    if (sel) {
      const r = screenRect(sel);
      if (r) { g.strokeStyle = pal.fg; g.lineWidth = 2; g.setLineDash([5, 4]); g.strokeRect(r[0] + 1, r[1] + 1, r[2] - 2, r[3] - 2); g.setLineDash([]); }
    }
  }
  // names never cover each other: outer folders first, a label overlapping one already placed is left out
  let labels = [];
  function placeLabels() {
    const placed = [];
    const hit = (a, b) => a[0] < b[0] + b[2] && b[0] < a[0] + a[2] && a[1] < b[1] + b[3] && b[1] < a[1] + a[3];
    labels.sort((a, b) => a.depth - b.depth);
    g.textBaseline = "top";
    for (const l of labels) {
      if (placed.some(p => hit(p, l.box))) continue;
      placed.push(l.box);
      if (l.pill) { g.fillStyle = mix(pal.bg, pal.panel, 0.5); g.fillRect(...l.box); }
      g.font = l.font; g.fillStyle = l.colour; g.fillText(l.text, l.x, l.y);
      if (l.tag) { g.font = l.tagFont; g.fillStyle = pal.dim; g.fillText(l.tag, l.x, l.y + l.fs + 1); }
    }
  }
  function mix(a, b, t) {   // colours as #rrggbb or rgb(r,g,b)
    const p = s => s.startsWith("#") ? [1, 3, 5].map(i => parseInt(s.slice(i, i + 2), 16))
      : (s.match(/\d+(\.\d+)?/g) || []).slice(0, 3).map(Number);
    const A = p(a), B = p(b);
    if (A.length < 3 || B.length < 3) return a;
    if (A.some(isNaN) || B.some(isNaN)) return a;
    return "rgb(" + A.map((v, i) => Math.round(v + (B[i] - v) * t)).join(",") + ")";
  }
  function drawNode(n, depth, ov) {
    const r = screenRect(n);
    if (!r) return;
    const [x, y, w, h] = r;
    if (x > cw || y > ch || x + w < 0 || y + h < 0) return;
    // too small to read: not drawn at all (the parent's fill shows instead of a mosaic of specks), unless an
    // agent works there (its colour must stay findable)
    if ((w < 5 || h < 5) && !ov.claims.get(n.path) && !ov.anc.get(n.path)) return;
    hits.push(n);
    const base = n.dir ? mix(pal.panel, pal.border, (depth % 3) * 0.18) : (n.info.more ? pal.bg : mix(pal.selection, pal.border, 0.35));
    // filled in an agent's colour: a file it has claimed (stripes when several agents share it)
    const cl = ov.claims.get(n.path);
    const t = cl && cl.length ? cl : null;
    g.fillStyle = t ? mix(base, cl[0], 0.6) : base;
    g.fillRect(x, y, w, h);
    if (cl && cl.length > 1 && w > 4 && h > 4) {
      g.save(); g.beginPath(); g.rect(x, y, w, h); g.clip();
      const step = Math.max(6, Math.min(16, Math.min(w, h) / 4));
      for (let k = 0, d = -h; d < w; k++, d += step) {
        g.beginPath(); g.moveTo(x + d, y + h); g.lineTo(x + d + h, y); g.strokeStyle = mix(base, cl[k % cl.length], 0.6); g.lineWidth = step / 2; g.stroke();
      }
      g.restore();
    }
    if (w > 3 && h > 3) { g.strokeStyle = pal.bg; g.lineWidth = 1; g.strokeRect(x + 0.5, y + 0.5, w - 1, h - 1); }
    // a device, server or repo: its kind's icon in the middle; offline ones dimmed
    const dv = n.info.device;
    if (dv && w > 18 && h > 18 && !(n.dir && n.children && w > 50 && h > 34)) {   // not once a server is open
      const sz = Math.min(44, w * 0.42, h * 0.42);
      drawIcon(DEVICE_ICON[dv.kind] || "lan", x + w / 2, y + h / 2 + (h > 50 ? 6 : 0), sz, dv.online ? pal.fg : pal.dim);
    }
    // a folder opens into its contents once they get room to be read; its name sits in the header band the
    // layout keeps free above them (same proportions as setChildren)
    const head = headOf(w, h);
    const open = n.dir && n.children && w > 110 && h > 70;
    if (open) for (const c of n.children) drawNode(c, depth + 1, ov);
    else if (n.dir && !n.children && n.state === "idle" && w > 110 && h > 70) load(n);
    // activity inside a folder too small (or not yet loaded) to show it: one dot per agent colour
    if (n.dir && !open && w > 10 && h > 8) {
      const cols = ov.anc.get(n.path);
      if (cols) [...cols].slice(0, 6).forEach((c, i) => { g.beginPath(); g.arc(x + w - 6 - i * 8, y + 6, 3, 0, Math.PI * 2); g.fillStyle = c; g.fill(); });
    }
    // an open folder whose band is too thin gets its name on a backed label over its contents (drawn after them,
    // so where nested folders share a corner only the outer name shows); below 10 px a name is noise
    const pill = open && head * 0.85 < 11;
    const fs = pill ? 11 : open ? Math.min(16, head * 0.85) : Math.min(15, h * 0.22, w / 5.5);
    // a tile reaching past the canvas edge keeps its name on the part still in view
    const lx = Math.max(x, 0), lw = Math.min(x + w, cw) - lx;
    if (fs >= 10 && lw > 36) {   // queued: placed after the whole tree, outer names first (see placeLabels)
      const font = (n.dir ? "600 " : "") + fs + "px system-ui, sans-serif";
      g.font = font;
      let label = n.path === "/" ? "/  (this PC)" : n.name + (n.dir && n.path[0] !== "@" ? "/" : "") + (dv && !dv.online ? "  (offline)" : "");
      if (g.measureText(label).width > lw - 8) {   // cut to what really fits, with an ellipsis
        let lo = 1, hi = label.length;
        while (lo < hi) { const m = (lo + hi + 1) >> 1; if (g.measureText(label.slice(0, m) + "…").width <= lw - 8) lo = m; else hi = m - 1; }
        label = label.slice(0, lo) + "…";
      }
      const tw = g.measureText(label).width;
      const colour = n.info.protected || n.info.net ? pal.warn : t ? "#140c0a" : dv ? (dv.online ? pal.fg : pal.sub) : (n.dir || pill ? pal.fg : pal.sub);
      const ty = y + (pill ? 3 : open ? Math.max(2, (head - fs) / 2 + 1) : 3);
      let tag = "";
      if (!open && h > fs * 3 && lw > 60)
        tag = n.info.protected ? "protected" : n.info.net ? "network mount" : n.info.virtual ? "system (virtual)"
          : n.state === "loading" || n.state === "queued" ? "…" : n.state === "error" ? String(n.error) : "";
      labels.push({depth, text: label, font, fs, colour, pill, x: lx + 4, y: ty, box: [lx + 1, ty - 2, Math.min(lw - 2, tw + 8), fs + 5],
                   tag: tag.slice(0, Math.floor((lw - 8) / (fs * 0.5))), tagFont: Math.max(9, fs - 2) + "px system-ui, sans-serif"});
    }
    if (!n.dir && !dv && n.path[0] === "/" && w > 160 && h > 100 && !n.info.protected && !n.info.link && !n.info.more)
      previews.draw(g, previews.want(n), x, y, w, h, pal, sessionColour);
    // outlined in an agent's colour: what that agent may access (solid = read+write, dashed = read-only,
    // dotted = cut out with no access); several agents' outlines nest inside each other
    const outs = ov.outlines.get(n.path);
    if (outs && w > 6 && h > 6) outs.forEach((o, k) => {
      const inset = 1 + k * 3.5;
      if (w < 2 * inset + 4 || h < 2 * inset + 4) return;
      g.strokeStyle = o.colour; g.lineWidth = Math.max(2, Math.min(3, w / 50));
      g.setLineDash(o.mode === "ro" ? [7, 4] : o.mode === "none" ? [2, 3] : []);
      g.strokeRect(x + inset, y + inset, w - 2 * inset, h - 2 * inset);
      g.setLineDash([]);
    });
  }
  function centre(path) {
    const n = deepestDrawn(path);
    if (!n) return null;
    const r = screenRect(n);
    return [r[0] + r[2] / 2, r[1] + r[3] / 2];
  }
  // footsteps: the last few places each agent went, numbered in order (1 = oldest) and joined by arrows; a place
  // visited again only counts at its newest visit, so the path never zigzags. The newest place holds the agent itself.
  const STEPS = 8;
  function drawTrails(ov) {
    for (const tr of ov.trails || []) {
      let pts = [];
      for (const p of tr.steps) {
        const n = deepestDrawn(p);
        if (!n) continue;
        const r = screenRect(n);
        pts = pts.filter(q => q.key !== n.path);
        pts.push({key: n.path, x: r[0] + r[2] / 2, y: r[1] + r[3] / 2});
      }
      pts = pts.slice(-STEPS);
      const fade = i => 0.35 + 0.55 * (i / (pts.length - 1 || 1));
      g.strokeStyle = tr.colour; g.fillStyle = tr.colour; g.lineWidth = 1.75;
      for (let i = 1; i < pts.length; i++) {
        const a = pts[i - 1], b = pts[i], ang = Math.atan2(b.y - a.y, b.x - a.x), len = Math.hypot(b.x - a.x, b.y - a.y);
        g.globalAlpha = fade(i);
        g.beginPath(); g.moveTo(a.x, a.y); g.lineTo(b.x, b.y); g.stroke();
        if (len > 40) {   // an arrowhead halfway, pointing where it went next
          const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
          g.save(); g.translate(mx, my); g.rotate(ang);
          g.beginPath(); g.moveTo(5, 0); g.lineTo(-4, -4.5); g.lineTo(-4, 4.5); g.closePath(); g.fill();
          g.restore();
        }
      }
      g.font = "700 10px system-ui, sans-serif"; g.textAlign = "center"; g.textBaseline = "middle";
      pts.slice(0, -1).forEach((q, i) => {
        g.globalAlpha = fade(i);
        g.beginPath(); g.arc(q.x, q.y, 8, 0, Math.PI * 2); g.fillStyle = tr.colour; g.fill();
        g.fillStyle = "#140c0a"; g.fillText(String(i + 1), q.x, q.y + 0.5);
      });
      g.textAlign = "start"; g.globalAlpha = 1;
    }
  }
  // what the agent is thinking, in a bubble beside it (only once its tile is big enough to be the thing looked at)
  function drawThought(c, cx, cy) {
    const text = c.thought.text.replace(/\s+/g, " ").trim();
    if (!text) return;
    const maxW = 300, pad = 8, lh = 16, inner = maxW - 2 * pad, MAXL = 6;
    g.font = (c.thought.kind === "think" ? "italic " : "") + "12px system-ui, sans-serif";
    const lines = [];
    let line = "", cut = false;
    for (const w of text.split(" ")) {
      const t = line ? line + " " + w : w;
      if (g.measureText(t).width <= inner) { line = t; continue; }
      if (line) lines.push(line);
      line = w;
      if (lines.length === MAXL) { cut = true; break; }
    }
    if (!cut && line) lines.push(line);
    const fit = s => { while (s.length > 1 && g.measureText(s).width > inner) s = s.slice(0, -2) + "…"; return s; };
    for (let i = 0; i < lines.length; i++) lines[i] = fit(lines[i]);
    if (cut) lines[MAXL - 1] = fit(lines[MAXL - 1] + "…");
    const bw = Math.min(maxW, Math.max(...lines.map(l => g.measureText(l).width)) + 2 * pad), bh = lines.length * lh + 2 * pad - 2;
    let bx = cx + 24, by = cy - 45 - bh;
    const above = by >= 4;
    if (!above) by = cy + 30;
    bx = Math.max(4, Math.min(bx, cw - bw - 4)); by = Math.max(4, Math.min(by, ch - bh - 4));
    g.fillStyle = pal.panel; g.strokeStyle = c.colour; g.lineWidth = 1.5;
    // the tail: little puffs from the agent to the bubble
    const tx = Math.max(bx + 14, Math.min(cx, bx + bw - 14)), ty = above ? by + bh : by;
    const d = Math.hypot(tx - cx, ty - cy) || 1;
    [[0.0, 3], [0.4, 4.5]].forEach(([f, rad]) => {
      const t = (20 + f * Math.max(0, d - 34)) / d;
      g.beginPath(); g.arc(cx + (tx - cx) * t, cy + (ty - cy) * t, rad, 0, Math.PI * 2); g.fill(); g.stroke();
    });
    g.beginPath(); g.roundRect(bx, by, bw, bh, 10); g.fill(); g.stroke();
    g.fillStyle = pal.fg; g.textBaseline = "top";
    lines.forEach((l, i) => g.fillText(l, bx + pad, by + pad + i * lh));
  }
  // agents talking (asking each other about a file): a line between them, with what was said
  function drawTalks(ov) {
    const t = performance.now() / 1000;
    for (const k of ov.talks || []) {
      const a = (k.fromPath && centre(k.fromPath)) || centre(k.file), b = (k.toPath && centre(k.toPath)) || centre(k.file);
      if (!a || !b) continue;
      const age = k.pending ? 0 : Date.now() / 1000 - k.ts;
      if (age > 30) continue;
      g.globalAlpha = Math.max(0.2, 1 - age / 30);
      const mx = (a[0] + b[0]) / 2, my = (a[1] + b[1]) / 2 - Math.max(30, Math.hypot(b[0] - a[0], b[1] - a[1]) * 0.25);
      g.beginPath(); g.moveTo(a[0], a[1]); g.quadraticCurveTo(mx, my, b[0], b[1]);
      g.strokeStyle = k.colour; g.lineWidth = 2.5;
      if (k.pending) { g.setLineDash([8, 6]); g.lineDashOffset = -t * 30; }
      g.stroke(); g.setLineDash([]);
      const cx = (a[0] + 2 * mx + b[0]) / 4, cy = (a[1] + 2 * my + b[1]) / 4;
      g.beginPath(); g.arc(cx, cy, 13, 0, Math.PI * 2); g.fillStyle = pal.panel; g.fill(); g.strokeStyle = k.colour; g.stroke();
      drawIcon(k.pending ? "say" : k.granted ? "done" : "error", cx, cy, 16, k.pending ? k.colour : (k.granted ? "#a6e3a1" : "#f38ba8"));
      g.globalAlpha = 1;
    }
    if ((ov.talks || []).some(k => k.pending)) setTimeout(() => { dirty = true; schedule(); }, 50);
  }
  // a repo's clones and references: a curve from the repo to each place, the place's icon where it ends
  function drawLinks() {
    for (const l of links) {
      const a = centre(l.from), b = centre(l.to);
      if (!a || !b) continue;
      const mx = (a[0] + b[0]) / 2, my = (a[1] + b[1]) / 2 - Math.max(30, Math.hypot(b[0] - a[0], b[1] - a[1]) * 0.2);
      g.beginPath(); g.moveTo(a[0], a[1]); g.quadraticCurveTo(mx, my, b[0], b[1]);
      g.strokeStyle = l.colour; g.lineWidth = 2; g.globalAlpha = 0.85;
      if (l.dashed) g.setLineDash([6, 5]);
      g.stroke(); g.setLineDash([]); g.globalAlpha = 1;
      g.beginPath(); g.arc(b[0], b[1], 11, 0, Math.PI * 2); g.fillStyle = pal.panel; g.fill(); g.strokeStyle = l.colour; g.stroke();
      drawIcon(l.icon || "folder", b[0], b[1], 14, l.colour);
    }
  }
  // files agents just moved, copied or created: a moved file flies along an arc from its old place (left behind as
  // a dashed outline) to its new one; where a file lands or appears, rings spread and its tile glows in the
  // agent's colour, fading out over a few seconds
  const FLY = 1.3, LIFE = 8;
  function spot(path) {   // [screen rect, exact]: the file's own tile, the place it just left, or its nearest drawn folder
    const n = nodes.get(path);
    if (n && hits.includes(n)) return [screenRect(n), true];
    const gh = ghosts.get(path);
    if (gh) { const [x, y, w, h] = gh.rect; return [[(x - cam.x) * cam.k, (y - cam.y) * cam.k, w * cam.k, h * cam.k], true]; }
    const d = deepestDrawn(path);
    return d ? [screenRect(d), false] : null;
  }
  const mid = r => [r[0] + r[2] / 2, r[1] + r[3] / 2];
  function drawFileOps(ov) {
    const now = Date.now() / 1000;
    let live = false;
    for (const [k, gh] of ghosts) if (performance.now() - gh.t > 15000) ghosts.delete(k);
    for (const o of ov.fileops || []) {
      const age = Math.max(0, now - o.ts);
      if (age > LIFE) continue;
      const to = spot(o.to);
      if (!to) continue;
      live = true;
      const fade = 1 - age / LIFE, b = mid(to[0]);
      const land = o.from ? age - FLY : age;
      if (o.from) {
        const from = spot(o.from) || to, a = mid(from[0]);
        if (o.op === "move" && from[1]) {   // where it was
          const r = from[0];
          g.globalAlpha = fade; g.strokeStyle = o.colour; g.lineWidth = 1.5; g.setLineDash([4, 4]);
          g.strokeRect(r[0] + 2, r[1] + 2, Math.max(2, r[2] - 4), Math.max(2, r[3] - 4)); g.setLineDash([]);
        }
        const cx = (a[0] + b[0]) / 2, cy = (a[1] + b[1]) / 2 - Math.max(30, Math.hypot(b[0] - a[0], b[1] - a[1]) * 0.3);
        g.globalAlpha = 0.85 * fade;
        g.beginPath(); g.moveTo(a[0], a[1]); g.quadraticCurveTo(cx, cy, b[0], b[1]);
        g.strokeStyle = o.colour; g.lineWidth = 2;
        if (o.op === "copy") g.setLineDash([6, 5]);
        g.stroke(); g.setLineDash([]);
        if (land < 0) {   // the file on its way
          const t = age / FLY, e = t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2, u = 1 - e;
          const px = u * u * a[0] + 2 * u * e * cx + e * e * b[0], py = u * u * a[1] + 2 * u * e * cy + e * e * b[1];
          g.globalAlpha = 1;
          g.beginPath(); g.arc(px, py, 13, 0, Math.PI * 2); g.fillStyle = o.colour; g.fill();
          drawIcon("file", px, py, 17, "#140c0a");
        }
      }
      if (land >= 0) {
        const r = to[0];
        if (to[1]) {   // the tile itself glows
          g.globalAlpha = 0.35 * fade; g.fillStyle = o.colour; g.fillRect(r[0], r[1], r[2], r[3]);
          g.globalAlpha = fade; g.strokeStyle = o.colour; g.lineWidth = 2.5; g.strokeRect(r[0] + 1, r[1] + 1, r[2] - 2, r[3] - 2);
        }
        for (let i = 0; i < 3; i++) {
          const p = (land - i * 0.3) / 1.1;
          if (p < 0 || p > 1) continue;
          g.globalAlpha = 1 - p;
          g.beginPath(); g.arc(b[0], b[1], 10 + 40 * p, 0, Math.PI * 2); g.strokeStyle = o.colour; g.lineWidth = 3; g.stroke();
        }
        g.globalAlpha = Math.min(1, fade * 1.5);
        const bx = b[0] + 16, by = b[1] - 16;
        g.beginPath(); g.arc(bx, by, 11, 0, Math.PI * 2); g.fillStyle = pal.panel; g.fill();
        g.strokeStyle = o.colour; g.lineWidth = 1.5; g.stroke();
        drawIcon(o.op === "create" ? "write-new" : "move", bx, by, 14, o.colour);
      }
      g.globalAlpha = 1;
    }
    if (live) setTimeout(() => { dirty = true; schedule(); }, 40);
  }
  function deepestDrawn(path) {
    let best = null;
    for (const n of hits) if ((path === n.path || path.startsWith(n.path === "/" ? "/" : n.path + "/")) && (!best || n.path.length > best.path.length)) best = n;
    return best;
  }
  function hitAt(px, py) {
    for (let i = hits.length - 1; i >= 0; i--) {
      const r = screenRect(hits[i]);
      if (px >= r[0] && py >= r[1] && px <= r[0] + r[2] && py <= r[1] + r[3]) return hits[i];
    }
    return null;
  }

  // the page's SVG icons (icons.js), drawn on the canvas
  const iconCache = {};
  function iconPaths(name) {
    if (iconCache[name]) return iconCache[name];
    const src = (typeof ICONS !== "undefined" && (ICONS[name] || ICONS.start)) || "";
    const out = [], re = /<(path|circle|rect)\b([^>]*)>/g;
    let mm;
    while ((mm = re.exec(src))) {
      const at = {};
      mm[2].replace(/([\w-]+)="([^"]*)"/g, (_, k, v) => { at[k] = v; });
      const p = new Path2D();
      if (mm[1] === "path") p.addPath(new Path2D(at.d));
      else if (mm[1] === "circle") p.arc(+at.cx, +at.cy, +at.r, 0, Math.PI * 2);
      else p.rect(+at.x, +at.y, +at.width, +at.height);
      out.push({p, fill: at.fill === "currentColor"});
    }
    return (iconCache[name] = out);
  }
  function drawIcon(name, cx, cy, size, colour) {
    g.save();
    g.translate(cx - size / 2, cy - size / 2);
    g.scale(size / 24, size / 24);
    g.strokeStyle = colour; g.fillStyle = colour; g.lineWidth = 2; g.lineCap = "round"; g.lineJoin = "round";
    for (const {p, fill} of iconPaths(name)) fill ? g.fill(p) : g.stroke(p);
    g.restore();
  }

  // ---------- camera ----------
  function fitRect(rect, ms = 380) {
    const [x, y, w, h] = rect, m = 0.025;
    const k = Math.min(cw / (w * (1 + 2 * m)), ch / (h * (1 + 2 * m)));
    const b = {k, x: x + w / 2 - cw / 2 / k, y: y + h / 2 - ch / 2 / k};
    if (!ms) { cam = b; anim = null; } else anim = {a: {...cam}, b, t0: performance.now(), ms};
    dirty = true; schedule();
  }
  function zoomAt(px, py, f) {
    anim = null;
    const k = Math.max(0.2, Math.min(cam.k * f, 5e6));
    const wx = cam.x + px / cam.k, wy = cam.y + py / cam.k;
    cam = {k, x: wx - px / k, y: wy - py / k};
    dirty = true; schedule();
  }
  const targets = [];
  async function zoomTo(path, ms) {
    targets.push(path);
    try {
      // "@/devices/…" walks down from the world; any other path from This PC ("/")
      let n = world, parts = path.slice(1).split("/").filter(Boolean);
      if (path[0] !== "@") {
        await loaded(world);
        n = nodes.get("/");
        parts = path.split("/").filter(Boolean);
      }
      for (let i = 0; n && i < parts.length; i++) {
        await loaded(n);
        let next = nodes.get(join(n.path, parts[i]));
        if ((!next || !next.rect) && n.state === "done" && n.children) {
          // listed before we needed this child (past the cap, created since, or too small for a tile): list it
          // again, now asking for it (a wanted child always gets a tile)
          n.state = "idle"; n.children = null;
          await loaded(n);
          next = nodes.get(join(n.path, parts[i]));
        }
        if (!next || !next.rect) break;
        n = next;
      }
      if (n && n.rect) fitRect(n.rect, ms);
      return n;
    } finally {
      targets.splice(targets.indexOf(path), 1);
    }
  }

  // ---------- input ----------
  let drag = null;
  canvas.addEventListener("wheel", e => {
    e.preventDefault();
    const d = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY;
    const r = canvas.getBoundingClientRect();
    zoomAt(e.clientX - r.left, e.clientY - r.top, Math.exp(-d * (e.ctrlKey ? 0.01 : 0.0018)));
    hooks.onCamera && hooks.onCamera();
  }, {passive: false});
  // pointer input (mouse, touch, pen): one pointer drags, two pinch-zoom, a tap selects, a double tap/click zooms in
  const pts = new Map();
  let pinch = null, lastTap = null;
  const local = e => { const r = canvas.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
  canvas.addEventListener("pointerdown", e => {
    if (e.pointerType === "mouse" && e.button !== 0) return;
    if (e.pointerType === "mouse") { e.preventDefault(); canvas.focus(); }   // a drag pans the map; it must not select the page's text
    canvas.setPointerCapture(e.pointerId);
    pts.set(e.pointerId, local(e));
    if (pts.size === 1) drag = {x: e.clientX, y: e.clientY, cam: {...cam}, moved: false};
    else if (pts.size === 2) {
      const [a, b] = [...pts.values()];
      pinch = {d: Math.hypot(a[0] - b[0], a[1] - b[1]) || 1, k: cam.k, mid: [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]};
      drag = null;
    }
  });
  canvas.addEventListener("pointermove", e => {
    if (!pts.has(e.pointerId)) return;
    pts.set(e.pointerId, local(e));
    if (pinch && pts.size >= 2) {
      const [a, b] = [...pts.values()];
      const d = Math.hypot(a[0] - b[0], a[1] - b[1]) || 1, mid = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
      // keep the world point under the fingers' midpoint under it while scaling
      const wx = cam.x + pinch.mid[0] / cam.k, wy = cam.y + pinch.mid[1] / cam.k;
      const k = Math.max(0.2, Math.min(pinch.k * d / pinch.d, 5e6));
      cam = {k, x: wx - mid[0] / k, y: wy - mid[1] / k};
      pinch.mid = mid;
      anim = null; dirty = true; schedule(); hooks.onCamera && hooks.onCamera();
      return;
    }
    if (!drag) return;
    const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    if (Math.abs(dx) + Math.abs(dy) > (e.pointerType === "mouse" ? 4 : 10)) drag.moved = true;
    if (drag.moved) { anim = null; cam = {k: drag.cam.k, x: drag.cam.x - dx / cam.k, y: drag.cam.y - dy / cam.k}; dirty = true; schedule(); hooks.onCamera && hooks.onCamera(); }
  });
  const up = e => {
    if (!pts.has(e.pointerId)) return;
    pts.delete(e.pointerId);
    if (pinch) { if (pts.size < 2) pinch = null; drag = null; return; }   // the end of a pinch is not a tap
    if (!drag) return;
    const was = drag;
    drag = null;
    if (was.moved || e.type === "pointercancel") return;
    const [px, py] = local(e);
    const n = hitAt(px, py);
    const now = performance.now();
    if (lastTap && now - lastTap.t < 350 && Math.hypot(px - lastTap.x, py - lastTap.y) < 30) {   // double tap / click
      lastTap = null;
      if (n) { fitRect((n.dir ? n : n.parent || n).rect); hooks.onCamera && hooks.onCamera(); }
      return;
    }
    lastTap = {t: now, x: px, y: py};
    sel = n && n.info.more ? null : n;
    dirty = true; schedule();
    hooks.onSelect && hooks.onSelect(sel);
  };
  canvas.addEventListener("pointerup", up);
  canvas.addEventListener("pointercancel", up);
  // keyboard: W A S D move, Q zooms in, E zooms out; smooth while held; ignored while typing in a field
  const held = new Set();
  let lastKey = 0;
  const typing = e => e.target.closest && e.target.closest("input, textarea, select, [contenteditable]");
  window.addEventListener("keydown", e => {
    const k = e.key.toLowerCase();
    if (!"wasdqe".includes(k) || k.length !== 1 || e.ctrlKey || e.metaKey || e.altKey || typing(e)) return;
    e.preventDefault();
    if (!held.size) { lastKey = performance.now(); requestAnimationFrame(keyLoop); }
    held.add(k);
  });
  window.addEventListener("keyup", e => held.delete(e.key.toLowerCase()));
  window.addEventListener("blur", () => held.clear());
  function keyLoop(now) {
    if (!held.size) return;
    const dt = Math.min(0.2, (now - lastKey) / 1000);   // slow frames (previews decoding) must not slow the keys down
    lastKey = now;
    anim = null;
    const speed = 0.9 * Math.min(cw, ch) / cam.k;   // screens per second, whatever the zoom
    if (held.has("a")) cam.x -= speed * dt;
    if (held.has("d")) cam.x += speed * dt;
    if (held.has("w")) cam.y -= speed * dt;
    if (held.has("s")) cam.y += speed * dt;
    if (held.has("q")) zoomAt(cw / 2, ch / 2, Math.exp(1.6 * dt));
    if (held.has("e")) zoomAt(cw / 2, ch / 2, Math.exp(-1.6 * dt));
    dirty = true; schedule();
    hooks.onCamera && hooks.onCamera();
    requestAnimationFrame(keyLoop);
  }
  setInterval(() => {
    // (not while one of them is open: a server you are looking into keeps its loaded folders)
    for (const n of nodes.values()) if (n.path.startsWith("@/") && n.state === "done" && n.children
      && n.children.some(c => c.info.device) && !n.children.some(c => c.children)) reload(n);
  }, 30000);
  new ResizeObserver(() => { dirty = true; schedule(); }).observe(canvas);

  cw = canvas.clientWidth; ch = canvas.clientHeight;
  fitRect(world.rect, 0);
  return {
    zoomTo, fit: () => fitRect(world.rect), fitPC: () => zoomTo("/"),
    zoomBy: f => zoomAt(cw / 2, ch / 2, f),
    select: async path => { const n = await zoomTo(path, 0); sel = n; dirty = true; schedule(); hooks.onSelect && hooks.onSelect(n); return n; },
    selected: () => sel,
    nodeOf: path => nodes.get(path),
    rectOf: path => { const n = nodes.get(path); return n && hits.includes(n) ? screenRect(n) : null; },
    redraw: () => { dirty = true; schedule(); },
    reloadPath: path => { const n = nodes.get(path); if (n) reload(n); },
    refreshPaths,
    camera: () => ({...cam}),
    setLinks: list => { links = list || []; dirty = true; schedule(); },
    previewOf: path => previews.peek(path),
  };
}
