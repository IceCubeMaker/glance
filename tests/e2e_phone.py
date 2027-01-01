"""Phone layout + touch on the map (390x844, touch events). Starts no agent.

    python3 tests/e2e_phone.py URL OUT
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
from cdp import launch  # noqa: E402

BASE, OUT = sys.argv[1:3]
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (" -- " + str(info) if info and not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def touch(p, kind, points):
    p.call("Input.dispatchTouchEvent", type=kind, touchPoints=[{"x": x, "y": y, "id": i} for i, (x, y) in enumerate(points)])


def main():
    chrome, p = launch(OUT)
    try:
        p.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=True)
        p.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        p.call("Page.addScriptToEvaluateOnNewDocument",
               source="window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));")
        p.call("Page.navigate", url=BASE + "/")
        p.wait("!!(window.glanceMap && window.glanceMap.nodeOf('/') && window.glanceMap.nodeOf('/').children)", 30)
        p.js("document.getElementById('newdlg').open && document.getElementById('newdlg').close(), true")
        p.wait("document.getElementById('projectdlg').open === true", 6)
        p.js("document.getElementById('projectdlg').open && document.getElementById('proj-browse').click(), true")
        time.sleep(2)
        rect = lambda sel: p.js("(() => { const r = document.querySelector(%r).getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; })()" % sel)
        check("menu button shown", rect("#menu")[2] > 0)
        check("agents list is off screen", rect("#agents")[0] + rect("#agents")[2] <= 1, rect("#agents"))
        m = rect("#map")
        check("map uses the width", m[2] > 360, m)
        check("no horizontal scroll", p.js("document.documentElement.scrollWidth <= window.innerWidth"))
        p.shot("phone-world.png")
        p.click("#menu")
        time.sleep(0.4)
        check("menu opens the agents drawer", rect("#agents")[0] >= -1 and p.js("document.body.classList.contains('agents-open')"))
        p.shot("phone-drawer.png")
        p.call("Input.dispatchMouseEvent", type="mousePressed", x=370, y=600, button="left", clickCount=1)
        p.call("Input.dispatchMouseEvent", type="mouseReleased", x=370, y=600, button="left", clickCount=1)
        time.sleep(0.4)
        check("tapping beside it closes it", not p.js("document.body.classList.contains('agents-open')"))
        # pinch out around the map's middle
        cx, cy = m[0] + m[2] / 2, m[1] + m[3] / 2
        k0 = p.js("window.glanceMap.camera().k")
        touch(p, "touchStart", [(cx - 30, cy), (cx + 30, cy)])
        for i in range(1, 11):
            touch(p, "touchMove", [(cx - 30 - i * 8, cy), (cx + 30 + i * 8, cy)])
            time.sleep(0.02)
        touch(p, "touchEnd", [])
        time.sleep(0.3)
        k1 = p.js("window.glanceMap.camera().k")
        check("pinch zooms in", k1 > k0 * 2, (k0, k1))
        c0 = p.js("window.glanceMap.camera()")
        touch(p, "touchStart", [(cx, cy)])
        for i in range(1, 9):
            touch(p, "touchMove", [(cx - i * 10, cy)])
            time.sleep(0.02)
        touch(p, "touchEnd", [])
        time.sleep(0.3)
        c1 = p.js("window.glanceMap.camera()")
        check("one-finger drag pans", c1["x"] > c0["x"] and abs(c1["k"] - c0["k"]) < 1e-9, (c0, c1))
        p.js("window.glanceMap.fit()")
        time.sleep(1)
        touch(p, "touchStart", [(cx, cy)])
        touch(p, "touchEnd", [])
        time.sleep(0.6)
        check("tap selects a tile", p.js("!document.getElementById('selpanel').hidden"))
        sp = rect("#selpanel")
        check("its panel fits the screen", sp[0] >= 0 and sp[0] + sp[2] <= 390, sp)
        p.shot("phone-selected.png")
        check("no page errors", p.js("window.__errs") == [], p.js("window.__errs"))
        p.call("Emulation.setTouchEmulationEnabled", enabled=False)
        p.call("Emulation.setDeviceMetricsOverride", width=1600, height=1000, deviceScaleFactor=1, mobile=False)
        time.sleep(1)
        check("desktop: no menu button, agents list in place", rect("#menu")[2] == 0 and rect("#agents")[0] == 0, rect("#agents"))
    finally:
        chrome.kill()
    print("ALL PASS" if not fails else "%d check(s) failed" % len(fails))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
