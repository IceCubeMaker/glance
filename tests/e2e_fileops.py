"""Files moving and appearing on the map, in a real browser (starts its own replay server, no model):

    python3 tests/e2e_fileops.py OUT

A scratch project OUT/proj; a replayed agent runs `mv a.txt lib` (the test really moves the file at that moment)
and then writes a new notes.md. Checks the file flying (agent-coloured pixels mid-flight), its old tile going, its
new tile and notes.md appearing, and no page errors. Screenshots: OUT/fileops-{before,flight,landed,new}.png.
"""
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from cdp import launch  # noqa: E402

T = 14   # seconds into the replay when the agent runs `mv`: time for the page to load and zoom in first
COLOUR = (0xff, 0x8f, 0xa3)   # the first agent colour (web/app.js PALETTE[0])
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (("  (%s)" % info) if info and not ok else ""))
    if not ok:
        fails.append(name)


def main():
    out = pathlib.Path(sys.argv[1]).resolve()
    shutil.rmtree(out / "proj", ignore_errors=True)
    shutil.rmtree(out / "state", ignore_errors=True)
    proj = out / "proj"
    (proj / "lib").mkdir(parents=True)
    (proj / "lib" / "x.py").write_text("x = 1\n" * 3000)
    (proj / "a.txt").write_text("a\n" * 20000)
    (proj / "b.txt").write_text("b\n" * 20000)
    fixture = out / "fileops.jsonl"
    fixture.write_text("\n".join(json.dumps(e) for e in [
        {"kind": "start", "dt": 0, "data": {"title": "move files", "root": str(proj), "provider": "replay"}},
        {"kind": "run", "phase": "start", "id": "c1", "icon": "move", "target": "mv a.txt lib", "dt": T},
        {"kind": "run", "phase": "end", "id": "c1", "exit": 0, "dt": 0.5},
        {"kind": "write", "phase": "start", "id": "w1", "icon": "write-new", "target": "notes.md", "dt": 5},
        {"kind": "write", "phase": "end", "id": "w1", "exit": 0, "data": {"new": True, "adds": 3}, "dt": 0.3},
    ]) + "\n")
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    base = "http://127.0.0.1:%d" % port
    root = pathlib.Path(__file__).resolve().parent.parent
    t0 = time.time()
    server = subprocess.Popen([sys.executable, "-m", "glance.server", "--port", str(port), "--replay", str(fixture)],
                              cwd=root, env=dict(os.environ, GLANCE_STATE=str(out / "state")))
    chrome = None
    try:
        for _ in range(80):
            try:
                sid = json.load(urllib.request.urlopen(base + "/api/sessions"))[0]["id"]
                break
            except Exception:
                time.sleep(0.25)
        chrome, p = launch(str(out))
        p.call("Page.addScriptToEvaluateOnNewDocument", source="window.__errs = [];"
               "addEventListener('error', e => __errs.push(String(e.message)));"
               "addEventListener('unhandledrejection', e => __errs.push(String(e.reason)));")
        p.call("Page.navigate", url=base + "/?session=" + sid)
        p.wait("!!(window.glanceMap && window.glanceMap.nodeOf('/') && window.glanceMap.nodeOf('/').children)", 30)
        p.js("window.glanceMap.zoomTo(%s, 0).then(() => true)" % json.dumps(str(proj)))
        time.sleep(2)
        a, lib_a, notes = (json.dumps(str(proj / n)) for n in ("a.txt", "lib/a.txt", "notes.md"))
        check("a.txt has a tile before the move", p.js("!!window.glanceMap.rectOf(%s)" % a))
        p.shot("fileops-before.png")
        count = ("(() => { const c = document.getElementById('map'); const g = c.getContext('2d');"
                 " const d = g.getImageData(0, 0, c.width, c.height).data; let n = 0;"
                 " for (let i = 0; i < d.length; i += 4) if (Math.abs(d[i] - %d) + Math.abs(d[i+1] - %d) + Math.abs(d[i+2] - %d) < 30) n++;"
                 " return n; })()" % COLOUR)
        baseline = p.js(count)

        # the agent's `mv` happens now: move the file for real between the command's start and end events
        time.sleep(max(0, t0 + T + 0.6 - time.time()))
        (proj / "a.txt").rename(proj / "lib" / "a.txt")
        check("the overview brings the move",
              p.wait("(OV.find(s => s.id === %s) || {fileops: []}).fileops.some(o => o.op === 'move')" % json.dumps(sid), 10))
        time.sleep(0.6)   # mid-flight (the flight takes 1.3 s from when the page saw the move)
        flying = p.js(count)
        p.shot("fileops-flight.png")
        check("the file flies in the agent's colour", flying > baseline + 150, "%s vs baseline %s" % (flying, baseline))
        time.sleep(1.2)
        p.shot("fileops-landed.png")
        check("a.txt has its tile in lib/", p.wait("!!window.glanceMap.nodeOf(%s)" % lib_a, 6))
        check("its old tile is gone", p.wait("!window.glanceMap.nodeOf(%s)" % a, 6))

        # then it writes a new file
        time.sleep(max(0, t0 + T + 0.5 + 5.1 - time.time()))
        (proj / "notes.md").write_text("one\ntwo\nthree\n")
        check("notes.md appears", p.wait("!!window.glanceMap.nodeOf(%s)" % notes, 10))
        time.sleep(0.8)
        p.shot("fileops-new.png")
        errs = p.js("window.__errs")
        check("no page errors", not errs, errs)
    finally:
        if chrome:
            chrome.kill()
        server.kill()
    print("ALL PASS" if not fails else "%d FAILED: %s" % (len(fails), ", ".join(fails)))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
