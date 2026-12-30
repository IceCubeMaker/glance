"""Screenshot of the glance page once the map has loaded (visual checks).

    python3 tests/shot.py URL OUT.png [WIDTHxHEIGHT] [PATH-TO-ZOOM-TO]
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
from cdp import launch  # noqa: E402


def main():
    base, out = sys.argv[1:3]
    w, h = (int(v) for v in (sys.argv[3] if len(sys.argv) > 3 else "1600x1000").split("x"))
    zoom = sys.argv[4] if len(sys.argv) > 4 else None
    chrome, p = launch(os.path.dirname(os.path.abspath(out)))
    try:
        p.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=1, mobile=False)
        p.call("Page.navigate", url=base + "/")
        p.wait("!!(window.glanceMap && window.glanceMap.nodeOf('/') && window.glanceMap.nodeOf('/').children)", 30)
        if zoom:
            p.js("window.glanceMap.zoomTo(%s, 0).then(() => true)" % json.dumps(zoom))
        time.sleep(6)   # folders below keep loading as they get room
        p.shot(os.path.basename(out))
    finally:
        chrome.kill()


if __name__ == "__main__":
    main()
