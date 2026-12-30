"""Deleting an agent from the sidebar: ✕ then "delete?", even when the sidebar redraws in between (it redraws every
2 s, which once reset the confirm and made deleting impossible). python3 tests/e2e_delete.py BASE OUTDIR"""
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch  # noqa: E402

BASE, OUT = sys.argv[1], sys.argv[2]
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (" -- " + str(info) if info and not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def api(path, body=None):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "X-Glance": "1"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


sid = api("/api/run", {"provider": "testbox", "model": "tb-1", "title": "delete me"})["session"]
chrome, p = launch(OUT)
try:
    p.call("Page.navigate", url="%s/?session=%s" % (BASE, sid))
    check("agent listed", p.wait("!!document.querySelector('#agent-list li[data-id=\"%s\"]')" % sid, 10))
    p.click('#agent-list li[data-id="%s"] .close' % sid)
    check("first click asks to confirm", p.wait("document.querySelector('#agent-list li[data-id=\"%s\"] .close').textContent === 'delete?'" % sid, 3))
    time.sleep(3)   # the sidebar redraws (every 2 s) before the second click
    label = p.js("document.querySelector('#agent-list li[data-id=\"%s\"] .close').textContent" % sid)
    check("still waiting for the confirm after a redraw", label == "delete?", repr(label))
    p.click('#agent-list li[data-id="%s"] .close' % sid)
    check("agent gone from the sidebar", p.wait("!document.querySelector('#agent-list li[data-id=\"%s\"]')" % sid, 6))
    item = next(x for x in api("/api/overview") if x["id"] == sid)
    check("server: deleted (no access, no claims)", item["closed"] and item["grants"] == [] and item["claims"] == [], item)
finally:
    chrome.terminate()
print("%d check(s) failed" % len(fails) if fails else "ALL PASS")
sys.exit(1 if fails else 0)
