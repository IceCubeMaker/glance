"""The agents' model lists in the page (headless Chromium over CDP): the New dialog and the agent panel share one
editor of models in priority order (the next one is used when one fails).

  python3 tests/e2e_models.py BASE OUTDIR

Needs the fake providers "testbox" (tb-1, tb-2, tb-3) and "testbox2" (t2-a, t2-b) (tests/all-e2e.sh writes both).
Checks: rows add/move/remove with the right buttons disabled, Other… takes a typed id, the order reaches the
agent, the choice is remembered, the sidebar and header show "+N", the panel reorders/edits/removes through
/api/models, and nothing throws. Starts no turn (no task is sent).
"""
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch  # noqa: E402

BASE, OUT = sys.argv[1:3]
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (" -- " + str(info) if not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def rows(p, box):
    """[[provider, model or typed id, up disabled, down disabled, remove disabled], ...] of an editor."""
    return p.js("[...document.querySelectorAll(%s)].map(r => [r.querySelector('.mprov').value,"
                " r.querySelector('.mmodel').value === '__other__' ? (r.querySelector('.mother') || {}).value : r.querySelector('.mmodel').value,"
                " r.querySelector('[data-mv=up]').disabled, r.querySelector('[data-mv=down]').disabled,"
                " r.querySelector('[data-mv=del]').disabled])" % json.dumps(box + " .mrow"))


def pick(p, box, i, cls, value):
    p.js("(() => { const s = document.querySelectorAll(%s)[%d].querySelector(%s); s.value = %s;"
         " s.dispatchEvent(new Event('change')); })()" % (json.dumps(box + " .mrow"), i, json.dumps("." + cls), json.dumps(value)))


def press(p, box, i, mv):
    p.js("document.querySelectorAll(%s)[%d].querySelector('[data-mv=%s]').click()" % (json.dumps(box + " .mrow"), i, mv))


def models_of(sid):
    item = next(x for x in json.load(urllib.request.urlopen(BASE + "/api/overview")) if x["id"] == sid)
    return [[m["provider"], m["model"]] for m in item["models"]], item["provider"]


def saved(sid, want, timeout=6):
    """The agent's models once the server has them (saves happen after the click), or the last seen."""
    end = time.time() + timeout
    while True:
        got = models_of(sid)
        if got[0] == want or time.time() > end:
            return got
        time.sleep(0.2)


def main():
    provs = {x["name"]: x["models"] for x in json.load(urllib.request.urlopen(BASE + "/api/providers"))}
    if "testbox" not in provs or "testbox2" not in provs:
        print("FAIL the server needs the fake providers testbox and testbox2 (see tests/all-e2e.sh)")
        sys.exit(1)
    chrome, p = launch(OUT)
    try:
        p.call("Emulation.setDeviceMetricsOverride", width=1280, height=900, deviceScaleFactor=1, mobile=False)
        p.call("Page.addScriptToEvaluateOnNewDocument",
               source="window.__errs=[];addEventListener('error',e=>__errs.push(String(e.message)));"
                      "addEventListener('unhandledrejection',e=>__errs.push(String(e.reason)));"
                      "localStorage.setItem('glance-new', JSON.stringify({provider: 'testbox', model: 'tb-1'}));")
        p.call("Page.navigate", url=BASE + "/")
        time.sleep(1.5)
        if not p.js("document.getElementById('newdlg').open"):
            p.click("#new")
        p.wait("document.getElementById('newdlg').open", 3)
        new = "#new-models"
        check("old remembered choice becomes one row", rows(p, new) == [["testbox", "tb-1", True, True, True]], rows(p, new))
        p.click(new + " [data-add]")
        p.click(new + " [data-add]")
        check("+ fallback model adds rows", len(rows(p, new)) == 3, rows(p, new))
        pick(p, new, 1, "mprov", "testbox2")
        check("a new provider lists its models", p.js("[...document.querySelectorAll('#new-models .mrow')[1].querySelectorAll('.mmodel option')].map(o => o.value)")
              == provs["testbox2"] + ["__other__"])
        pick(p, new, 1, "mmodel", "t2-b")
        pick(p, new, 2, "mprov", "testbox")   # a new row starts on the first provider of the list
        pick(p, new, 2, "mmodel", "__other__")
        check("Other… shows the id box", p.js("!!document.querySelectorAll('#new-models .mrow')[2].querySelector('.mother')"))
        p.js("(() => { const i = document.querySelectorAll('#new-models .mrow')[2].querySelector('.mother'); i.value = 'custom-x';"
             " i.dispatchEvent(new Event('change')); })()")
        r = rows(p, new)
        check("three rows, first/last buttons disabled", r == [["testbox", "tb-1", True, False, False], ["testbox2", "t2-b", False, False, False],
                                                              ["testbox", "custom-x", False, True, False]], r)
        p.shot("1-new-three-rows.png")
        press(p, new, 2, "up")
        check("up moves a row", [x[:2] for x in rows(p, new)] == [["testbox", "tb-1"], ["testbox", "custom-x"], ["testbox2", "t2-b"]], rows(p, new))
        press(p, new, 0, "del")
        check("remove drops a row", [x[:2] for x in rows(p, new)] == [["testbox", "custom-x"], ["testbox2", "t2-b"]], rows(p, new))
        p.type("#newform [name=title]", "fallback test")
        p.click("#go")
        p.wait("!!document.querySelector('#agent-list li.sel')", 10)
        sid = p.js("document.querySelector('#agent-list li.sel').dataset.id")
        ms, first = models_of(sid)
        check("the agent got the models in order", ms == [["testbox", "custom-x"], ["testbox2", "t2-b"]] and first == "testbox", (ms, first))
        check("the choice is remembered", json.loads(p.js("localStorage.getItem('glance-new')"))["models"]
              == [{"provider": "testbox", "model": "custom-x"}, {"provider": "testbox2", "model": "t2-b"}])
        check("sidebar shows +1", "+1" in p.js("document.querySelector('#agent-list li.sel').textContent"),
              p.js("document.querySelector('#agent-list li.sel').textContent"))
        p.wait("document.getElementById('who').textContent.includes('+1')", 4)
        check("header shows +1", "+1" in p.js("document.getElementById('who').textContent"), p.js("document.getElementById('who').textContent"))
        panel = "#agent-panel .medit"
        p.wait("document.querySelectorAll('#agent-panel .medit .mrow').length === 2", 4)
        check("panel shows the agent's models", [x[:2] for x in rows(p, panel)] == ms, rows(p, panel))
        p.shot("2-panel.png")
        press(p, panel, 0, "down")
        p.wait("document.querySelector('#agent-panel .medit .mrow .mprov').value === 'testbox2'", 4)
        ms, first = saved(sid, [["testbox2", "t2-b"], ["testbox", "custom-x"]])
        check("panel reorder is saved", ms == [["testbox2", "t2-b"], ["testbox", "custom-x"]] and first == "testbox2", (ms, first))
        check("panel redrawn in the new order", [x[:2] for x in rows(p, panel)] == ms, rows(p, panel))
        p.shot("3-panel-reordered.png")
        pick(p, panel, 1, "mmodel", "tb-2")
        got = saved(sid, [["testbox2", "t2-b"], ["testbox", "tb-2"]])
        check("panel model change is saved", got[0] == [["testbox2", "t2-b"], ["testbox", "tb-2"]], got)
        p.wait("document.querySelectorAll('#agent-panel .medit .mmodel')[1].value === 'tb-2'", 4)
        press(p, panel, 0, "del")
        got = saved(sid, [["testbox", "tb-2"]])
        check("panel remove is saved", got[0] == [["testbox", "tb-2"]], got)
        p.wait("document.querySelectorAll('#agent-panel .medit .mrow').length === 1", 4)
        check("last row cannot be removed", rows(p, panel) == [["testbox", "tb-2", True, True, True]], rows(p, panel))
        check("header back to one model", "+" not in p.js("document.getElementById('who').textContent"), p.js("document.getElementById('who').textContent"))
        p.shot("4-panel-one.png")
        check("no JavaScript errors", p.js("window.__errs") == [], p.js("window.__errs"))
    finally:
        chrome.terminate()
        chrome.wait(5)
    print("%d check(s) failed" % len(fails) if fails else "ALL PASS")
    sys.exit(1 if fails else 0)


main()
