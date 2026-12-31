"""Task panel through the UI: add box (Add button, Enter, grows), Work on tasks never silently dead,
Work saves a typed task first, draft survives redraws.  python3 tests/e2e_tasks.py BASE [OUTDIR [PROVIDER MODEL]]
Default provider claude-code/opus (a real turn, stopped at once); the turn only has to start."""
import json, os, sys, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch
BASE = sys.argv[1]
PROVIDER, MODEL = (sys.argv[3], sys.argv[4]) if len(sys.argv) > 4 else ("claude-code", "opus")
fails = []
def check(n, ok, info=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else " -- " + str(info)), flush=True)
    if not ok: fails.append(n)
def ov(sid): return next(x for x in json.load(urllib.request.urlopen(BASE + "/api/overview")) if x["id"] == sid)
def evs(sid): return [e["kind"] for e in json.load(urllib.request.urlopen(BASE + "/api/events?session=" + sid))]
chrome, p = launch(sys.argv[2] if len(sys.argv) > 2 else "/tmp/glance-test/tasks")
try:
    p.call("Emulation.setDeviceMetricsOverride", width=1280, height=900, deviceScaleFactor=1, mobile=False)
    p.call("Page.addScriptToEvaluateOnNewDocument", source="window.__errs=[];addEventListener('error',e=>__errs.push(String(e.message)));")
    p.call("Page.navigate", url=BASE + "/"); time.sleep(1.5)
    if not p.js("document.getElementById('newdlg').open"): p.click("#new")
    p.wait("document.getElementById('newdlg').open", 3)
    p.type("#newform [name=title]", "Glance Developer")
    p.type("#newform [name=identity]", "Your goal is to develop glance.")
    p.js("(() => { const rows = () => document.querySelectorAll('#new-models .mrow'); while (rows().length > 1) rows()[rows().length - 1].querySelector('[data-mv=del]').click(); let s = rows()[0].querySelector('.mprov'); s.value = %s; s.dispatchEvent(new Event('change')); s = rows()[0].querySelector('.mmodel'); const m = %s, listed = [...s.options].some(o => o.value === m); s.value = listed ? m : '__other__'; s.dispatchEvent(new Event('change')); if (!listed) { const i = rows()[0].querySelector('.mother'); i.value = m; i.dispatchEvent(new Event('change')); } })()" % (json.dumps(PROVIDER), json.dumps(MODEL)))   # the first row of the model list
    p.click("#go"); p.wait("!!document.querySelector('#agent-list li.sel')", 10)
    sid = p.js("document.querySelector('#agent-list li.sel').dataset.id")
    ta = "#agent-panel .add-task textarea"
    check("add box is a textarea", p.js("!!document.querySelector('%s')" % ta))
    w = p.js("[document.querySelector('%s').getBoundingClientRect().width, document.querySelector('#agent-panel').clientWidth]" % ta)
    check("add box fills the panel width", w and w[0] >= w[1] - 40, w)
    check("Add button exists", p.js("!!document.querySelector('#agent-panel .add-task button')"))
    # Work with nothing: flash, no turn
    p.click("#agent-panel [data-work]"); time.sleep(1)
    check("Work with no tasks explains", "task" in (p.js("document.getElementById('flash').hidden ? '' : document.getElementById('flash').textContent") or "").lower())
    check("Work with no tasks starts nothing", "wait-model" not in evs(sid), evs(sid))
    p.shot("1-empty.png")
    # Add button
    p.type(ta, "first task via the Add button")
    p.click("#agent-panel .add-task button"); time.sleep(1.2)
    check("Add button adds", [t["text"] for t in ov(sid)["tasks"]] == ["first task via the Add button"], ov(sid)["tasks"])
    # Enter adds, long text grows the box
    long = "a long task " * 25
    p.type(ta, long)
    h = p.js("document.querySelector('%s').offsetHeight" % ta)
    check("add box grows with long text", h and h > 50, h)
    p.shot("2-long-typed.png")
    p.key("Enter"); time.sleep(1.2)
    check("Enter adds", len(ov(sid)["tasks"]) == 2, ov(sid)["tasks"])
    p.shot("3-two-tasks.png")
    lh = p.js("document.querySelectorAll('#agent-panel .tasks .tx textarea')[1].offsetHeight")
    check("long task shown on several lines", lh and lh > 40, lh)
    # a half-typed task survives a redraw while the box is not focused
    p.type(ta, "draft kept")
    p.js("document.activeElement.blur(), document.querySelector('#agent-panel .title').value = 'Glance Developer 2', document.querySelector('#agent-panel .save').click(), true")
    time.sleep(1.5)
    check("draft survives a redraw", p.js("document.querySelector('%s').value" % ta) == "draft kept", p.js("document.querySelector('%s').value" % ta))
    p.js("document.querySelector('%s').value = '', true" % ta)
    # typed but not added, then Work: it is added and the agent starts
    p.type(ta, "third task typed then Work clicked")
    p.click("#agent-panel [data-work]")
    check("Work saves the typed task", p.wait("document.querySelectorAll('#agent-panel .tasks > li').length === 3", 6))
    ok = False
    for _ in range(20):
        if "wait-model" in evs(sid): ok = True; break
        time.sleep(0.5)
    check("Work starts the agent", ok, evs(sid))
    check("Work disabled while working", p.wait("document.querySelector('#agent-panel [data-work]').disabled", 8) or ov(sid)["status"] != "working")
    p.shot("4-working.png")
    urllib.request.urlopen(urllib.request.Request(BASE + "/api/stop", data=json.dumps({"session": sid}).encode(), headers={"X-Glance": "1", "Content-Type": "application/json"}))
    check("no JS errors", p.js("window.__errs.length === 0"), p.js("window.__errs"))
finally:
    chrome.terminate()
print("ALL PASS" if not fails else "FAILED: " + ", ".join(fails))
