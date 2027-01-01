function createPreviews(redraw) {
  const cache = new Map();
  const queue = [];
  const MAX = 160;
  const AT_ONCE = 3;
  const TEXT_TTL = 8000;
  let busy = 0;

  const keyOf = (n) =>
    n.path + "|" + (n.info.size || 0) + "|" + (n.info.used || 0);
  const okFetch = async (url) => {
    const r = await fetch(url);
    if (!r.ok)
      throw new Error(
        (await r.json().catch(() => ({}))).error || "cannot show",
      );
    return r;
  };

  function want(n) {
    const key = keyOf(n);
    let e = cache.get(n.path);
    if (
      e &&
      e.key === key &&
      !(
        e.kind === "text" &&
        e.state === "done" &&
        performance.now() - e.t > TEXT_TTL
      )
    ) {
      cache.delete(n.path);
      cache.set(n.path, e);
      return e.state === "done" ? e : e.prev || null;
    }
    if (e && e.state === "loading") return e.prev || null;
    const stale = e && e.state === "done" ? e : (e && e.prev) || null;
    e = { key, state: "queued", path: n.path, prev: stale };
    cache.set(n.path, e);
    queue.push(e);
    pump();
    while (cache.size > MAX) cache.delete(cache.keys().next().value);
    return stale;
  }

  function pump() {
    while (busy < AT_ONCE && queue.length) {
      const e = queue.shift();
      if (cache.get(e.path) !== e) continue;
      busy++;
      e.state = "loading";
      load(e)
        .then(
          () => {
            e.state = "done";
          },
          (err) => {
            e.state = "done";
            e.kind = "none";
            e.error = String(err.message || err);
            if (e.prev && e.prev.kind !== "none") {
              e.kind = e.prev.kind;
              e.lines = e.prev.lines;
              e.marks = e.prev.marks;
              e.img = e.prev.img;
            }
          },
        )
        .finally(() => {
          e.prev = null;
          e.t = performance.now();
          busy--;
          redraw();
          pump();
        });
    }
  }

  async function load(e) {
    const q = "?path=" + encodeURIComponent(e.path);
    const r = await fetch("/api/preview" + q);
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "cannot show");
    e.kind = d.kind;
    if (d.kind === "text") {
      e.lines = d.lines;
      e.truncated = d.truncated;
      e.marks = d.marks || [];
      return;
    }
    if (d.raw && d.kind === "image") {
      e.img = await createImageBitmap(
        await (await okFetch("/api/raw" + q)).blob(),
      );
      return;
    }
    if (d.raw && d.kind === "model") {
      const mesh =
        window.Model3D &&
        Model3D.parse(
          e.path,
          await (await okFetch("/api/raw" + q)).arrayBuffer(),
        );
      if (!mesh) throw new Error("cannot read this model");
      e.img = Model3D.render(mesh, 512, 512, {});
      e.triangles = mesh.triangles;
      return;
    }
    if (d.thumb) {
      e.img = await createImageBitmap(
        await (await okFetch("/api/thumb" + q)).blob(),
      );
      return;
    }
    e.kind = "none";
  }

  function draw(g, e, x, y, w, h, pal, colourOf) {
    const top = y + 18;
    const bh = h - 22;
    if (!e || bh < 40) return false;
    g.save();
    g.beginPath();
    g.rect(x + 2, top, w - 4, bh);
    g.clip();
    let drew = false;
    if (e.kind === "text")
      drew = drawText(g, e, x + 2, top, w - 4, bh, pal, colourOf);
    else if (e.img) {
      const s = Math.min((w - 8) / e.img.width, (bh - 4) / e.img.height);
      const dw = e.img.width * s;
      const dh = e.img.height * s;
      g.imageSmoothingQuality = "high";
      g.drawImage(e.img, x + (w - dw) / 2, top + (bh - dh) / 2, dw, dh);
      drew = true;
    }
    g.restore();
    return drew;
  }

  function drawText(g, e, x, y, w, h, pal, colourOf) {
    const digits = String(e.lines.length).length;
    const fs = Math.min(14, (w - 12) / ((84 + digits) * 0.6));
    if (fs < 2.5) return false;
    const lh = fs * 1.35;
    const gutter = (digits + 1) * fs * 0.6 + 4;
    const byLine = new Map();
    for (const m of e.marks || [])
      for (const ln of m.lines) byLine.set(ln, m.session);
    g.fillStyle = "rgba(0,0,0,0.28)";
    g.fillRect(x, y, w, h);
    g.font = fs + "px ui-monospace, monospace";
    g.textBaseline = "top";
    const rows = Math.min(e.lines.length, Math.floor((h - 4) / lh));
    for (let i = 0; i < rows; i++) {
      const ly = y + 2 + i * lh;
      const who = byLine.get(i + 1);
      const line = e.lines[i];
      if (who) {
        const c = colourOf(who);
        g.globalAlpha = 0.28;
        g.fillStyle = c;
        g.fillRect(x + gutter - 2, ly, w - gutter, lh);
        g.globalAlpha = 1;
        g.fillRect(x + gutter - 4, ly, 2.5, lh);
      }
      if (fs >= 4) {
        g.fillStyle = pal.dim;
        g.fillText(String(i + 1).padStart(digits), x + 3, ly);
        g.fillStyle = who ? pal.fg : pal.sub;
        g.fillText(line, x + gutter, ly);
      } else {
        g.fillStyle = who ? colourOf(who) : pal.dim;
        g.globalAlpha = 0.7;
        const trimmed = line.trimStart();
        const ind = line.length - trimmed.length;
        const len = trimmed.replace(/\s+$/, "").length;
        g.fillRect(
          x + gutter + ind * fs * 0.6,
          ly + lh * 0.25,
          Math.max(0, len) * fs * 0.6,
          lh * 0.5,
        );
        g.globalAlpha = 1;
      }
    }
    if (rows < e.lines.length || e.truncated) {
      g.fillStyle = pal.dim;
      g.font = Math.max(9, fs) + "px system-ui, sans-serif";
      g.fillText("… more below", x + gutter, y + h - Math.max(9, fs) - 3);
    }
    return true;
  }

  function forget(path) {
    const e = cache.get(path);
    if (e) e.key = "";
  }

  const peek = (path) => {
    const e = cache.get(path);
    return e
      ? { state: e.state, kind: e.kind, error: e.error, marks: e.marks }
      : null;
  };

  return { want, draw, forget, peek };
}
