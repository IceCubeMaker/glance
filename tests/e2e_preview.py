"""File contents on deep zoom (headless Chromium over CDP).

  python3 tests/e2e_preview.py BASE OUTDIR

Makes a folder of sample files (code, PNG, SVG, PDF, STL, a binary, a protected file), zooms onto each and checks the
preview the map loaded and drew: text lines, the picture's own colour in the tile, a shaded model, thumbnails made by
the server; raw bytes are sandboxed; secrets and binaries are never shown. Starts no session.
"""
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch  # noqa: E402

BASE, OUT = sys.argv[1:3]
FILES = os.path.join(OUT, "files")
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (" -- " + str(info) if info and not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def png(w, h, rgb):
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def pdf():
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>"]
    stream = b"0 0 1 rg 20 20 160 160 re f"
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs):
        offs.append(len(out)); out += b"%d 0 obj\n%s\nendobj\n" % (i + 1, o.encode())
    offs.append(len(out)); out += b"4 0 obj\n<< /Length %d >>\nstream\n%s\nendstream\nendobj\n" % (len(stream), stream)
    x = len(out)
    out += b"xref\n0 5\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offs)
    return out + b"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % x


def stl():
    v = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]
    faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    body = "".join("facet normal 0 0 0\n outer loop\n" + "".join("  vertex %d %d %d\n" % v[i] for i in f) + " endloop\nendfacet\n" for f in faces)
    return "solid cube\n" + body + "endsolid cube\n"


def make_files():
    os.makedirs(FILES, exist_ok=True)
    with open(os.path.join(FILES, "code.py"), "w") as f:
        f.write("".join("def f%d():\n    return %d\n" % (i, i) for i in range(40)))
    with open(os.path.join(FILES, "red.png"), "wb") as f:
        f.write(png(64, 64, (230, 20, 20)))
    with open(os.path.join(FILES, "green.svg"), "w") as f:
        f.write('<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><script>alert(1)</script>'
                '<rect width="100" height="100" fill="#10e010"/></svg>')
    with open(os.path.join(FILES, "blue.pdf"), "wb") as f:
        f.write(pdf())
    with open(os.path.join(FILES, "cube.stl"), "w") as f:
        f.write(stl())
    with open(os.path.join(FILES, "blob.bin"), "wb") as f:
        f.write(bytes(range(256)) * 8)


def get(what, path):
    try:
        r = urllib.request.urlopen("%s/api/%s?path=%s" % (BASE, what, urllib.parse.quote(path)))
        return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def pixel(p, path):
    """Colour in the middle of the file's tile body (below its name)."""
    return p.js("""(() => { const r = window.glanceMap.rectOf(%s); if (!r) return null;
      const c = document.getElementById('map'), k = c.width / c.clientWidth;
      const d = c.getContext('2d').getImageData(Math.round((r[0] + r[2] / 2) * k), Math.round((r[1] + 18 + (r[3] - 18) / 2) * k), 1, 1).data;
      return [d[0], d[1], d[2]]; })()""" % json.dumps(path))


def show(p, path):
    p.js("window.glanceMap.zoomTo(%s, 0).then(() => true)" % json.dumps(path))
    return p.wait("(() => { const s = window.glanceMap.previewOf(%s); return !!(s && s.state === 'done'); })()" % json.dumps(path), 30)


def main():
    make_files()
    code, hdr, body = get("raw", os.path.join(FILES, "red.png"))
    check("raw image is served sandboxed", code == 200 and "sandbox" in (hdr.get("Content-Security-Policy") or "")
          and hdr.get("X-Content-Type-Options") == "nosniff", (code, dict(hdr)))
    code, _, _ = get("raw", os.path.join(FILES, "green.svg"))
    check("an SVG is never served raw", code == 403, code)
    code, _, body = get("preview", os.path.expanduser("~/.ssh/config"))
    check("a protected file is refused", code in (403, 404), (code, body[:80]))
    code, _, body = get("preview", os.path.join(FILES, "blob.bin"))
    check("a binary has nothing to show", code == 200 and json.loads(body)["kind"] == "binary", body[:80])
    chrome, p = launch(OUT)
    try:
        p.call("Page.addScriptToEvaluateOnNewDocument",
               source="window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));")
        p.call("Page.navigate", url=BASE + "/")
        p.wait("!!(window.glanceMap && window.glanceMap.nodeOf('@') && window.glanceMap.nodeOf('@').children)", 15)
        cases = [("code.py", "text", None), ("red.png", "image", (230, 20, 20)), ("green.svg", "svg", (16, 224, 16)),
                 ("blue.pdf", "pdf", (0, 0, 255)), ("cube.stl", "model", "shaded")]
        for name, kind, colour in cases:
            path = os.path.join(FILES, name)
            ok = show(p, path)
            st = p.js("window.glanceMap.previewOf(%s)" % json.dumps(path))
            check("%s: preview loaded as %s" % (name, kind), ok and st and st.get("kind") == kind and not st.get("error"), st)
            time.sleep(0.6)
            px = pixel(p, path)
            if colour == "shaded":
                check("%s: the model is drawn (not the empty tile)" % name, bool(px) and max(px) > 120 and max(px) - min(px) < 90, px)
            elif colour:
                check("%s: its own colour fills the tile" % name, bool(px) and all(abs(a - b) < 40 for a, b in zip(px, colour)), px)
            p.shot("preview-" + name + ".png")
        n = p.js("window.glanceMap.previewOf(%s)" % json.dumps(os.path.join(FILES, "code.py")))
        check("code.py shows its lines (no agent marks)", n and n.get("marks") == [], n)
        check("no page errors", p.js("window.__errs") == [], p.js("window.__errs"))
    finally:
        chrome.terminate()
    print("%d check(s) failed" % len(fails) if fails else "ALL PASS")


main()
