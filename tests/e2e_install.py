"""Web app installability: manifest, icons, theme-color (390x844 mobile). Starts no agent.

python3 tests/e2e_install.py URL OUT
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
from cdp import launch  # noqa: E402

BASE, OUT = sys.argv[1:3]
fails = []


def check(name, ok, info=""):
    print(
        ("PASS " if ok else "FAIL ")
        + name
        + (" -- " + str(info) if info and not ok else ""),
        flush=True,
    )
    if not ok:
        fails.append(name)


def main():
    chrome, p = launch(OUT)
    try:
        p.call(
            "Emulation.setDeviceMetricsOverride",
            width=390,
            height=844,
            deviceScaleFactor=2,
            mobile=True,
        )
        p.call(
            "Page.addScriptToEvaluateOnNewDocument",
            source="window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));",
        )
        p.call("Page.navigate", url=BASE + "/")
        p.wait(
            "!!(window.glanceMap && window.glanceMap.nodeOf('/') && window.glanceMap.nodeOf('/').children)",
            30,
        )
        time.sleep(1)
        man = p.call("Page.getAppManifest")
        check("manifest has no errors", not man.get("errors"), man.get("errors"))
        check("manifest linked", bool(man.get("url")), man.get("url"))
        m = json.loads(man["data"]) if man.get("data") else {}
        check(
            "manifest is glance standalone",
            m.get("name") == "glance" and m.get("display") == "standalone",
            m,
        )
        try:
            inst = p.call("Page.getInstallabilityErrors")
        except RuntimeError as e:
            print(
                "INFO Page.getInstallabilityErrors unavailable in this browser: "
                + str(e),
                flush=True,
            )
        else:
            check(
                "no installability errors",
                not inst.get("installabilityErrors"),
                inst.get("installabilityErrors"),
            )
        theme = p.js("fetch('/api/theme').then(r => r.json())")
        bg = p.js("document.querySelector('meta[name=\"theme-color\"]').content")
        check(
            "theme-color equals theme bg",
            bg.lower() == "#" + theme["bg"].lower(),
            (bg, theme),
        )
        check("no page errors", p.js("window.__errs") == [], p.js("window.__errs"))
        p.shot("install.png")
    finally:
        chrome.kill()
    print("ALL PASS" if not fails else "%d check(s) failed" % len(fails))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
