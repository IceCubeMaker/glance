"""The New dialog's model dropdown (headless Chromium over CDP).

  python3 tests/e2e_models.py BASE OUTDIR

Checks: the model field is a dropdown listing the provider's models plus "Other…"; changing the provider
refills it; "Other…" shows a text box; the choice is remembered for the next New. Starts no session.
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
    print(("PASS " if ok else "FAIL ") + name + (" -- " + str(info) if info and not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def options(p):
    return p.js("[...document.querySelector('#newform [name=model]').options].map(o => o.textContent)")


def set_provider(p, name):
    p.js("(() => { const s = document.querySelector('#newform [name=provider]'); s.value = %s;"
         " s.dispatchEvent(new Event('change')); })()" % json.dumps(name))


def main():
    provs = {x["name"]: x["models"] for x in json.load(urllib.request.urlopen(BASE + "/api/providers"))}
    chrome, p = launch(OUT)
    try:
        p.call("Page.navigate", url=BASE + "/")
        time.sleep(1.5)
        if not p.js("document.getElementById('newdlg').open"):
            p.click("#new")
        p.wait("document.getElementById('newdlg').open", 3)
        check("model field is a dropdown", p.js("document.querySelector('#newform [name=model]').tagName") == "SELECT")
        set_provider(p, "testbox")
        check("testbox models listed + Other…", options(p) == provs["testbox"] + ["Other…"], options(p))
        check("first model preselected", p.js("document.querySelector('#newform [name=model]').value") == provs["testbox"][0])
        check("Other box hidden", p.js("document.getElementById('model-other-row').hidden"))
        p.shot("models-testbox.png")
        set_provider(p, "anthropic")
        check("provider change refills", options(p) == provs["anthropic"] + ["Other…"], options(p))
        p.js("(() => { const s = document.querySelector('#newform [name=model]'); s.value = '__other__'; s.dispatchEvent(new Event('change')); })()")
        check("Other… shows the text box", p.wait("!document.getElementById('model-other-row').hidden", 2))
        p.shot("models-other.png")
        # remembered choice: a previous New stored testbox / tb-3
        p.js("localStorage.setItem('glance-new', JSON.stringify({root: '/tmp', provider: 'testbox', model: 'tb-3'}))")
        p.call("Page.reload")
        time.sleep(1.5)
        if not p.js("document.getElementById('newdlg').open"):
            p.click("#new")
        p.wait("document.getElementById('newdlg').open", 3)
        check("remembers provider and model", p.js("[document.querySelector('#newform [name=provider]').value,"
                                                   " document.querySelector('#newform [name=model]').value]") == ["testbox", "tb-3"])
    finally:
        chrome.terminate()
        chrome.wait(5)
    print("%d check(s) failed" % len(fails) if fails else "ALL PASS")
    sys.exit(1 if fails else 0)


main()
