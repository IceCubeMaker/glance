"""Requests of several agents, the "never ask me" setting and schedules, by finger on a phone (390x664), then a desktop look.
Starts its own glance server with a stand-in for the claude command: no model is called.

    python3 tests/e2e_needs.py OUT [PYTHON]        PYTHON = the interpreter for the server (default: this one)
"""
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from cdp import launch  # noqa: E402
from test_claudecode import FAKE  # noqa: E402

OUT, PYTHON = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else sys.executable
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (" -- " + str(info) if info and not ok else ""), flush=True)
    if not ok:
        fails.append(name)


def until(ready, seconds=12):
    end = time.time() + seconds
    while time.time() < end:
        got = ready()
        if got:
            return got
        time.sleep(0.1)
    return ready()


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="glance-needs-"))
    proj, other = tmp / "proj", tmp / "other"
    for d in (proj, other, tmp / "bin"):
        d.mkdir()
    (tmp / "bin" / "claude").write_text(FAKE)
    (tmp / "bin" / "claude").chmod(0o755)
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    base, script = "http://127.0.0.1:%d" % port, tmp / "script.json"
    env = dict(os.environ, GLANCE_STATE=str(tmp / "state"), FAKE_LOG=str(tmp / "log"), FAKE_SCRIPT=str(script),
               PATH="%s:%s" % (tmp / "bin", os.environ["PATH"]))
    script.write_text("[]")
    server = subprocess.Popen([PYTHON, "-m", "glance.server", "--port", str(port)], cwd=HERE.parent, env=env, stdout=subprocess.DEVNULL)

    def api(path, body=None):
        req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"X-Glance": "1", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)

    def up():
        try:
            return api("/api/theme")
        except (urllib.error.URLError, ConnectionError):
            return None

    def agent(title, steps):
        """An agent that asks for these things and then waits for the user."""
        sid = api("/api/run", {"provider": "claude-code", "model": "haiku", "title": title})["session"]
        api("/api/grants", {"session": sid, "grants": [{"path": str(proj), "mode": "rw"}]})
        script.write_text(json.dumps(steps + [{"tool": "mcp__glance__wait_for_user", "input": {}}]))
        api("/api/say", {"session": sid, "text": "do it"})
        until(lambda: me(sid)["status"] == "waiting")
        return sid

    def me(sid):
        return next(s for s in api("/api/overview") if s["id"] == sid)
    chrome = None
    try:
        until(up)
        mcp = "mcp__glance__"
        a = agent("Cleaner", [{"tool": "Bash", "input": {"command": "git push origin main"}},
                              {"tool": mcp + "request_access", "input": {"path": str(other), "mode": "rw", "reason": "the settings are there"}},
                              {"tool": mcp + "ask_user", "input": {"question": "Which colour?", "options": ["Blue", "Red"]}}])
        b = agent("Writer", [{"tool": mcp + "ask_user", "input": {"question": "How long should it be?"}}])
        chrome, p = launch(OUT)
        p.call("Emulation.setDeviceMetricsOverride", width=390, height=664, deviceScaleFactor=2, mobile=True)
        p.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        p.call("Page.addScriptToEvaluateOnNewDocument",
               source="window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));"
                      "window.addEventListener('unhandledrejection', e => window.__errs.push(String(e.reason)));")
        p.call("Page.navigate", url=base + "/?session=" + b)
        p.wait("!!(window.glanceMap && document.querySelectorAll('#needs li').length)", 30)
        time.sleep(1)

        def tap(sel, text=None):
            """A finger on the middle of the element (scrolled into view); False when something else is there."""
            spot = p.js("(() => { const e = [...document.querySelectorAll(%s)].find(e => %s === null || e.textContent.includes(%s)); if (!e) return null;"
                        " e.scrollIntoView({block: 'center'}); const r = e.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2;"
                        " const t = document.elementFromPoint(x, y); return [x, y, !!t && (e === t || e.contains(t))]; })()"
                        % (json.dumps(sel), json.dumps(text), json.dumps(text)))
            if not spot or not spot[2]:
                check("can tap %s %s" % (sel, text or ""), False, spot)
                return False
            p.call("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": spot[0], "y": spot[1]}])
            time.sleep(0.06)
            p.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
            time.sleep(0.3)
            return True

        def card(text):
            return "#needs li[data-key='%s']" % p.js("[...document.querySelectorAll('#needs li')].find(l => l.textContent.includes(%s))?.dataset.key" % json.dumps(text))

        # ---------- the list ----------
        check("the menu button counts all requests", p.js("document.getElementById('menu-badge').textContent") == "4")
        check("the title counts them", p.js("document.title") == "(4) glance", p.js("document.title"))
        tap("#menu")
        p.shot("needs-phone.png")
        check("one card per request, with its agent", p.js("[...document.querySelectorAll('#needs li .who')].map(e => e.textContent).join()") == "Cleaner,Cleaner,Cleaner,Writer")
        check("the open menu lies on top of the request card", p.js("(e => !!e && !!e.closest('#agents'))(document.elementFromPoint(120, 120))"))
        check("no horizontal scroll", p.js("document.documentElement.scrollWidth <= innerWidth && document.querySelector('#needs').scrollWidth <= document.querySelector('#needs').clientWidth"))
        small = p.js("[...document.querySelectorAll('#needs .btns button')].filter(b => b.getBoundingClientRect().height < 43).length")
        check("buttons are big enough for a finger", small == 0, small)
        check("an approval says what it means", "full rights" in p.js("document.querySelector(%s).textContent" % json.dumps(card("git push"))))
        q = card("How long")
        tap(q + " input")
        p.call("Input.insertText", text="two pa")
        time.sleep(4.5)
        check("a half-typed answer survives the redraws", p.js("document.querySelector(%s).value" % json.dumps(q + " input")) == "two pa")
        # less than asked for: the user decides
        tap(card("wants to read and change") + " button", "Read")
        check("access as chosen, not as asked", until(lambda: {"path": str(other), "mode": "ro"} in me(a)["grants"]), me(a)["grants"])
        check("answered cards go away", until(lambda: p.js("document.querySelectorAll('#needs li').length") == 3))
        check("right after that a tap cannot hit a card that moved", p.js("document.querySelector('#needs ul').classList.contains('moved')"))
        time.sleep(0.7)
        check("it still waits for the rest", me(a)["status"] == "waiting", me(a)["status"])
        tap(card("Which colour") + " button", "Blue")
        until(lambda: p.js("document.querySelectorAll('#needs li').length") == 2)
        time.sleep(0.7)
        tap(card("git push") + " button", "Deny")
        check("the agent goes on with all answers", until(lambda: any(e["kind"] == "continue" for e in api("/api/events?session=" + a))))
        ends = [(e["kind"], e["data"]) for e in api("/api/events?session=" + a) if e["kind"] in ("gate", "ask") and e.get("phase") == "end"][:3]
        check("each answer arrived", ends == [("gate", {"decision": "approve", "mode": "ro"}), ("ask", {"answer": "Blue"}), ("gate", {"decision": "deny"})], ends)
        p.call("Input.insertText", text="ges")
        p.js("document.querySelector(%s).focus()" % json.dumps(q + " input"))
        p.key("Enter")
        check("a typed answer arrives", until(lambda: [e["data"]["answer"] for e in api("/api/events?session=" + b) if e["kind"] == "ask" and e.get("phase") == "end"][:1]) not in (None, []))
        api("/api/stop", {"session": a})
        api("/api/stop", {"session": b})
        check("nothing left: no list, no count", until(lambda: p.js("document.getElementById('needs').hidden && document.getElementById('menu-badge').hidden")))
        tap("#agent-list li.agent .nm", "Writer")

        # ---------- settings ----------
        tap("#agent-panel .alone input")
        check("never ask me is saved", until(lambda: me(b)["no_questions"]))
        time.sleep(2.5)
        check("and stays on after the redraws", p.js("document.querySelector('#agent-panel .alone input').checked"))
        tap("#agent-panel .sched-new")
        p.js("document.querySelector('.sched-form textarea').focus()")
        p.call("Input.insertText", text="check the news")
        p.js("(() => { const k = document.querySelector('.sched-form select'); k.value = 'weekly'; k.dispatchEvent(new Event('change')); })()")
        time.sleep(3)
        check("the text stays when the rhythm changes", p.js("document.querySelector('.sched-form textarea').value") == "check the news")
        tap(".sched-form .yes")
        check("a missing day is said", until(lambda: "at least one day" in (p.js("document.querySelector('.sched-form .err')?.textContent") or "")))
        tap(".sched-form [data-day='0']")
        tap(".sched-form [data-day='4']")
        p.js("document.querySelector('.sched-form [name=time]').value = '07:15'")
        p.shot("schedule-form-phone.png")
        tap(".sched-form .yes")
        got = until(lambda: me(b)["schedules"])
        check("the schedule is saved", got and (got[0]["kind"], got[0]["days"], got[0]["time"], got[0]["on"]) == ("weekly", [0, 4], "07:15", True), got)
        check("and shown with its next run", until(lambda: "Mon, Fri at 07:15" in (p.js("document.querySelector('.scheds')?.textContent") or "") and "next" in p.js("document.querySelector('.scheds').textContent")))
        wide = p.js("[...document.querySelectorAll('main, #agent-panel, #agent-panel *')].filter(e => { const r = e.getBoundingClientRect(); return r.width && r.right > innerWidth + 1; }).map(e => e.tagName + '.' + e.className).join(' ')")
        check("the agent panel fits the screen", wide == "", wide)
        p.shot("schedule-phone.png")
        tap(".scheds .on")
        check("switched off", until(lambda: me(b)["schedules"][0]["on"] is False))
        tap(".scheds .edit")
        check("opens for changing", p.js("document.querySelector('.sched-form [name=time]')?.value") == "07:15")
        tap(".sched-form [data-cancel]")
        tap(".scheds .rm")
        check("removed", until(lambda: me(b)["schedules"] == []))

        # ---------- the setting at work: nothing is asked, nothing is approved ----------
        script.write_text(json.dumps([{"tool": "Bash", "input": {"command": "git push"}}, {"tool": mcp + "ask_user", "input": {"question": "ok?"}}]))
        api("/api/say", {"session": b, "text": "again"})
        until(lambda: me(b)["status"] not in ("working", "waiting"))
        check("alone it never waits", me(b)["needs"] == [] and me(b)["status"] in ("done", "error"), me(b)["status"])
        auto = [e for e in api("/api/events?session=" + b) if e["kind"] == "gate" and (e.get("data") or {}).get("auto")]
        check("and the refusal can be seen", [e["data"]["decision"] for e in auto] == ["deny"], auto)

        # ---------- desktop ----------
        api("/api/agent", {"session": b, "no_questions": False})
        c = agent("Planner", [{"tool": mcp + "request_access", "input": {"path": str(other), "mode": "ro", "reason": "to compare the two versions"}},
                              {"tool": mcp + "ask_user", "input": {"question": "Which one is newer?", "options": ["The first", "The second"]}}])
        p.call("Emulation.setTouchEmulationEnabled", enabled=False)
        p.call("Emulation.setDeviceMetricsOverride", width=1600, height=1000, deviceScaleFactor=1, mobile=False)
        p.call("Page.navigate", url=base + "/?session=" + c)
        p.wait("!!(window.glanceMap && !document.getElementById('attention').hidden)", 30)
        time.sleep(1.5)
        check("desktop: the list is in the sidebar", p.js("document.querySelectorAll('#needs li').length") == 2 and p.js("document.querySelector('#needs').getBoundingClientRect().left") == 0)
        check("desktop: the card says there is more", "1 more" in p.js("document.getElementById('attention').textContent"))
        p.shot("needs-desktop.png")
        check("no page errors", p.js("window.__errs") == [], p.js("window.__errs"))
    finally:
        if chrome:
            chrome.kill()
        server.terminate()
    print("ALL PASS" if not fails else "%d check(s) failed" % len(fails))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
