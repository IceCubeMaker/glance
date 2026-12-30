"""The agent on the map: the icon of what it is doing, numbered footsteps (no footprints), and a thought bubble once
you zoom in on it.  Needs a replay server: python3 -m glance.server --port P --replay fixtures/think.jsonl --instant
python3 tests/e2e_thought.py BASE [OUTDIR]"""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch
BASE = sys.argv[1]
fails = []
def check(n, ok, info=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else " -- " + str(info)), flush=True)
    if not ok: fails.append(n)
WORDS = "measure only the part still on screen"   # from the fixture's think event
# what the map canvas draws: text, footprint ellipses, and the agent's disc (radius 16)
REC = ("window.__errs=[];addEventListener('error',e=>__errs.push(String(e.message)));window.__txt=[];window.__ell=0;window.__disc=null;"
       "const P=CanvasRenderingContext2D.prototype,f0=P.fillText,e0=P.ellipse,a0=P.arc;"
       "P.fillText=function(t,x,y){if(this.canvas.id==='map')__txt.push([String(t),x,y,this.font]);return f0.apply(this,arguments)};"
       "P.ellipse=function(){if(this.canvas.id==='map')__ell++;return e0.apply(this,arguments)};"
       "P.arc=function(x,y,r){if(this.canvas.id==='map'&&r===16)__disc=[x,y];return a0.apply(this,arguments)};")
chrome, p = launch(sys.argv[2] if len(sys.argv) > 2 else "/tmp/glance-test/thought")
def frame():
    p.js("__txt = [], __ell = 0, true"); time.sleep(0.5)
def text():
    return " ".join(t[0] for t in p.js("__txt") or [])
try:
    p.call("Emulation.setDeviceMetricsOverride", width=1600, height=900, deviceScaleFactor=1, mobile=False)
    p.call("Page.addScriptToEvaluateOnNewDocument", source=REC)
    p.call("Page.navigate", url=BASE + "/"); time.sleep(2)
    p.js("document.getElementById('newdlg').open && document.getElementById('newdlg').close(), true")
    check("agent listed", p.click("#agent-list li"))
    p.click("#map-agent"); time.sleep(3)
    frame()
    check("agent drawn as an icon on a disc", p.js("!!__disc"), p.js("__disc"))
    check("no footprints", p.js("__ell") == 0, p.js("__ell"))
    nums = sorted({t[0] for t in p.js("__txt") or [] if " 10px" in t[3] and ("bold" in t[3] or "700" in t[3]) and t[0].isdigit()}, key=int)
    check("footsteps numbered 1..n, at most 7 numbers (8th place = the agent)", nums and nums[0] == "1" and len(nums) <= 7
          and nums == [str(i) for i in range(1, len(nums) + 1)], nums)
    p.shot("thought-steps.png")
    # zoom in on the agent until its tile is big
    for _ in range(14):
        if WORDS.split()[0] in text() and "screen" in text():
            break
        d = p.js("__disc")
        if d:
            box = p.js("(() => { const r = document.getElementById('map').getBoundingClientRect(); return [r.x, r.y]; })()")
            p.call("Input.dispatchMouseEvent", type="mouseWheel", x=box[0] + d[0], y=box[1] + d[1], deltaX=0, deltaY=-300)
        time.sleep(0.8); frame()
    time.sleep(1.5); frame()
    t = text()
    check("zoomed in: the thought bubble shows the agent's latest thought", "measure" in t and "screen" in t, t[-300:])
    check("still no footprints when zoomed", p.js("__ell") == 0)
    p.shot("thought-near.png")
    p.click("#map-fit"); time.sleep(2.5); frame()
    t = text()
    check("whole-PC view: no thought bubble", "measure" not in t, t[-200:])
    p.shot("thought-far.png")
    errs = p.js("__errs")
    check("no page errors", not errs, errs)
finally:
    chrome.terminate()
print("ALL PASS" if not fails else "FAILED: " + ", ".join(fails))
sys.exit(1 if fails else 0)
