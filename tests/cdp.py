"""Tiny Chrome DevTools Protocol driver for the end-to-end scripts (needs websocket-client)."""
import base64
import json
import os
import subprocess
import tempfile
import time
import urllib.request

import websocket

def _free_port():
    import socket
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]


# each browser gets its own debugging port: two tests (or a test and a screenshot) must never share a browser
PORT = _free_port()


class Page:
    def __init__(self, ws_url, out):
        self.ws = websocket.create_connection(ws_url, timeout=30, suppress_origin=True)
        self.n = 0
        self.out = out

    def call(self, method, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == self.n:
                if "error" in m:
                    raise RuntimeError(m["error"])
                return m.get("result", {})

    def js(self, expr):
        r = self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        return r.get("result", {}).get("value")

    def shot(self, name):
        data = self.call("Page.captureScreenshot", format="png")["data"]
        with open(os.path.join(self.out, name), "wb") as f:
            f.write(base64.b64decode(data))

    def click(self, selector):
        # scroll it into view first (long lists), then click where it really is
        box = self.js("(() => { const e = document.querySelector(%s); if (!e) return null;"
                      " e.scrollIntoView({block: 'center'});"
                      " const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; })()"
                      % json.dumps(selector))
        if not box:
            return False
        for t in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", type=t, x=box[0], y=box[1], button="left", clickCount=1)
        time.sleep(0.4)
        return True

    def wait(self, expr, timeout):
        end = time.time() + timeout
        while time.time() < end:
            if self.js(expr):
                return True
            time.sleep(0.25)
        return False


    def type(self, selector, text):
        """Focus an input and type text through real key events (insertText)."""
        self.js("(() => { const e = document.querySelector(%s); e.focus(); e.select && e.select(); })()" % json.dumps(selector))
        self.call("Input.insertText", text=text)

    def key(self, key, code=None):
        # Enter needs its text ("\r") or the browser does not submit the form
        extra = {"windowsVirtualKeyCode": 13, "text": "\r"} if key == "Enter" else {}
        self.call("Input.dispatchKeyEvent", type="keyDown", key=key, code=code or key, **extra)
        self.call("Input.dispatchKeyEvent", type="keyUp", key=key, code=code or key,
                  **({"windowsVirtualKeyCode": 13} if key == "Enter" else {}))


def launch(out):
    """Start headless Chromium; returns (process, Page)."""
    os.makedirs(out, exist_ok=True)
    prof = tempfile.mkdtemp(prefix="glance-chr-")
    chrome = subprocess.Popen(["chromium", "--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
                               "--user-data-dir=" + prof, "--remote-debugging-port=%d" % PORT,
                               "--window-size=1600,1000", "about:blank"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            targets = json.load(urllib.request.urlopen("http://127.0.0.1:%d/json" % PORT))
            page = next(t for t in targets if t["type"] == "page")
            break
        except Exception:
            time.sleep(0.25)
    p = Page(page["webSocketDebuggerUrl"], out)
    p.call("Page.enable")
    p.call("Emulation.setDeviceMetricsOverride", width=1600, height=1000, deviceScaleFactor=1, mobile=False)
    return chrome, p
