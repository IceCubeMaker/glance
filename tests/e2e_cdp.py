"""End-to-end click-through in headless Chromium (CDP). Not part of the unit suite.

Needs: a glance server replaying fixtures/demo.jsonl in real time (not --instant) on BASE, and
python with websocket-client. Usage (see VERIFY.md):
  python3 tests/e2e_cdp.py BASE SESSION OUTDIR
Prints PASS/FAIL per check and exits 1 if any check failed. Screenshots land in OUTDIR.
"""
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch  # noqa: E402

BASE, SID, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (" -- " + str(info) if info and not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def main():
    chrome, p = launch(OUT)
    try:
        p.call("Page.navigate", url="%s/?session=%s" % (BASE, SID))

        # live stream: events arrive over SSE while the replay runs
        check("stream delivers events", p.wait("document.querySelectorAll('#tiles .ctile').length > 0", 30))
        check("map canvas is drawn", p.wait("!!(window.glanceMap && window.glanceMap.nodeOf('/') && window.glanceMap.nodeOf('/').children)", 10))
        check("model wait shows dots", p.wait("!!document.querySelector('#status.k-wait-model')", 45))
        # the rebuild step runs 5 s: the hourglass must show up (status or its tile)
        seen = p.wait("!!document.querySelector('#status.k-wait-command, .ctile .k-wait-command')", 90)
        check("long command shows hourglass", seen)
        if seen:
            p.shot("live-waiting.png")
        check("gate opens", p.wait("!document.getElementById('attention').hidden &&"
                                   " document.getElementById('attention').classList.contains('k-gate')", 40))
        check("gate glow on body", p.js("document.body.classList.contains('att-gate')"))
        p.shot("live-gate.png")


        # text on demand: file tile, plan station, command tile
        # a file on the whole-PC map: select it, then its activity opens in the drawer
        root = json.load(urllib.request.urlopen("%s/api/overview" % BASE))[0]["root"]
        target = root + "/glance/events.py"
        check("select a file on the map", p.js("window.glanceMap.select(%s).then(n => n && n.path)" % json.dumps(target)) == target
              and p.wait("document.querySelector('#selpanel code').textContent === %s" % json.dumps(target), 5))
        p.click("#selpanel [data-act]")
        check("drawer shows the file's activity", p.wait("!document.getElementById('drawer').hidden &&"
                                              " document.querySelector('#drawer h2').textContent.includes('events.py') &&"
                                              " document.querySelectorAll('#drawer .ev').length > 0", 3))
        p.shot("drawer-file.png")
        check("click plan station", p.click("#plan circle.st"))
        check("drawer shows the plan", p.wait("document.querySelector('#drawer h2').textContent.includes('planning')", 3))
        check("click test tile", p.click("#tiles .ctile:nth-child(2)"))
        check("drawer shows test output", p.wait("document.querySelector('#drawer').textContent.includes('AssertionError')", 3))
        check("attention card does not cover the drawer", p.js(
            "(() => { const a = document.getElementById('attention').getBoundingClientRect(),"
            " d = document.getElementById('drawer').getBoundingClientRect(); return a.right <= d.left; })()"))
        p.shot("drawer-test.png")
        p.click("#drawer .x")
        check("drawer closes", p.js("document.getElementById('drawer').hidden"))

        # deny the one-way door
        check("click Deny", p.click('#attention button[data-d="deny"]'))
        check("attention clears", p.wait("document.getElementById('attention').hidden", 5))
        evs = json.load(urllib.request.urlopen("%s/api/events?session=%s" % (BASE, SID)))
        last = evs[-1]
        check("gate closed with deny in the log", last["kind"] == "gate" and last.get("phase") == "end"
              and last.get("data", {}).get("decision") == "deny", last)
        p.shot("after-deny.png")
    finally:
        chrome.terminate()
        chrome.wait(5)
    print("%d check(s) failed" % len(fails) if fails else "ALL PASS")
    sys.exit(1 if fails else 0)


main()
