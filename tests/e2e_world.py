"""The world map: This PC next to servers, devices and GitHub (headless Chromium over CDP).

  python3 tests/e2e_world.py BASE OUTDIR

Checks against the real machine: the map opens on the world with its four areas; each area lists what /api/fs
lists for it; a device tile selects into a panel with its facts and no access buttons; World / Whole PC buttons;
zooming into a normal folder still works below This PC. Starts no session.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch  # noqa: E402

BASE, OUT = sys.argv[1:3]
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (" -- " + str(info) if info and not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def api(path):
    return json.load(urllib.request.urlopen(BASE + "/api/fs?path=" + urllib.parse.quote(path)))


def names(p, path):
    return p.js("(() => { const n = window.glanceMap.nodeOf(%s); return n && n.children ? n.children.map(c => c.name) : null; })()"
                % json.dumps(path))


def main():
    chrome, p = launch(OUT)
    try:
        p.call("Page.addScriptToEvaluateOnNewDocument",
               source="window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));")
        p.call("Page.navigate", url=BASE + "/")
        p.wait("document.getElementById('projectdlg').open === true", 6)
        p.js("document.getElementById('projectdlg').open && document.getElementById('proj-browse').click(), true")
        check("the map opens on This PC with what is around it (no world box)",
              p.wait("(() => { const r = window.glanceMap && window.glanceMap.rectOf('/'); const c = document.getElementById('map');"
                     " return !!(r && r[2] > 0.4 * c.clientWidth && r[0] > 0); })()", 15))
        check("devices are not folder tiles", p.js("!window.glanceMap.rectOf('@/devices')"))
        net0 = [e for e in api("@/devices/network")["entries"] if e.get("device")]
        if net0:
            check("network devices are drawn on the map as icons",
                  p.wait("window.glanceMap.isDevice(%s)" % json.dumps("@/devices/network/" + net0[0]["name"]), 20))
        if p.js("document.getElementById('dock').hidden"):
            p.click("#dock-toggle")
        p.wait("document.querySelectorAll('#dock .chip').length > 0 || document.querySelector('#dock .hint') && !document.querySelector('#dock .hint').textContent.includes('looking')", 20)
        time.sleep(1)
        p.shot("world.png")
        for area in ("@/servers", "@/devices/network", "@/github"):
            want = len([e for e in api(area)["entries"] if e.get("device")])
            got = p.js("[...document.querySelectorAll('#dock .grp')].map(g => g.querySelectorAll('.chip').length)")
            check("the dock has a chip for each of %s (%d)" % (area, want), want == 0 or want in (got or []), (got, want))
        net = api("@/devices/network")["entries"]
        router = next((e for e in net if e["device"]["kind"] == "router"), None)
        if router:
            p.js("[...document.querySelectorAll('#dock .chip')].find(c => c.textContent.includes(%s)).click()" % json.dumps(router["name"]))
            check("selecting the router opens its panel",
                  p.wait("!document.getElementById('selpanel').hidden && document.querySelector('#selpanel .meta').textContent.includes('router')", 10))
            panel = p.js("document.getElementById('selpanel').textContent")
            check("the panel shows its address", router["device"]["address"] in panel, panel)
            check("a device has no access or file buttons", p.js("document.querySelectorAll('#selpanel [data-m], #selpanel [data-trash]').length") == 0)
            p.shot("world-router.png")
        else:
            print("INFO no default-route router seen on this machine; router checks skipped", flush=True)
        offline = [e["name"] for e in api("@/servers")["entries"] if not e["device"]["online"]]
        if offline:
            p.js("window.glanceMap.select(%s).then(() => true)" % json.dumps("@/servers/" + offline[0]))
            check("an offline server says so", p.wait("document.getElementById('selpanel').textContent.includes('offline')", 5))
        # a server that answers over ssh opens like a folder; its files come over ssh
        servers = [e for e in api("@/servers")["entries"] if e.get("dir")]
        if servers:
            name = servers[0]["name"]
            home = "@/servers/%s/home" % name
            want = [e["name"] for e in api(home)["entries"]]
            p.js("window.glanceMap.zoomTo(%s, 0).then(() => true)" % json.dumps(home))
            p.wait("!!(window.glanceMap.nodeOf(%s) && window.glanceMap.nodeOf(%s).children)" % (json.dumps(home), json.dumps(home)), 20)
            check("%s's /home opens on the map (%d entries over ssh)" % (name, len(want)), names(p, home) == want and len(want) > 0, (names(p, home), want))
            time.sleep(1)
            p.shot("world-server.png")
            if want:
                p.js("window.glanceMap.select(%s).then(() => true)" % json.dumps(home + "/" + want[0]))
                check("a server folder's panel names the server", p.wait("document.querySelector('#selpanel .meta').textContent.includes(' on %s')" % name, 8))
            try:
                api("@/servers/%s/root/.ssh" % name)
                denied = False
            except urllib.error.HTTPError as e:
                denied = e.code in (403, 404)
            check("a server's secrets are not listed", denied)
        else:
            print("INFO no server answers over ssh right now; server checks skipped", flush=True)
        # a GitHub repo opens into its files; a cloned one lists (and links to) where it is cloned
        repos = api("@/github")["entries"]
        if repos:
            small = min(repos, key=lambda e: e["used"])["name"]
            want = [e["name"] for e in api("@/github/" + small)["entries"]]
            p.js("window.glanceMap.zoomTo(%s, 0).then(() => true)" % json.dumps("@/github/" + small))
            p.wait("!!(window.glanceMap.nodeOf(%s) && window.glanceMap.nodeOf(%s).children)" % (json.dumps("@/github/" + small), json.dumps("@/github/" + small)), 20)
            check("repo %s opens into its files from GitHub (%d)" % (small, len(want)), names(p, "@/github/" + small) == want, (names(p, "@/github/" + small), want))
            cloned = None
            for _ in range(20):   # the clone index is built in the background on first use
                for e in repos:
                    d = json.load(urllib.request.urlopen(BASE + "/api/where?repo=" + urllib.parse.quote(e["name"])))
                    if d["indexing"]:
                        break
                    if any(x["kind"] == "clone" for x in d["places"]):
                        cloned = (e["name"], d["places"])
                        break
                if cloned or not d["indexing"]:
                    break
                time.sleep(3)
            if cloned:
                p.js("window.glanceMap.select(%s).then(() => true)" % json.dumps("@/github/" + cloned[0]))
                clone = next(x["path"] for x in cloned[1] if x["kind"] == "clone")
                check("repo %s's panel says where it is cloned" % cloned[0],
                      p.wait("document.querySelector('#selpanel .places') && document.querySelector('#selpanel .places').textContent.includes(%s)"
                             % json.dumps(os.path.basename(clone)), 10))
                p.js("window.glanceMap.fit()")
                time.sleep(1.5)
                p.shot("world-repo-links.png")
            else:
                print("INFO none of the repos is cloned on this PC; clone checks skipped", flush=True)
        p.click("#map-fit")
        time.sleep(0.8)
        r = p.js("window.glanceMap.rectOf('/')")
        view = p.js("[document.getElementById('map').clientWidth, document.getElementById('map').clientHeight]")
        check("Whole PC fits This PC to the view", bool(r) and (r[2] > 0.85 * view[0] or r[3] > 0.85 * view[1]), (r, view))
        p.js("window.glanceMap.zoomTo('/etc', 0).then(() => true)")
        check("folders below This PC still open", p.wait("!!(window.glanceMap.nodeOf('/etc') && window.glanceMap.nodeOf('/etc').children)", 15))
        check("no page errors", p.js("window.__errs") == [], p.js("window.__errs"))
    finally:
        chrome.terminate()
    print("%d check(s) failed" % len(fails) if fails else "ALL PASS")


main()
