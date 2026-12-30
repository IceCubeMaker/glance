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
  let refs = [];    // code references the page asked for: [{from, to, dir: "out"|"in"|"all"}]
  function interesting() {
    return (hooks.interesting ? hooks.interesting() : []).concat(targets, links.map(l => l.to),
      refs.filter(r => r.dir !== "all").slice(0, 80).flatMap(r => [r.from, r.to]));
  }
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
    if (n === world) return layoutWorld(kids);
    layoutChildren(n);
  }
  // the map is This PC; servers (files over ssh) and GitHub repos (files from GitHub) sit beside it on the right as
  // folders; devices hold no files, so they are not tiles: they are round icons in a column on the left, one band per
  // kind, each tied to the PC by a line (see drawDevices)
  const DEV_AREA = [-WW * 0.34, 0, WW * 0.3, WH], AROUND = [-WW * 0.36, 0, WW * 1.76, WH];
  let devGroups = [], devNodes = [], devBands = [], devHits = [];
  function layoutDevices() {
    devNodes = []; devBands = [];
    const groups = devGroups.filter(gr => gr.path.startsWith("@/devices") && gr.items.length);
    const total = groups.reduce((s, gr) => s + Math.max(2, gr.items.length), 0);
    let y = DEV_AREA[1];
    for (const gr of groups) {
      const n = gr.items.length, x = DEV_AREA[0], w = DEV_AREA[2], h = DEV_AREA[3] * Math.max(2, n) / total;
      const head = Math.min(h * 0.18, 40), cols = Math.max(1, Math.ceil(Math.sqrt(n * w / Math.max(1, h - head))));
      const rows = Math.ceil(n / cols), cw2 = w / cols, chh = (h - head) / rows;
      devBands.push({title: gr.title, rect: [x, y, w, h]});
      gr.items.forEach((e, i) => {
        const cx2 = x + (i % cols + 0.5) * cw2, cy2 = y + head + (Math.floor(i / cols) + 0.5) * chh, s = Math.min(cw2, chh) * 0.5;
        devNodes.push({path: gr.path + "/" + e.name, name: e.name, dir: false, info: e, parent: null, rect: [cx2 - s / 2, cy2 - s / 2, s, s]});
      });
      y += h;
    }
  }
  function drawDevices() {
    devHits = [];
    const k = cam.k, edge = (0 - cam.x) * k;   // This PC's left edge on screen
    g.textBaseline = "top";
    for (const b of devBands) {
      const [x, y] = [(b.rect[0] - cam.x) * k, (b.rect[1] - cam.y) * k];
      if (y > ch || y + b.rect[3] * k < 0 || x > cw || x + b.rect[2] * k < 0) continue;
      g.font = "600 12px system-ui, sans-serif"; g.fillStyle = pal.dim;
      g.fillText(b.title.toUpperCase(), x + 4, Math.max(4, y + 4));
    }
    for (const d of devNodes) {
      const dv = d.info.device, cx2 = (d.rect[0] + d.rect[2] / 2 - cam.x) * k, cy2 = (d.rect[1] + d.rect[3] / 2 - cam.y) * k;
      const r = Math.max(7, Math.min(20, d.rect[2] * k / 2));
      if (cx2 + r < 0 || cy2 + r < 0 || cx2 - r > cw || cy2 - r > ch) continue;
      if (edge > cx2 + r) {   // its tie to the PC
        g.globalAlpha = dv.online ? 0.25 : 0.12;
        g.beginPath(); g.moveTo(cx2 + r, cy2); g.lineTo(edge, cy2); g.strokeStyle = dv.online ? pal.fg : pal.dim; g.lineWidth = 1;
        if (!dv.online) g.setLineDash([3, 4]);
        g.stroke(); g.setLineDash([]); g.globalAlpha = 1;
      }
      g.beginPath(); g.arc(cx2, cy2, r, 0, Math.PI * 2); g.fillStyle = pal.panel; g.fill();
      g.strokeStyle = dv.online ? pal.fg : pal.dim; g.lineWidth = dv.online ? 1.5 : 1; g.stroke();
      if (dv.online) { g.beginPath(); g.arc(cx2 + r * 0.72, cy2 - r * 0.72, Math.max(2.5, r * 0.18), 0, Math.PI * 2); g.fillStyle = "#a6e3a1"; g.fill(); }
      drawIcon(DEVICE_ICON[dv.kind] || "lan", cx2, cy2, r * 1.15, dv.online ? pal.fg : pal.dim);
      if (r >= 11) {
        g.font = "11px system-ui, sans-serif"; g.fillStyle = dv.online ? pal.sub : pal.dim; g.textAlign = "center";
        g.fillText(d.name.length > 16 ? d.name.slice(0, 15) + "…" : d.name, cx2, cy2 + r + 3);
        g.textAlign = "start";
      }
      devHits.push({node: d, x: cx2, y: cy2, r});
    }
  }
  function layoutWorld(kids) {
    for (const c of kids) {
      c.rect = c.path === "/" ? [0, 0, WW, WH] : c.name === "servers" ? [WW * 1.1, 0, WW * 0.3, WH * 0.46]
        : c.name === "github" ? [WW * 1.1, WH * 0.54, WW * 0.3, WH * 0.46] : null;
    }
  }
  // code references inside a project (glance/refs.py), asked once per project when one of its code folders opens:
  // they order the tiles (a file before the files it uses: top left to bottom right) and draw arrows between them
  const CODE_RE = /\.(nix|lua|py|m?js|cjs|jsx|tsx?|c|h|cc|cpp|hpp|sh|bash|html?)$/i;
  const refRoots = new Map();   // project root -> [[from, to], ...]
  const refAsked = new Set();
  function edgesUnder(path) {
    for (const [root, edges] of refRoots) if (path === root || path.startsWith(root + "/")) return edges;
    return null;
  }
  // the folder's children in layers by reference (a file above the files it uses, users first), each layer ordered
  // by where its users sit so the arrows cross little, then the files without references; null when nothing in it
  // uses anything else in it
  function refLayers(n) {
    const edges = n.children && n.dir && n.path[0] === "/" ? edgesUnder(n.path) : null;
    if (!edges || !edges.length) return null;
    const pre = n.path === "/" ? "/" : n.path + "/", byName = new Map(n.children.map(c => [c.name, c]));
    const deps = [];
    for (const [a, b] of edges) {
      if (!a.startsWith(pre) || !b.startsWith(pre)) continue;
      const ca = byName.get(a.slice(pre.length).split("/")[0]), cb = byName.get(b.slice(pre.length).split("/")[0]);
      if (ca && cb && ca !== cb) deps.push([ca, cb]);
    }
    if (!deps.length) return null;
    const depth = new Map(), part = new Set();
    for (const [a, b] of deps) { part.add(a); part.add(b); depth.set(a, 0); depth.set(b, 0); }
    for (let i = 0; i < part.size; i++) {   // longest way from a file nobody uses (bounded: cycles stop)
      let moved = false;
      for (const [a, b] of deps) if (depth.get(b) < depth.get(a) + 1 && depth.get(a) + 1 < part.size) { depth.set(b, depth.get(a) + 1); moved = true; }
      if (!moved) break;
    }
    const layers = [];
    for (const c of part) (layers[depth.get(c)] = layers[depth.get(c)] || []).push(c);
    const pos = new Map();
    layers.filter(Boolean).forEach((layer, li) => {
      const users = c => deps.filter(([a, b]) => b === c && pos.has(a)).map(([a]) => pos.get(a));
      const bary = c => { const u = users(c); return u.length ? u.reduce((p, q) => p + q, 0) / u.length : Infinity; };
      if (li) layer.sort((a, b) => bary(a) - bary(b) || b.weight - a.weight);
      else layer.sort((a, b) => b.weight - a.weight);
      layer.forEach((c, i) => pos.set(c, i / Math.max(1, layer.length - 1)));
    });
    const rest = n.children.filter(c => !part.has(c)).sort((a, b) => b.weight - a.weight);
    const out = layers.filter(Boolean);
    out.coded = out.length;   // the groups after these are the files without references
    return rest.length ? out.concat([rest]) : out;
  }
  function askRefs(n) {
    if (refAsked.has(n.path) || edgesUnder(n.path) || !(n.children || []).some(c => !c.dir && CODE_RE.test(c.name))) return;
    refAsked.add(n.path);
    fetch("/api/refs?path=" + encodeURIComponent(n.path)).then(r => r.ok ? r.json() : null).then(d => {
      if (!d || !d.edges || !d.edges.length) return;
      refRoots.set(d.root, d.edges);
      buildRefPairs();
      const keep = holdView();
      for (const m of nodes.values()) if (m.dir && m.children && m.rect && (m.path === d.root || m.path.startsWith(d.root + "/"))) {
        if (refLayers(m)) layoutTree(m);   // the project's folders: laid out again in reference order
      }
      keep();
      dirty = true; schedule();
    }).catch(() => {});
  }
  // the band above a folder's contents that holds its name (layout and drawing use the same proportions)
  function headOf(w, h) { return Math.min(h * 0.1, w * 0.12, 8 + Math.min(w, h) * 0.04); }   // big tiles: no huge bands
  // a folder's contents as a flowchart: separate boxes in rows with room between them for the lines (see drawFlow).
  // Code that uses other code in the folder comes in layers, one per row (a file above the files it uses); other
  // folders are a tree: a trunk on the left, a branch over each row. A box's area is its space on disk, as in a
  // treemap (all boxes have the same shape, so a 4x bigger file is a box twice as wide and twice as high).
  function layoutChildren(n) {
    const [x, y, w, h] = n.rect, head = headOf(w, h);
    for (const c of n.children || []) if (!(c.weight > 0)) c.rect = null;   // no space on disk: no box
    const list = (n.children || []).filter(c => c.weight > 0);
    if (!list.length) { n.flow = null; return; }
    const layers = refLayers(n);
    const groups = layers || [list.slice().sort((a, b) => b.weight - a.weight)];
    const topW = Math.sqrt(Math.max(...list.map(c => c.weight)));
    const size = c => Math.sqrt(c.weight) / topW;
    const bx = x + w * 0.01, by = y + head, bw = w * 0.98, bh = h - head - h * 0.01;
    // rows at scale s (a box is asp*s x s times its size); a row's gaps follow its own boxes, so a row of tiny files
    // does not take the room of big folders; code layers keep room for their arrows
    const rowsAt = (s, asp) => {
      const rows = [];
      groups.forEach((grp, gi) => {
        const coded = layers && gi < layers.coded;
        let row = null;
        for (const c of grp) {
          const cw2 = asp * s * size(c), chh = s * size(c);
          if (!row || row.w + row.rg + cw2 > bw - 0.5 * s) {   // a new row; its gaps follow its first (biggest) box
            const rg = coded ? 0.25 * s : 0.12 * chh;
            row = {items: [], w: -rg, h: 0, rg, coded}; rows.push(row);
          }
          row.items.push([c, cw2, chh]); row.w += row.rg + cw2; row.h = Math.max(row.h, chh);
        }
      });
      for (const r of rows) r.vg = r.coded ? 0.4 * s : Math.max(0.2 * r.h, 0.06 * s);
      return {rows, height: rows.reduce((p, r) => p + r.h + r.vg, 0) + 0.15 * s};
    };
    // every box has the same shape (so area stays size); the shape that lets the boxes fill the folder most wins
    let best = null;
    for (const asp of [1, 1.3, 1.6, 2, 2.6, 3.4]) {
      let lo = 0, hi = Math.min(bw / asp, bh);
      for (let i = 0; i < 30; i++) { const m = (lo + hi) / 2; if (rowsAt(m, asp).height <= bh) lo = m; else hi = m; }
      if (!best || lo * lo * asp > best.s * best.s * best.asp) best = {s: lo, asp};
    }
    const lo = best.s, {rows, height} = rowsAt(lo, best.asp);
    const extra = Math.min(lo * 0.15, (bh - height) / (rows.length + 1));   // spare room: a little more air between rows
    let cy = by;
    const flow = {layered: !!layers, trunk: bx + 0.25 * lo, top: by, rows: []};
    for (const r of rows) {
      cy += r.vg + extra;
      let cx = layers ? bx + (bw - r.w) / 2 : bx + 0.5 * lo;   // layers centred under each other, the tree hangs off its trunk
      for (const [c, cw2, chh] of r.items) { c.rect = [cx, cy + (r.h - chh) / 2, cw2, chh]; cx += cw2 + r.rg; }
      flow.rows.push({y: cy, h: r.h, vg: r.vg + extra, items: r.items.map(i => i[0])});
      cy += r.h;
    }
    n.flow = flow;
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
  // the tile in the middle of the view stays where it is on screen while the layout changes under it: call before,
  // then call what it returns after
  function holdView() {
    const anchor = deepestAt(cw / 2, ch / 2), before = anchor && screenRect(anchor);
    return () => {
      if (!anchor || !before || !anchor.rect) return;
      const k = before[2] / anchor.rect[2];
      cam = {k, x: anchor.rect[0] - before[0] / k, y: anchor.rect[1] - before[1] / k};
    };
  }
  function relayout(n, d) {
    const keep = holdView();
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
    keep();   // the tile in the middle stays where it was on screen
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
    if (n === world) layoutWorld(n.children);
    else {
      layoutChildren(n);
    }
    for (const c of n.children) if (c.children && c.rect) layoutTree(c);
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
  // `changed`: files written since the last call, whose previews are out of date (only those: forgetting every touched
  // file's preview on every refresh made previewed tiles blink to their plain fill every 2 s while they reloaded)
  function refreshPaths(paths, fresh = [], changed = []) {
    const stale = new Set();
    for (const p of fresh) chased.delete(p);
    for (const p of changed) previews.forget(p);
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
    drawDevices();
    drawTrails(ov);
    drawTalks(ov);
    drawLinks();
    drawRefs();
    drawTriggers(ov);
    drawFileOps(ov);
    // each agent is the icon of what it is doing now, in its colour, on the tile of the file it is at; agents
    // that are not working sit dimmed where they stopped
    let moving = false;
    for (const c of ov.cursors || []) {
      const n = placeOf(c.path);
      if (!n) continue;
      const r = screenRect(n);
      const at = glide(c.id, n);   // it glides from place to place (with a trail) instead of jumping
      moving = moving || at.moving;
      let cx = (at.x - cam.x) * cam.k, cy = (at.y - cam.y) * cam.k;
      if (at.trail.length > 1) {
        const pts = at.trail.map(p => [(p.x - cam.x) * cam.k, (p.y - cam.y) * cam.k]).concat([[cx, cy]]);
        for (let i = 1; i < pts.length; i++) {
          const f = i / pts.length;
          g.globalAlpha = 0.55 * f * (c.idle ? 0.6 : 1);
          g.beginPath(); g.moveTo(pts[i - 1][0], pts[i - 1][1]); g.lineTo(pts[i][0], pts[i][1]);
          g.strokeStyle = c.colour; g.lineWidth = 1 + 7 * f; g.lineCap = "round"; g.stroke();
        }
        g.globalAlpha = 1; g.lineCap = "butt";
      }
      if (cx < 0 || cy < 0 || cx > cw || cy > ch) {   // off screen: a working agent is held at the edge, pointing to where it is
        if (c.idle) continue;
        const ex = Math.max(24, Math.min(cw - 24, cx)), ey = Math.max(24, Math.min(ch - 24, cy)), ang = Math.atan2(cy - ey, cx - ex);
        g.save(); g.translate(ex, ey); g.rotate(ang); g.globalAlpha = c.idle ? 0.55 : 1;
        g.beginPath(); g.moveTo(22, 0); g.lineTo(14, -6); g.lineTo(14, 6); g.closePath(); g.fillStyle = c.colour; g.fill();
        g.restore();
        cx = ex; cy = ey;
      }
      // its subagents: a small dot each where that subagent works, on a dashed leash from its parent (flowing out
      // while it runs, faded once it reported back); a reviewer has a double ring
      (c.subs || []).forEach((sb, i) => {
        const m = sb.path && placeOf(sb.path);
        let sx = cx, sy = cy;
        if (m) { const q = screenRect(m); sx = q[0] + q[2] / 2; sy = q[1] + q[3] / 2; }
        if (!m || Math.hypot(sx - cx, sy - cy) < 30) {   // nowhere of its own yet: beside its parent
          const a = -Math.PI / 4 + i * Math.PI / 3.5;
          sx = cx + 46 * Math.cos(a); sy = cy + 46 * Math.sin(a);
        }
        g.globalAlpha = sb.active ? 0.9 : 0.35;
        g.beginPath(); g.moveTo(cx, cy); g.lineTo(sx, sy);
        g.strokeStyle = c.colour; g.lineWidth = 1.5; g.setLineDash([4, 4]); g.lineDashOffset = sb.active ? -performance.now() / 60 : 0;
        g.stroke(); g.setLineDash([]); g.lineDashOffset = 0;
        if (sb.role === "review") { g.beginPath(); g.arc(sx, sy, 14, 0, Math.PI * 2); g.stroke(); }
        g.beginPath(); g.arc(sx, sy, 11, 0, Math.PI * 2); g.fillStyle = pal.bg; g.fill(); g.stroke();
        drawIcon(sb.icon || "delegate", sx, sy, 14, c.colour);
      });
      g.globalAlpha = c.idle ? 0.55 : 1;
      if (!c.idle) {   // a slow pulse so it is findable on a busy map
        g.beginPath(); g.arc(cx, cy, 19 + 2.5 * Math.sin(performance.now() / 250), 0, Math.PI * 2); g.strokeStyle = c.colour; g.lineWidth = 2; g.stroke();
      }
      g.beginPath(); g.arc(cx, cy, 16, 0, Math.PI * 2); g.fillStyle = pal.bg; g.fill();
      g.strokeStyle = c.colour; g.lineWidth = 1.5; g.stroke();
      drawIcon(c.asleep ? "sleep" : c.icon || "start", cx, cy, 22, c.colour);   // asleep: its icon is a Z
      if (c.label) {   // the task it is on
        g.font = "600 11px system-ui, sans-serif"; g.textBaseline = "middle";
        const tw = g.measureText(c.label).width + 8;
        g.fillStyle = c.colour; g.fillRect(cx - tw / 2, cy - 36, tw, 15);
        g.fillStyle = "#140c0a"; g.fillText(c.label, cx - tw / 2 + 4, cy - 28);
      }
      g.globalAlpha = 1;
      if (!c.idle) drawCommands(c, cx, cy);
      if (!c.idle && c.seeing && r[2] >= 200 && r[3] >= 120) drawSeeing(c, cx, cy);
      if (!c.idle && c.thought && c.thought.text && r[2] >= 240 && r[3] >= 120) drawThought(c, cx, cy);
    }
    if (moving) { dirty = true; schedule(); }   // every frame while one glides
    else if ((ov.cursors || []).some(c => !c.idle)) setTimeout(() => { dirty = true; schedule(); }, 60);
    if (sel) {
      const r = screenRect(sel);
      if (r) { g.strokeStyle = pal.fg; g.lineWidth = 2; g.setLineDash([5, 4]); g.strokeRect(r[0] + 1, r[1] + 1, r[2] - 2, r[3] - 2); g.setLineDash([]); }
    }
  }
  // where each agent's dot is (world units): it eases to a new place instead of jumping, taking half the time since
  // its last move (at least 0.12 s, at most 0.7 s), so an agent hopping between many files is still followed; the
  // last 0.45 s of its way stay behind it as a fading trail
  const motion = new Map();
  function glide(id, n) {
    const now = performance.now(), tx = n.rect[0] + n.rect[2] / 2, ty = n.rect[1] + n.rect[3] / 2;
    let m = motion.get(id);
    if (!m) { m = {fx: tx, fy: ty, tx, ty, t0: now, dur: 0, last: now - 1e4, trail: []}; motion.set(id, m); }
    const pos = () => {
      const t = m.dur ? Math.min(1, (now - m.t0) / m.dur) : 1, e = 1 - Math.pow(1 - t, 3);
      return [m.fx + (m.tx - m.fx) * e, m.fy + (m.ty - m.fy) * e];
    };
    if (m.tx !== tx || m.ty !== ty) {   // a new place: from where it is right now
      [m.fx, m.fy] = pos();
      m.tx = tx; m.ty = ty;
      m.dur = Math.max(120, Math.min(700, (now - m.last) * 0.5));
      m.t0 = now; m.last = now;
    }
    const [x, y] = pos(), going = now - m.t0 < m.dur;
    const lastPt = m.trail[m.trail.length - 1];
    if (going && (!lastPt || lastPt.x !== x || lastPt.y !== y)) m.trail.push({x, y, t: now});
    while (m.trail.length && now - m.trail[0].t > 450) m.trail.shift();
    return {x, y, moving: going || m.trail.length > 0, trail: m.trail};
  }
  // an agent's commands: the command line in a terminal box beside it (its colour while running with the seconds
  // it takes, then green / red as it ended, fading), and a dotted line to where each program it runs lives on disk,
  // with the run icon there (flowing while it runs)
  function drawCommands(c, cx, cy) {
    (c.cmds || []).slice(-2).forEach((k, i) => {
      g.globalAlpha = Math.max(0, Math.min(1, k.fade));
      for (const p of k.progs) {
        const n = placeOf(p);
        if (!n) continue;
        const q = screenRect(n), px = q[0] + q[2] / 2, py = q[1] + q[3] / 2;
        if (Math.hypot(px - cx, py - cy) < 24) continue;
        g.beginPath(); g.moveTo(cx, cy); g.lineTo(px, py);
        g.strokeStyle = c.colour; g.lineWidth = 1.25; g.setLineDash([2, 5]); g.lineDashOffset = k.running ? performance.now() / 40 : 0;
        g.stroke(); g.setLineDash([]); g.lineDashOffset = 0;
        g.beginPath(); g.arc(px, py, 9, 0, Math.PI * 2); g.fillStyle = pal.bg; g.fill(); g.stroke();
        drawIcon("run", px, py, 12, c.colour);
      }
      const line = "$ " + (k.cmd.length > 48 ? k.cmd.slice(0, 47) + "…" : k.cmd);
      const secs = k.running && k.secs >= 3 ? "  " + Math.round(k.secs) + " s" : "";
      g.font = "11px ui-monospace, monospace"; g.textBaseline = "middle";
      const tw = g.measureText(line + secs).width + 12, bx = cx + 24, by = cy + 20 + i * 22;
      g.fillStyle = pal.bg; g.fillRect(bx, by, tw, 18);
      g.strokeStyle = k.running ? c.colour : k.ok ? "#a6e3a1" : "#f38ba8"; g.lineWidth = 1.5; g.strokeRect(bx, by, tw, 18);
      g.fillStyle = pal.fg; g.fillText(line, bx + 6, by + 9.5);
      if (secs) { g.fillStyle = pal.dim; g.fillText(secs, bx + 6 + g.measureText(line).width, by + 9.5); }
    });
    g.globalAlpha = 1;
  }
  // zoomed in on an agent: what it is looking at, beside it on the left (the picture file it opened, or the
  // screenshot of the screen it looked at; a screen without a picture shows the screen icon)
  const seenImages = new Map();
  function seenImage(url) {
    if (!seenImages.has(url)) {
      if (seenImages.size > 30) seenImages.clear();
      const img = new Image(), rec = {img, ok: false};
      img.onload = () => { rec.ok = true; dirty = true; schedule(); };
      img.onerror = () => { rec.failed = true; };
      img.src = url;
      seenImages.set(url, rec);
    }
    return seenImages.get(url);
  }
  function drawSeeing(c, cx, cy) {
    const sn = c.seeing, rec = sn.url ? seenImage(sn.url) : null, pic = rec && rec.ok;
    const iw = pic ? rec.img.naturalWidth : 4, ih = pic ? rec.img.naturalHeight : 3;
    const k = Math.min(280 / iw, 190 / ih, pic ? 4 : Infinity), w = Math.round(iw * k), h = Math.round(ih * k), head = 18;
    let bx = cx - 34 - w, by = cy - (h + head) / 2;
    bx = Math.max(4, Math.min(bx, cw - w - 4)); by = Math.max(4, Math.min(by, ch - h - head - 4));
    g.strokeStyle = c.colour; g.lineWidth = 1.5;
    g.beginPath(); g.moveTo(cx - 18, cy); g.lineTo(bx + w, by + head + h / 2); g.setLineDash([3, 3]); g.stroke(); g.setLineDash([]);
    g.fillStyle = pal.panel; g.fillRect(bx, by, w, h + head); g.strokeRect(bx, by, w, h + head);
    drawIcon(sn.kind === "screen" ? "pc" : "review", bx + 10, by + head / 2, 12, c.colour);
    g.font = "11px system-ui, sans-serif"; g.textBaseline = "middle"; g.fillStyle = pal.fg;
    let label = "sees " + sn.label;
    while (label.length > 4 && g.measureText(label).width > w - 26) label = label.slice(0, -2) + "…";
    g.fillText(label, bx + 20, by + head / 2 + 0.5);
    if (pic) g.drawImage(rec.img, bx, by + head, w, h);
    else {
      drawIcon(sn.kind === "screen" ? "pc" : "review", bx + w / 2, by + head + h / 2 - 8, 36, pal.dim);
      g.fillStyle = pal.dim; g.textAlign = "center";
      g.fillText(rec && !rec.failed ? "loading…" : "no picture of it", bx + w / 2, by + head + h - 14);
      g.textAlign = "start";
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
    if (n === world) {   // no box of its own: This PC is the map (and servers beside it)
      if (n.children) {
        drawWorldLinks();
        for (const c of n.children) drawNode(c, depth, ov);
      }
      else if (n.state === "idle") load(n);
      return;
    }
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
    const rad = Math.min(10, w * 0.06, h * 0.08);   // flowchart boxes: rounded corners
    g.fillStyle = t ? mix(base, cl[0], 0.6) : base;
    g.beginPath(); g.roundRect(x, y, w, h, rad); g.fill();
    if (cl && cl.length > 1 && w > 4 && h > 4) {
      g.save(); g.beginPath(); g.roundRect(x, y, w, h, rad); g.clip();
      const step = Math.max(6, Math.min(16, Math.min(w, h) / 4));
      for (let k = 0, d = -h; d < w; k++, d += step) {
        g.beginPath(); g.moveTo(x + d, y + h); g.lineTo(x + d + h, y); g.strokeStyle = mix(base, cl[k % cl.length], 0.6); g.lineWidth = step / 2; g.stroke();
      }
      g.restore();
    }
    if (w > 3 && h > 3) { g.strokeStyle = mix(base, pal.fg, 0.18); g.lineWidth = 1; g.beginPath(); g.roundRect(x + 0.5, y + 0.5, w - 1, h - 1, rad); g.stroke(); }
    // a device, server or repo: its kind's icon in the middle; offline ones dimmed
    const dv = n.info.device;
    if (dv && w > 18 && h > 18 && !(n.dir && n.children && w > 50 && h > 34)) {   // not once a server is open
      const sz = Math.min(44, w * 0.42, h * 0.42);
      drawIcon(DEVICE_ICON[dv.kind] || "lan", x + w / 2, y + h / 2 + (h > 50 ? 6 : 0), sz, dv.online ? pal.fg : pal.dim);
    }
    // a folder opens into its contents once they get room to be read; its name sits in the header band the
    // layout keeps free above them (same proportions as setChildren)
    const head = headOf(w, h);
    const open = n.dir && n.children && w > 80 && h > 50;
    if (open) {
      drawFlow(n);
      drawRefsIn(n);
      for (const c of n.children) drawNode(c, depth + 1, ov);
      if (n.path[0] === "/") askRefs(n);   // a code folder on screen: which of its files use which
    }
    else if (n.dir && !n.children && n.state === "idle" && w > 80 && h > 50) load(n);
    // activity inside a folder too small (or not yet loaded) to show it: one dot per agent colour
    if (n.dir && !open && w > 10 && h > 8) {
      const cols = ov.anc.get(n.path);
      if (cols) [...cols].slice(0, 6).forEach((c, i) => { g.beginPath(); g.arc(x + w - 6 - i * 8, y + 6, 3, 0, Math.PI * 2); g.fillStyle = c; g.fill(); });
    }
    // an open folder whose band is too thin gets its name on a backed label over its contents (drawn after them,
    // so where nested folders share a corner only the outer name shows); below 10 px a name is noise
    const pill = open && head * 0.85 < 11;
    const fs = pill ? 11 : open ? Math.min(16, head * 0.85) : Math.min(15, h * 0.4, w / 5.5);   // flowchart boxes: names fit smaller boxes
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
    // a program (bin/ folders): may the selected agent run it? green = allowed, yellow = ask first, red crossed = never
    const rr = ov.runRules;
    if (rr && n.info.exec && w > 22 && h > 16) {
      const m = rr.programs[n.name] || (rr.default !== "allow" ? rr.default : null);
      if (m) {
        const col = m === "allow" ? "#a6e3a1" : m === "ask" ? "#f9e2af" : "#f38ba8", sz = Math.min(16, h * 0.5, w * 0.4);
        const ix = x + w - sz / 2 - 3, iy = y + h - sz / 2 - 3;
        drawIcon("run", ix, iy, sz, col);
        if (m === "deny") { g.beginPath(); g.moveTo(ix - sz / 2, iy + sz / 2); g.lineTo(ix + sz / 2, iy - sz / 2); g.strokeStyle = col; g.lineWidth = 2; g.stroke(); }
      }
    }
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
  // the lines of an open folder's flowchart (see layoutChildren): a tree folder gets a trunk down its left side and
  // a branch over each row with a short drop into every box; a layered code folder gets its arrows from drawRefsIn
  function drawFlow(n) {
    const f = n.flow, k = cam.k;
    if (!f || f.layered) return;
    const X = v => (v - cam.x) * k, Y = v => (v - cam.y) * k;
    g.strokeStyle = pal.sub; g.lineWidth = 1; g.globalAlpha = 0.35;
    g.beginPath();
    let lowest = null;
    for (const r of f.rows) {   // only to boxes big enough to be drawn (see drawNode), only where there is room
      const by = Y(r.y - r.vg / 2);
      const shown = r.items.filter(c => c.rect && c.rect[2] * k >= 5 && c.rect[3] * k >= 5);
      if (!shown.length || r.vg * k < 6) continue;
      const xs = shown.map(c => X(c.rect[0] + c.rect[2] / 2));
      g.moveTo(X(f.trunk), by); g.lineTo(Math.max(...xs), by);
      for (const c of shown) { const cx = X(c.rect[0] + c.rect[2] / 2); g.moveTo(cx, by); g.lineTo(cx, Y(c.rect[1])); }
      lowest = by;
    }
    if (lowest != null) { g.moveTo(X(f.trunk), Y(f.top)); g.lineTo(X(f.trunk), lowest); }
    g.stroke(); g.globalAlpha = 1;
  }
  // This PC tied to the servers and GitHub beside it (devices tie in from the left, see drawDevices)
  function drawWorldLinks() {
    const pc = nodes.get("/"), a = pc && screenRect(pc);
    if (!a) return;
    g.strokeStyle = pal.sub; g.lineWidth = 1.5; g.globalAlpha = 0.45;
    for (const c of world.children) {
      if (c === pc || !c.rect) continue;
      const b = screenRect(c), sx = a[0] + a[2], sy = b[1] + b[3] / 2, ex = b[0];
      if (ex <= sx) continue;
      g.beginPath(); g.moveTo(sx, sy); g.lineTo(ex - 6, sy); g.stroke();
      g.beginPath(); g.moveTo(ex, sy); g.lineTo(ex - 8, sy - 4.5); g.lineTo(ex - 8, sy + 4.5); g.closePath(); g.fillStyle = pal.sub; g.fill();
    }
    g.globalAlpha = 1;
  }
  // where a path really is on screen: its own tile even when too small to draw (a folder's middle is usually some
  // other file), else its nearest laid-out folder (may be off screen)
  function placeOf(path) {
    const dn = path[0] === "@" && devNodes.find(d => d.path === path);
    if (dn) return dn;   // a device's round icon
    for (let q = path; q;) {
      const n = nodes.get(q);
      if (n && n.rect && n !== world) return n;   // (devices and repos are not on the map: no place)
      if (q === "/") break;
      q = q.slice(0, q.lastIndexOf("/")) || "/";
    }
    return deepestDrawn(path);
  }
  function centre(path) {
    const n = placeOf(path);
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
        const n = placeOf(p);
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
  // code references: an arrow from the file that imports / requires / includes to the file it uses. The selected
  // file's own: what it uses in blue, what uses it in yellow; a selected folder's: all of them, faint
  const REF_COLOUR = {out: "#89b4fa", in: "#f9e2af"};
  // without clicking: an arrow between every two file boxes where one uses the other, once both are big enough on
  // screen to read (across the border between them, arrowhead in the used file)
  function border(r, tx, ty) {   // where the line from the box's middle towards (tx, ty) leaves the box
    const cx2 = r[0] + r[2] / 2, cy2 = r[1] + r[3] / 2, dx = tx - cx2, dy = ty - cy2;
    const s = Math.min(dx ? Math.abs(r[2] / 2 / dx) : Infinity, dy ? Math.abs(r[3] / 2 / dy) : Infinity);
    return [cx2 + dx * s, cy2 + dy * s];
  }
  // code references as flowchart arrows, only ever between boxes side by side in one open folder: a reference
  // between two files deep in different sub-folders is drawn once between those sub-folders, thicker the more there
  // are (zoom into a folder to see the references inside it). They are drawn with their folder, under its boxes, so
  // an arrow past a box goes behind it. Arrows leave the bottom of the user and enter the top of the used box, ports
  // spread along the edges so they do not pile up in one point.
  let refPairs = new Map();   // folder -> [{a, b, count}]: its children a and b, a uses b
  function buildRefPairs() {
    const pairs = new Map();
    for (const edges of refRoots.values()) for (const [from, to] of edges) {
      const fa = from.split("/"), ta = to.split("/");
      let i = 0;
      while (i < fa.length && i < ta.length && fa[i] === ta[i]) i++;
      if (i >= fa.length || i >= ta.length) continue;
      const key = fa.slice(0, i + 1).join("/") + "\n" + ta.slice(0, i + 1).join("/");
      pairs.set(key, (pairs.get(key) || 0) + 1);
    }
    refPairs = new Map();
    for (const [key, count] of pairs) {
      const [a, b] = key.split("\n"), parent = a.slice(0, a.lastIndexOf("/")) || "/";
      (refPairs.get(parent) || refPairs.set(parent, []).get(parent)).push({a, b, count});
    }
  }
  function drawRefsIn(n) {
    const pairs = refPairs.get(n.path);
    if (!pairs) return;
    const big = r => r && r[2] >= 16 && r[3] >= 12;
    const list = [];
    for (const p of pairs) {
      const na = nodes.get(p.a), nb = nodes.get(p.b), ra = na && screenRect(na), rb = nb && screenRect(nb);
      if (big(ra) && big(rb)) list.push({count: p.count, a: p.a, b: p.b, ra, rb});
    }
    if (!list.length) return;
    const cx = r => r[0] + r[2] / 2;
    const outs = new Map(), ins = new Map();
    for (const e of list) {
      (outs.get(e.a) || outs.set(e.a, []).get(e.a)).push(e);
      (ins.get(e.b) || ins.set(e.b, []).get(e.b)).push(e);
    }
    for (const es of outs.values()) es.sort((p, q) => cx(p.rb) - cx(q.rb)).forEach((e, i) => { e.ox = e.ra[0] + e.ra[2] * (i + 1) / (es.length + 1); });
    for (const es of ins.values()) es.sort((p, q) => cx(p.ra) - cx(q.ra)).forEach((e, i) => { e.ix = e.rb[0] + e.rb[2] * (i + 1) / (es.length + 1); });
    for (const e of list) {
      const {ra, rb} = e, down = rb[1] >= ra[1] + ra[3] - 1;
      let a, b, c1, c2, ang;
      if (down) {   // the usual way: down to the next layer
        a = [e.ox, ra[1] + ra[3]]; b = [e.ix, rb[1] - 7];
        const d = Math.max(18, (b[1] - a[1]) * 0.5);
        c1 = [a[0], a[1] + d]; c2 = [b[0], b[1] - d]; ang = Math.PI / 2;
      } else {      // same row or back up (a cycle): side to side
        const right = cx(rb) >= cx(ra);
        a = [right ? ra[0] + ra[2] : ra[0], ra[1] + ra[3] / 2]; b = [right ? rb[0] - 7 : rb[0] + rb[2] + 7, rb[1] + rb[3] / 2];
        const d = Math.max(24, Math.abs(b[0] - a[0]) * 0.5) * (right ? 1 : -1);
        c1 = [a[0] + d, a[1]]; c2 = [b[0] - d, b[1]]; ang = right ? 0 : Math.PI;
      }
      const lw = 1.3 + Math.log2(e.count) * 0.9;
      g.globalAlpha = 0.5; g.strokeStyle = pal.bg; g.lineWidth = lw + 3;   // a dark halo: readable over file previews
      g.beginPath(); g.moveTo(...a); g.bezierCurveTo(...c1, ...c2, ...b); g.stroke();
      g.globalAlpha = 0.85; g.strokeStyle = pal.sub; g.lineWidth = lw;
      g.beginPath(); g.moveTo(...a); g.bezierCurveTo(...c1, ...c2, ...b); g.stroke();
      g.save(); g.translate(b[0] + Math.cos(ang) * 7, b[1] + Math.sin(ang) * 7); g.rotate(ang);
      g.beginPath(); g.moveTo(0, 0); g.lineTo(-8 - lw, -4 - lw / 2); g.lineTo(-8 - lw, 4 + lw / 2); g.closePath(); g.fillStyle = pal.sub; g.fill();
      g.restore();
      if (e.count > 1) {   // how many references this one arrow stands for
        const m = down ? [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2] : [(a[0] + b[0]) / 2, a[1]];
        g.font = "600 10px system-ui, sans-serif"; g.textAlign = "center"; g.textBaseline = "middle";
        const tw = g.measureText(e.count).width + 8;
        g.globalAlpha = 1; g.fillStyle = pal.bg; g.beginPath(); g.roundRect(m[0] - tw / 2, m[1] - 7, tw, 14, 7); g.fill();
        g.fillStyle = pal.sub; g.fillText(e.count, m[0], m[1]); g.textAlign = "start";
      }
    }
    g.globalAlpha = 1;
  }
  function drawRefs() {
    for (const r of refs) {
      const a = centre(r.from), b = centre(r.to);
      if (!a || !b) continue;
      const d = Math.hypot(b[0] - a[0], b[1] - a[1]);
      if (d < 14) continue;   // both inside one small tile: nothing to point at
      const colour = REF_COLOUR[r.dir] || pal.sub, m = [(a[0] + b[0]) / 2 - (b[1] - a[1]) * 0.12, (a[1] + b[1]) / 2 + (b[0] - a[0]) * 0.12];
      const ang = Math.atan2(b[1] - m[1], b[0] - m[0]), tip = [b[0] - Math.cos(ang) * 6, b[1] - Math.sin(ang) * 6];
      g.globalAlpha = r.dir === "all" ? 0.4 : 0.9;
      g.beginPath(); g.moveTo(a[0], a[1]); g.quadraticCurveTo(m[0], m[1], tip[0], tip[1]);
      g.strokeStyle = colour; g.lineWidth = r.dir === "all" ? 1.2 : 2; g.stroke();
      g.save(); g.translate(tip[0], tip[1]); g.rotate(ang);   // arrowhead: which way the reference goes
      g.beginPath(); g.moveTo(2, 0); g.lineTo(-7, -4.5); g.lineTo(-7, 4.5); g.closePath(); g.fillStyle = colour; g.fill();
      g.restore();
      g.globalAlpha = 1;
    }
  }
  // file triggers: a faint dashed wire from each watched file or folder (lightning badge) to the agent it wakes;
  // when one fires, a spark runs along it: first from the agent that changed the file (if one did) to the file, then
  // from the file to the agent it triggers, and the file flashes
  const along = (a, m, b, t) => { const u = 1 - t; return [u * u * a[0] + 2 * u * t * m[0] + t * t * b[0], u * u * a[1] + 2 * u * t * m[1] + t * t * b[1]]; };
  const bend = (a, b) => [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2 - Math.max(24, Math.hypot(b[0] - a[0], b[1] - a[1]) * 0.18)];
  function drawTriggers(ov) {
    for (const w of ov.wires || []) {
      const a = centre(w.path), b = w.to && centre(w.to);
      if (!a) continue;
      if (b && Math.hypot(b[0] - a[0], b[1] - a[1]) > 20) {
        const m = bend(a, b);
        g.globalAlpha = w.on ? 0.4 : 0.15;
        g.beginPath(); g.moveTo(a[0], a[1]); g.quadraticCurveTo(m[0], m[1], b[0], b[1]);
        g.strokeStyle = w.colour; g.lineWidth = 1.5; g.setLineDash([3, 6]); g.stroke(); g.setLineDash([]);
      }
      g.globalAlpha = w.on ? 1 : 0.45;
      g.beginPath(); g.arc(a[0] - 10, a[1] - 10, 8, 0, Math.PI * 2); g.fillStyle = pal.bg; g.fill();
      g.strokeStyle = w.colour; g.lineWidth = 1.5; g.stroke();
      drawIcon("trigger", a[0] - 10, a[1] - 10, 11, w.colour);
      if (b && Math.hypot(b[0] - a[0], b[1] - a[1]) > 90) {   // the signal's name where the wire leaves
        g.font = "10px ui-monospace, monospace"; g.textBaseline = "middle"; g.fillStyle = w.colour;
        g.fillText(w.signal, a[0] + 2, a[1] - 10);
      }
      g.globalAlpha = 1;
    }
    let live = false;
    for (const sp of ov.sparks || []) {
      const f = centre(sp.file) || centre(sp.path), b = sp.to && centre(sp.to);
      if (!f) continue;
      live = true;
      const by = sp.from && centre(sp.from), lead = by ? 0.8 : 0;
      const dot = (p, colour) => {
        g.beginPath(); g.arc(p[0], p[1], 9, 0, Math.PI * 2); g.fillStyle = colour; g.globalAlpha = 0.3; g.fill();
        g.beginPath(); g.arc(p[0], p[1], 5, 0, Math.PI * 2); g.globalAlpha = 1; g.fill();
      };
      if (by && sp.age < lead) {   // the change: from the agent that made it to the file
        const m = bend(by, f);
        g.globalAlpha = 0.7; g.beginPath(); g.moveTo(by[0], by[1]); g.quadraticCurveTo(m[0], m[1], f[0], f[1]);
        g.strokeStyle = sp.fromColour; g.lineWidth = 2; g.stroke();
        dot(along(by, m, f, sp.age / lead), sp.fromColour);
      }
      const t = (sp.age - lead) / 1.0;
      if (t >= 0) {
        for (let i = 0; i < 2; i++) {   // the file flashes as it fires
          const p = (sp.age - lead - i * 0.3) / 1.2;
          if (p < 0 || p > 1) continue;
          g.globalAlpha = 1 - p; g.beginPath(); g.arc(f[0], f[1], 8 + 30 * p, 0, Math.PI * 2);
          g.strokeStyle = sp.colour; g.lineWidth = 3; g.stroke();
        }
        if (b && t <= 1) {   // ... and wakes its agent
          const m = bend(f, b);
          g.globalAlpha = 0.85; g.beginPath(); g.moveTo(f[0], f[1]); g.quadraticCurveTo(m[0], m[1], b[0], b[1]);
          g.strokeStyle = sp.colour; g.lineWidth = 2; g.stroke();
          dot(along(f, m, b, t), sp.colour);
        }
      }
      g.globalAlpha = 1;
    }
    if (live) setTimeout(() => { dirty = true; schedule(); }, 40);
  }
  // a repo's clones and references: a curve from the repo to each place, the place's icon where it ends
  function drawLinks() {
    for (const l of links) {
      const a = centre(l.from), b = centre(l.to);
      if (!b) continue;
      if (a) {   // (a repo picked in the devices dock has no place on the map: only the places it points to are marked)
        const mx = (a[0] + b[0]) / 2, my = (a[1] + b[1]) / 2 - Math.max(30, Math.hypot(b[0] - a[0], b[1] - a[1]) * 0.2);
        g.beginPath(); g.moveTo(a[0], a[1]); g.quadraticCurveTo(mx, my, b[0], b[1]);
        g.strokeStyle = l.colour; g.lineWidth = 2; g.globalAlpha = 0.85;
        if (l.dashed) g.setLineDash([6, 5]);
        g.stroke(); g.setLineDash([]); g.globalAlpha = 1;
      }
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
    if (n && n.rect) return [screenRect(n), true];
    const gh = ghosts.get(path);
    if (gh) { const [x, y, w, h] = gh.rect; return [[(x - cam.x) * cam.k, (y - cam.y) * cam.k, w * cam.k, h * cam.k], true]; }
    const d = placeOf(path);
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
    for (const d of devHits) if (Math.hypot(px - d.x, py - d.y) <= d.r + 3) return d.node;   // a device's round icon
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
    const dn = devNodes.find(d => d.path === path);
    if (dn) {   // a device: its band, with it in the middle
      const s = Math.max(dn.rect[2] * 6, DEV_AREA[2] * 0.6);
      fitRect([dn.rect[0] + dn.rect[2] / 2 - s / 2, dn.rect[1] + dn.rect[3] / 2 - s / 2, s, s], ms);
      return dn;
    }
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
    zoomAt(e.clientX - r.left, e.clientY - r.top, Math.exp(-d * (e.ctrlKey ? 0.01 : 0.003)));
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
    const speed = 1.3 * Math.min(cw, ch) / cam.k;   // screens per second, whatever the zoom
    if (held.has("a")) cam.x -= speed * dt;
    if (held.has("d")) cam.x += speed * dt;
    if (held.has("w")) cam.y -= speed * dt;
    if (held.has("s")) cam.y += speed * dt;
    if (held.has("q")) zoomAt(cw / 2, ch / 2, Math.exp(2.3 * dt));
    if (held.has("e")) zoomAt(cw / 2, ch / 2, Math.exp(-2.3 * dt));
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
  fitRect(AROUND, 0);   // opens on everything: devices (left), This PC, servers and repos (right)
  return {
    zoomTo, fit: () => fitRect(AROUND), fitPC: () => fitRect(world.rect),
    setDevices: groups => { devGroups = groups || []; layoutDevices(); dirty = true; schedule(); },
    isDevice: path => devNodes.some(d => d.path === path),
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
    setRefs: list => { refs = list || []; dirty = true; schedule(); },
    previewOf: path => previews.peek(path),
  };
}
