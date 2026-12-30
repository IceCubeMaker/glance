"""The layout survives elements browser extensions inject into <body> (they once pushed the top bar down a row
and squeezed the agent list). python3 tests/e2e_layout.py BASE OUTDIR"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch  # noqa: E402

BASE, OUT = sys.argv[1], sys.argv[2]
chrome, p = launch(OUT)
try:
    p.call("Emulation.setDeviceMetricsOverride", width=1885, height=905, deviceScaleFactor=1, mobile=False)
    # like a browser extension: put a few foreign elements into <body> before and after the app loads
    p.call("Page.addScriptToEvaluateOnNewDocument", source="document.addEventListener('DOMContentLoaded', () => { for (const pos of ['afterbegin', 'beforeend']) document.body.insertAdjacentHTML(pos, '<div class=\"ext-injected\" style=\"height:40px\">extension</div>'); });")
    p.call("Page.navigate", url=BASE + "/")
    time.sleep(4)
    box = p.js("""(() => { const r = s => { const b = document.querySelector(s).getBoundingClientRect(); return [Math.round(b.x), Math.round(b.y), Math.round(b.width), Math.round(b.height)]; };
      return {injected: document.querySelectorAll('.ext-injected').length, agents: r('#agents'), list: r('#agent-list'), top: r('#top'), main: r('main')}; })()""")
    print(box)
    ok = box["injected"] == 2 and box["top"][1] == 0 and box["top"][3] == 52 and box["list"][3] > 700 and box["main"][1] == 52
    print("PASS layout holds with injected elements" if ok else "FAIL layout shifted %s" % box)
    p.shot("layout.png")
finally:
    chrome.terminate()
print("ALL PASS" if ok else "1 check(s) failed")
sys.exit(0 if ok else 1)
