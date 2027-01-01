"""UI glitches seen in a real screenshot: map names cut off at the canvas's left edge, a map drag selecting the page's
text, the identity box opening scrolled into its middle.  python3 tests/e2e_ui_glitches.py BASE [OUTDIR]
Starts no model (the agent is created, never given work)."""
import json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch
BASE = sys.argv[1]
fails = []
def check(n, ok, info=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else " -- " + str(info)), flush=True)
    if not ok: fails.append(n)
IDENTITY = ("Your goal is to develop glance, so that it becomes a really good harness that helps the human keep up with "
            "the agents, by visualising rather than writing out what the agent is doing, and filtering out "
            "unnecessary information.")
# every name the map draws (bold = folder names), with where it starts
REC = ("window.__errs=[];addEventListener('error',e=>__errs.push(String(e.message)));window.__txt=[];"
       "const f0=CanvasRenderingContext2D.prototype.fillText;CanvasRenderingContext2D.prototype.fillText=function(t,x,y){"
       "if(this.canvas.id==='map')__txt.push([String(t),x,y,this.font]);return f0.apply(this,arguments)};")
chrome, p = launch(sys.argv[2] if len(sys.argv) > 2 else "/tmp/glance-test/glitches")
try:
    p.call("Emulation.setDeviceMetricsOverride", width=1600, height=900, deviceScaleFactor=1, mobile=False)
    p.call("Page.addScriptToEvaluateOnNewDocument", source=REC)
    p.call("Page.navigate", url=BASE + "/"); time.sleep(2)
    p.wait("document.getElementById('projectdlg').open === true", 6)
    if p.js("document.getElementById('projectdlg').open"):
        os.makedirs("/tmp/glance-glitch-proj", exist_ok=True)
        p.js("(() => { const i = document.getElementById('pick-path'); i.focus(); i.value = '/tmp/glance-glitch-proj'; i.dispatchEvent(new Event('input', { bubbles: true })); })()")
        p.key("Enter")
        p.wait("document.getElementById('pick-selected-path').textContent.indexOf('/tmp/glance-glitch-proj') >= 0", 10)
        p.type("#proj-name", "Glitch Proj")
        p.click("#proj-create")
        p.wait("!!localStorage.getItem('glance-project')", 10)
    time.sleep(0.5)
    if not p.js("document.getElementById('newdlg').open"): p.click("#new")
    p.wait("document.getElementById('newdlg').open", 3)
    p.type("#newform [name=title]", "Glitch check")
    p.type("#newform [name=identity]", IDENTITY)
    p.click("#go"); p.wait("!!document.querySelector('#agent-list li.sel')", 10)
    time.sleep(1.5)
    idb = p.js("(() => { const e = document.querySelector('#agent-panel .identity'); return e && [e.scrollTop, e.scrollHeight, e.clientHeight, e.value.length]; })()")
    check("identity box shows its whole text from the first line", idb and idb[0] == 0 and idb[1] <= idb[2] + 1 and idb[3] == len(IDENTITY), idb)
    # zoom in on the map's middle until big tiles reach past the left edge
    box = p.js("(() => { const r = document.getElementById('map').getBoundingClientRect(); return [r.x, r.y, r.width, r.height]; })()")
    p.click("#map-fit"); time.sleep(3)
    cx, cy = box[0] + box[2] * 0.3, box[1] + box[3] * 0.5
    for _ in range(4):
        p.call("Input.dispatchMouseEvent", type="mouseWheel", x=cx, y=cy, deltaX=0, deltaY=-180); time.sleep(0.5)   # -180 x 4 at 0.003 per unit: about 9x in
    time.sleep(2.5)   # folders load as they get room
    # drag across the map and out over the top bar and sidebar, as a pan does
    p.js("getSelection().removeAllRanges(), true")
    p.call("Input.dispatchMouseEvent", type="mousePressed", x=cx, y=cy, button="left", clickCount=1)
    for k in range(1, 13):
        p.call("Input.dispatchMouseEvent", type="mouseMoved", x=cx - k * 60, y=cy - k * 40, button="left", buttons=1); time.sleep(0.03)
    p.call("Input.dispatchMouseEvent", type="mouseReleased", x=cx - 720, y=cy - 480, button="left", clickCount=1)
    time.sleep(0.6)
    sel = p.js("String(getSelection())")
    check("a map drag selects no text", sel == "", repr(sel[:120]))
    # back so the drag does not decide the view, then record one fresh frame
    p.call("Input.dispatchMouseEvent", type="mousePressed", x=cx - 300, y=cy, button="left", clickCount=1)
    p.call("Input.dispatchMouseEvent", type="mouseMoved", x=cx + 200, y=cy, button="left", buttons=1)
    p.call("Input.dispatchMouseEvent", type="mouseReleased", x=cx + 200, y=cy, button="left", clickCount=1)
    time.sleep(2)
    p.js("__txt = [], true")
    p.call("Input.dispatchMouseEvent", type="mouseWheel", x=cx, y=cy, deltaX=0, deltaY=-40); time.sleep(1.2)
    names = p.js("__txt.filter(t => t[3].startsWith('600'))") or []
    off = [n for n in names if n[1] < 0]
    check("folder names were drawn", len(names) > 5, len(names))
    check("no folder name starts left of the map's edge", not off, off[:6])
    p.shot("map-zoomed.png")
    # double-click zooms into a folder, a third click comes easily: neither may select the page's text
    p.js("getSelection().removeAllRanges(), true")
    for n in (1, 2, 3):
        for t in ("mousePressed", "mouseReleased"):
            p.call("Input.dispatchMouseEvent", type=t, x=cx, y=cy, button="left", clickCount=n)
    time.sleep(0.6)
    sel = p.js("String(getSelection())")
    check("double/triple click on the map selects no text", sel == "", repr(sel[:120]))
    # select-all with the map focused (as after a click on it): the sidebar and top bar stay unpainted
    p.js("document.getElementById('map').focus(), true")
    p.call("Input.dispatchKeyEvent", type="keyDown", key="a", code="KeyA", modifiers=2, windowsVirtualKeyCode=65, commands=["selectAll"])
    p.call("Input.dispatchKeyEvent", type="keyUp", key="a", code="KeyA", modifiers=2, windowsVirtualKeyCode=65)
    time.sleep(0.4)
    sel = p.js("String(getSelection())") or ""
    hit = [t for t in ("claude-code / ", "Whole PC", p.js("document.getElementById('who').textContent")) if t and t in sel]
    check("select-all leaves the sidebar, top bar and map buttons unselected", hit == [], hit)
    p.shot("select-all.png")
    errs = p.js("__errs")
    check("no page errors", not errs, errs)
finally:
    chrome.terminate()
print("ALL PASS" if not fails else "FAILED: " + ", ".join(fails))
sys.exit(1 if fails else 0)
