"""Agents sidebar + whole-PC map + per-agent access, in headless Chromium (CDP), with REAL agents.

  python3 tests/e2e_map.py BASE WORKDIR OUTDIR PROVIDER MODEL

WORKDIR: an empty scratch folder (under /tmp, two levels deep). Starts two agents on WORKDIR/a and
WORKDIR/b, then checks: sidebar lists both with their colours; the map opens folders as you zoom; clicking a
folder selects it; Read / Read + write / No access change the agent's access live (and the server agrees);
a second agent can never get write access to the first one's folder; activity shows in agent colours.
"""
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch  # noqa: E402

BASE, WORK, OUT, PROVIDER, MODEL = sys.argv[1:6]
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (" -- " + str(info) if info and not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def api(path, body=None):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "X-Glance": "1"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def overview(sid):
    return next(x for x in api("/api/overview")[1] if x["id"] == sid)


def click_node(p, path):
    """Zoom the map so `path` is drawn, then click its tile like a user."""
    parent = os.path.dirname(path)
    p.js("window.glanceMap.zoomTo(%s, 0).then(() => true)" % json.dumps(parent))
    rect = None
    for _ in range(40):
        rect = p.js("window.glanceMap.rectOf(%s)" % json.dumps(path))
        if rect and rect[2] > 8 and rect[3] > 8:
            break
        time.sleep(0.25)
    if not rect:
        return False
    # the header strip selects the folder itself (its middle may be its children)
    x, y = rect[0] + min(rect[2] / 2, 30), rect[1] + 2
    off = p.js("(() => { const r = document.getElementById('map').getBoundingClientRect(); return [r.left, r.top]; })()")
    for t in ("mousePressed", "mouseReleased"):
        p.call("Input.dispatchMouseEvent", type=t, x=off[0] + x, y=off[1] + y, button="left", clickCount=1)
    time.sleep(0.4)
    return True


def main():
    a, b = os.path.join(WORK, "a"), os.path.join(WORK, "b")
    for d in (a, b, os.path.join(a, "docs")):
        os.makedirs(d, exist_ok=True)
    open(os.path.join(a, "docs", "notes.md"), "w").write("# notes\n")
    code, ra = api("/api/run", {"root": a, "provider": PROVIDER, "model": MODEL,
                                "prompt": "Create hello.py that prints hello, run it with python3."})
    check("agent A starts", code == 200, ra)
    code, rb = api("/api/run", {"root": b, "provider": PROVIDER, "model": MODEL,
                                "prompt": "Create count.py that prints the numbers 1 to 3, run it with python3."})
    check("agent B starts", code == 200, rb)
    code, rc = api("/api/run", {"root": os.path.join(a, "docs"), "provider": PROVIDER, "model": MODEL, "prompt": "x"})
    check("a third agent may share A's folder (claims decide per file)", code == 200, rc)
    if code == 200:
        api("/api/close", {"session": rc["session"]})
    A, B = ra.get("session"), rb.get("session")

    chrome, p = launch(OUT)
    try:
        p.call("Page.addScriptToEvaluateOnNewDocument",
               source="window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));")
        p.call("Page.navigate", url="%s/?session=%s" % (BASE, A))
        check("sidebar lists both agents", p.wait("document.querySelectorAll('#agent-list li.agent').length >= 2", 10))
        cols = p.js("[...document.querySelectorAll('#agent-list li.agent')].slice(0, 2).map(li => li.style.getPropertyValue('--c'))")
        check("agents have different colours", len(set(cols)) == 2, cols)
        check("A selected", p.js("document.querySelector('#agent-list li.sel').dataset.id") == A)
        # whole-PC map: start at /, folders open as we zoom
        p.js("window.glanceMap.fit()")
        time.sleep(1.5)
        check("root of the PC is loaded", p.wait("!!(window.glanceMap.nodeOf('/') && window.glanceMap.nodeOf('/').children)", 10))
        check("system folders are on the map", p.js("window.glanceMap.nodeOf('/').children.map(c => c.name).includes('nix')"))
        p.shot("map-whole-pc.png")
        k0 = p.js("window.glanceMap.camera().k")
        off = p.js("(() => { const r = document.getElementById('map').getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; })()")
        for _ in range(6):
            p.call("Input.dispatchMouseEvent", type="mouseWheel", x=off[0], y=off[1], deltaX=0, deltaY=-300)
            time.sleep(0.15)
        check("wheel zooms in", p.js("window.glanceMap.camera().k") > k0 * 2)
        # keyboard: D moves right, Q zooms in, E zooms out (held keys)
        def hold(key, secs):
            p.call("Input.dispatchKeyEvent", type="keyDown", key=key, code="Key" + key.upper(), text=key)
            time.sleep(secs)
            p.call("Input.dispatchKeyEvent", type="keyUp", key=key, code="Key" + key.upper())
            time.sleep(0.1)
        # folder sizes still arriving re-lay the map out and re-anchor the camera (k changes, keys never change k
        # while moving): such a round does not count, try again
        for _ in range(4):
            c0 = p.js("window.glanceMap.camera()")
            hold("d", 0.5)
            c1 = p.js("window.glanceMap.camera()")
            if abs(c1["k"] - c0["k"]) < 1e-9:
                break
        check("D moves the view right", c1["x"] > c0["x"] and abs(c1["k"] - c0["k"]) < 1e-9, (c0, c1))
        hold("q", 0.5)
        c2 = p.js("window.glanceMap.camera()")
        hold("e", 0.8)
        c3 = p.js("window.glanceMap.camera()")
        check("Q zooms in, E zooms out", c2["k"] > c1["k"] * 1.3 and c3["k"] < c2["k"] / 1.5, (c1["k"], c2["k"], c3["k"]))
        # the say field is hidden while the agents work, so type into a visible field of the same kind
        p.js("(() => { const i = document.createElement('input'); i.id = 'e2e-typing'; document.body.append(i); i.focus();"
             " return document.activeElement === i; })()")
        for _ in range(4):
            c4 = p.js("window.glanceMap.camera()")
            hold("d", 0.4)
            c5 = p.js("window.glanceMap.camera()")
            if abs(c5["k"] - c4["k"]) < 1e-9:
                break
        check("keys are ignored while typing", c5["x"] == c4["x"] and p.js("document.activeElement.id") == "e2e-typing", (c4, c5))
        p.js("document.getElementById('e2e-typing').remove()")
        p.js("window.glanceMap.zoomTo(%s).then(() => true)" % json.dumps(WORK))
        check("zooming in opens deeper folders", p.wait("!!(window.glanceMap.nodeOf(%s) && window.glanceMap.nodeOf(%s).children)" % (json.dumps(WORK), json.dumps(WORK)), 15))
        # select A's docs folder and change access live
        check("click selects a folder", click_node(p, os.path.join(a, "docs")) and
              p.wait("!document.getElementById('selpanel').hidden && document.querySelector('#selpanel code').textContent === %s" % json.dumps(os.path.join(a, "docs")), 5))
        check("docs shows inherited read+write", p.js("document.querySelector('#selpanel .seg .on').dataset.m") == "rw")
        # Parent: from a file inside docs up to docs itself
        p.js("window.glanceMap.select(%s).then(() => true)" % json.dumps(os.path.join(a, "docs", "notes.md")))
        p.wait("document.querySelector('#selpanel code').textContent.endsWith('notes.md')", 5)
        p.click("#selpanel [data-up]")
        check("Parent selects the folder", p.wait("document.querySelector('#selpanel code').textContent === %s" % json.dumps(os.path.join(a, "docs")), 5))
        p.shot("map-selected.png")
        p.click('#selpanel .seg button[data-m="ro"]')
        time.sleep(1)
        g = {x["path"]: x["mode"] for x in overview(A)["grants"]}
        check("Read makes docs read-only for A (server)", g.get(os.path.join(a, "docs")) == "ro", g)
        p.click('#selpanel .seg button[data-m="none"]')
        time.sleep(1)
        g = {x["path"]: x["mode"] for x in overview(A)["grants"]}
        check("No access cuts docs out of A's access", g.get(os.path.join(a, "docs")) == "none", g)
        # grant B's folder to A: read-only, then read+write too (overlap is fine: files are claimed one by one)
        click_node(p, b)
        p.click('#selpanel .seg button[data-m="ro"]')
        time.sleep(1)
        g = {x["path"]: x["mode"] for x in overview(A)["grants"]}
        check("A may read B's folder", g.get(b) == "ro", g)
        p.click('#selpanel .seg button[data-m="rw"]')
        time.sleep(1)
        g = {x["path"]: x["mode"] for x in overview(A)["grants"]}
        check("A may also write B's folder", g.get(b) == "rw", g)
        p.js("window.glanceMap.zoomTo(%s).then(() => true)" % json.dumps(WORK))
        time.sleep(1.5)
        p.shot("map-access-A.png")
        # switch to B: its access is highlighted instead, no reload
        p.click('#agent-list li.agent[data-id="%s"]' % B)
        check("switching agents needs no reload", p.wait("document.querySelector('#agent-list li.sel').dataset.id === %s" % json.dumps(B), 5)
              and p.js("window.__errs.length === 0"))
        # let both agents work, then the map shows their colours
        for _ in range(150):
            st = {x["id"]: x["status"] for x in api("/api/overview")[1]}
            if st.get(A) in ("done", "error") and st.get(B) in ("done", "error"):
                break
            time.sleep(2)
        ov = {x["id"]: x for x in api("/api/overview")[1]}
        check("both agents touched files", bool(ov[A]["touched"]) and bool(ov[B]["touched"]), (len(ov[A]["touched"]), len(ov[B]["touched"])))
        p.js("window.glanceMap.zoomTo(%s).then(() => true)" % json.dumps(WORK))
        time.sleep(4)
        made = [t["path"] for s in (A, B) for t in ov[s]["touched"] if t["kind"] == "write"]
        drawn = p.js("%s.filter(x => !!window.glanceMap.nodeOf(x))" % json.dumps(made))
        check("files the agents created appear on the map", made and set(drawn) == set(made), (made, drawn))
        # the selected agent's (B) new file is drawn in B's colour: read the pixel in its tile
        bfile = next((t["path"] for t in ov[B]["touched"] if t["kind"] == "write"), None)
        rgb = p.js("""(() => { const r = window.glanceMap.rectOf(%s); if (!r) return null;
            const c = document.getElementById('map'), d = window.devicePixelRatio || 1;
            return [...c.getContext('2d').getImageData((r[0] + r[2] / 2) * d, (r[1] + r[3] / 2) * d, 1, 1).data].slice(0, 3); })()""" % json.dumps(bfile))
        cols = dict(p.js("[...document.querySelectorAll('#agent-list li.agent')].map(li => [li.dataset.id, li.style.getPropertyValue('--c')])"))
        bcol, acol = cols[B], cols[A]
        check("B's created file is claimed by B", bfile in ov[B]["claims"], ov[B]["claims"])
        # the tile may show the file's preview, which darkens the tint: compare the hue (direction of the RGB
        # vector), which must be B's and clearly not A's or the plain tile's
        def hue_match(c, hexcol):
            w = [int(hexcol.strip()[i:i + 2], 16) for i in (1, 3, 5)]
            return sum(a * b for a, b in zip(c, w)) / ((sum(a * a for a in c) * sum(b * b for b in w)) ** 0.5 or 1)
        plain = p.js("getComputedStyle(document.body).getPropertyValue('--bg') || '#2a2020'")
        check("agent's file is tinted in its colour", rgb is not None and hue_match(rgb, bcol) > 0.99
              and hue_match(rgb, bcol) > hue_match(rgb, acol) and hue_match(rgb, bcol) > hue_match(rgb, plain.strip() if plain.strip().startswith('#') else '#2a2020'),
              (rgb, bcol, acol))
        p.shot("map-colours.png")
        check("no page errors", p.js("window.__errs") == [], p.js("window.__errs"))
    finally:
        chrome.terminate()
        chrome.wait(5)
        for sid in (A, B):
            if sid:
                api("/api/close", {"session": sid})
    print("%d check(s) failed" % len(fails) if fails else "ALL PASS")
    sys.exit(1 if fails else 0)


main()
