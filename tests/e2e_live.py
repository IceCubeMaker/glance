"""Drive a REAL agent through the web UI the way the user does (headless Chromium over CDP).

  python3 tests/e2e_live.py BASE ROOT OUTDIR [PROVIDER MODEL]

BASE: a running glance server. ROOT: an empty scratch folder. Real model calls (Dory recommended).
Flow: New (name, identity, provider, model) -> the empty agent waits with no access -> give it ROOT on the map
-> add a task in the agent panel -> Work on tasks -> it works (badge on the map, tiles) and crosses the task off
-> send it back with feedback (Redo) -> it works again -> Accept -> Stop during a long command.
"""
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch  # noqa: E402

BASE, ROOT, OUT = sys.argv[1:4]
PROVIDER = sys.argv[4] if len(sys.argv) > 4 else "dory"
MODEL = sys.argv[5] if len(sys.argv) > 5 else "dory"
TURN_WAIT = int(os.environ.get("E2E_TURN_WAIT", "600"))
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (" -- " + str(info) if info and not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def ov(sid):
    return next(x for x in json.load(urllib.request.urlopen(BASE + "/api/overview")) if x["id"] == sid)


def events(sid):
    return json.load(urllib.request.urlopen("%s/api/events?session=%s" % (BASE, sid)))


def wait_turns(sid, n):
    for _ in range(TURN_WAIT // 2):
        if sum(1 for e in events(sid) if e["kind"] == "done") >= n:
            return True
        time.sleep(2)
    return False


def main():
    chrome, p = launch(OUT)
    sid = None
    try:
        p.call("Page.addScriptToEvaluateOnNewDocument",
               source="window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));")
        p.call("Page.navigate", url=BASE + "/")
        time.sleep(1.5)
        # 1. create an empty agent
        if not p.js("document.getElementById('newdlg').open"):
            p.click("#new")
        p.wait("document.getElementById('newdlg').open", 3)
        check("New asks no folder", p.js("!document.querySelector('#newform [name=root]')"))
        p.type("#newform [name=title]", "e2e writer")
        p.type("#newform [name=identity]", "You write small, tidy Python scripts.")
        p.js("(() => { const rows = () => document.querySelectorAll('#new-models .mrow'); while (rows().length > 1) rows()[rows().length - 1].querySelector('[data-mv=del]').click(); let s = rows()[0].querySelector('.mprov'); s.value = %s; s.dispatchEvent(new Event('change')); s = rows()[0].querySelector('.mmodel'); const m = %s, listed = [...s.options].some(o => o.value === m); s.value = listed ? m : '__other__'; s.dispatchEvent(new Event('change')); if (!listed) { const i = rows()[0].querySelector('.mother'); i.value = m; i.dispatchEvent(new Event('change')); } })()" % (json.dumps(PROVIDER), json.dumps(MODEL)))   # the first row of the model list
        p.click("#go")
        check("agent created and selected", p.wait("!!document.querySelector('#agent-list li.sel')", 10))
        sid = p.js("document.querySelector('#agent-list li.sel').dataset.id")
        check("it starts with no access", ov(sid)["grants"] == [])
        check("the map says what to do next", p.wait("!document.getElementById('map-start').hidden", 5))
        check("identity kept", ov(sid)["identity"] == "You write small, tidy Python scripts.")
        p.shot("live-new-agent.png")
        # 2. give it ROOT on the map
        p.js("window.glanceMap.select(%s).then(() => true)" % json.dumps(ROOT))
        p.wait("document.querySelector('#selpanel code') && document.querySelector('#selpanel code').textContent === %s" % json.dumps(ROOT), 10)
        p.click('#selpanel .seg button[data-m="rw"]')
        time.sleep(1)
        check("access given on the map", ov(sid)["grants"] == [{"path": ROOT, "mode": "rw"}], ov(sid)["grants"])
        # 3. a task in the agent panel, then Work on tasks
        p.type("#agent-panel .add-task textarea", "Create hello.py that prints 'hello glance', then run it with python3.")
        p.key("Enter")
        check("task added in the panel", p.wait("document.querySelectorAll('#agent-panel .tasks li').length === 1", 5))
        p.wait("!document.querySelector('#agent-panel [data-work]').disabled", 5)
        p.click("#agent-panel [data-work]")
        check("it starts working", p.wait("!document.getElementById('stop').hidden", 15))
        badge = False
        for _ in range(40):
            o = ov(sid)
            if o["status"] == "working" and o["cursor"] and o["action"]:
                badge = True
                break
            time.sleep(0.5)
        check("its dot on the map carries what it is doing", badge)
        check("first turn finishes", wait_turns(sid, 1))
        o = ov(sid)
        check("hello.py created", os.path.exists(os.path.join(ROOT, "hello.py")))
        check("program was run (command tile)", any(e["kind"] in ("run", "test") and e.get("phase") == "start" and "hello" in (e.get("target") or "")
                                                    for e in events(sid)))
        check("the agent crossed the task off (waiting for review)", o["tasks"][0]["state"] == "review", o["tasks"])
        check("the created file is claimed by it", os.path.join(ROOT, "hello.py") in o["claims"], o["claims"])
        # whether the model calls plan is up to the model; glance's part is that a plan becomes the task's subtasks
        plans = [e for e in events(sid) if e["kind"] == "plan"]
        if plans:
            check("the agent's plan became the task's subtasks",
                  [st["text"] for st in o["tasks"][0].get("subtasks") or []] == [st["text"] for st in plans[-1]["data"]["steps"]],
                  (o["tasks"][0], plans[-1]["data"]))
        else:
            print("INFO the model did not call plan this run, so there are no subtasks to check", flush=True)
        check("the task lists the files it changed", any(c["path"].endswith("hello.py") for c in (o.get("task_changes") or [[]])[0]),
              o.get("task_changes"))
        p.wait("!!document.querySelector('#agent-panel .chg summary')", 10)
        p.click("#agent-panel .chg summary")
        p.click("#agent-panel .chg [data-diff]")
        check("clicking a changed file shows its diff", p.wait("!!(!document.getElementById('drawer').hidden &&"
              " document.querySelector('#drawer h2').textContent.includes('hello.py') && document.querySelector('#drawer pre .add'))", 5))
        p.shot("live-task-changes.png")
        p.click("#drawer .x")
        # zoomed onto the file it wrote, the tile shows the file with the agent's lines marked in its colour
        hello = os.path.join(ROOT, "hello.py")
        p.js("window.glanceMap.zoomTo(%s, 0).then(() => true)" % json.dumps(hello))
        p.wait("(() => { const s = window.glanceMap.previewOf(%s); return !!(s && s.state === 'done'); })()" % json.dumps(hello), 20)
        pv = p.js("window.glanceMap.previewOf(%s)" % json.dumps(hello))
        check("hello.py's preview marks the agent's lines", bool(pv) and pv.get("kind") == "text" and
              any(m["session"] == sid and m["lines"] for m in pv.get("marks") or []), pv)
        time.sleep(0.5)
        p.shot("live-preview-marks.png")
        p.js("window.glanceMap.zoomTo(%s).then(() => true)" % json.dumps(ROOT))
        time.sleep(3)
        p.shot("live-turn1.png")
        # 4. send it back with feedback
        if o["tasks"][0]["state"] == "review":
            p.wait("!!document.querySelector('#agent-panel [data-redo]')", 5)
            p.click("#agent-panel [data-redo]")
            p.type("#agent-panel .fb input", "Also print the current year on a second line.")
            p.key("Enter")
            check("Redo wakes it with the feedback", wait_turns(sid, 2))
            starts = [e for e in events(sid) if e["kind"] == "start"]
            check("feedback reached it", "current year" in json.dumps(starts[-1].get("data", {})) or
                  any("current year" in json.dumps(e.get("data", {})) for e in events(sid) if e["kind"] == "tasks"))
            check("hello.py changed after the feedback", any(e["kind"] == "write" and e["seq"] > starts[-1]["seq"] for e in events(sid)))
            o = ov(sid)
            if o["tasks"][0]["state"] == "review":
                p.wait("!!document.querySelector('#agent-panel [data-acc]')", 5)
                p.click("#agent-panel [data-acc]")
                time.sleep(1)
                check("Accept accepts it", ov(sid)["tasks"][0]["state"] == "accepted", ov(sid)["tasks"])
            p.shot("live-turn2.png")
        # 5. Stop during a long command
        n = sum(1 for e in events(sid) if e["kind"] == "done")
        p.wait("!document.getElementById('sayform').hidden", 10)
        p.type("#say", "Run exactly this shell command with the bash tool, in the foreground, and nothing else: python3 -c 'import time; time.sleep(120)'")
        p.key("Enter")
        check("long command shows a running tile", p.wait("!!document.querySelector('#tiles .ctile.running')", 120))
        time.sleep(4)
        check("running command shows the hourglass", p.js("!!document.querySelector('#tiles .ctile.running .k-wait-command')"))
        p.shot("live-running.png")
        t0 = time.time()
        p.click("#stop")
        stopped = False
        while time.time() - t0 < 20:
            if sum(1 for e in events(sid) if e["kind"] == "done") > n:
                stopped = True
                break
            time.sleep(0.5)
        check("Stop ends the turn within 20 s", stopped, "%.1f s" % (time.time() - t0))
        check("no page errors", p.js("window.__errs") == [], p.js("window.__errs"))
    finally:
        chrome.terminate()
        chrome.wait(5)
    print("%d check(s) failed" % len(fails) if fails else "ALL PASS")
    sys.exit(1 if fails else 0)


main()
