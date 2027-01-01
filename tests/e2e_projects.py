"""Project-first flow: folder picker, top-bar switcher, project-gated agent creation,
and the archived (root-less) sidebar filter. Runs mobile emulation 390x844 like e2e_phone.

    python3 tests/e2e_projects.py URL OUT
"""

import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from cdp import launch

BASE, OUT = sys.argv[1:3]
PROJ = "/tmp/opencode/glance-feat/e2e-proj"
PROJ_NAME = "E2E Proj"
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


def api(path, body=None):
    if body is None:
        with urllib.request.urlopen(BASE + path, timeout=20) as r:
            return json.loads(r.read())
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-Glance": "1"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def main():
    os.makedirs(PROJ, exist_ok=True)
    with open(os.path.join(PROJ, "hello.py"), "w") as f:
        f.write('print("hello project")\n')

    chrome, p = launch(OUT)
    pid = None
    try:
        p.call(
            "Emulation.setDeviceMetricsOverride",
            width=390,
            height=844,
            deviceScaleFactor=2,
            mobile=True,
        )
        p.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        p.call(
            "Page.addScriptToEvaluateOnNewDocument",
            source="window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));",
        )
        p.call("Page.navigate", url=BASE + "/")
        ready = "!!(window.glanceMap && window.glanceMap.nodeOf('/') && window.glanceMap.nodeOf('/').children)"
        check("map boots to the world", p.wait(ready, 30))
        time.sleep(1.2)

        def open_new():
            p.click("#menu")
            time.sleep(0.5)
            p.click("#new")
            time.sleep(0.6)

        open_new()
        check(
            "+ New opens the project picker with no current project",
            p.wait("document.getElementById('projectdlg').open === true", 6),
        )

        set_path = (
            "(() => { const i = document.getElementById('pick-path'); i.focus();"
            " i.value = %s; i.dispatchEvent(new Event('input', {bubbles:true})); })()"
            % json.dumps(PROJ)
        )
        p.js(set_path)
        p.key("Enter")
        sel_expr = (
            "(document.getElementById('pick-selected-path').textContent || '')"
            ".indexOf(%s) >= 0" % json.dumps(PROJ)
        )
        check(
            "typing a path + Enter loads and selects that folder",
            p.wait(sel_expr, 10),
            p.js("document.getElementById('pick-selected-path').textContent"),
        )
        time.sleep(0.4)
        p.type("#proj-name", PROJ_NAME)
        time.sleep(0.2)
        p.shot("picker.png")

        p.click("#proj-create")
        pid_expr = "(localStorage.getItem('glance-project') || '').indexOf('p-') === 0"
        check(
            "Create stores the new project id",
            p.wait(pid_expr, 12),
            p.js("localStorage.getItem('glance-project')"),
        )
        pid = p.js("localStorage.getItem('glance-project')")
        name_expr = (
            "document.getElementById('project-switch-name').textContent"
            ".indexOf(%s) >= 0" % json.dumps(PROJ_NAME)
        )
        check(
            "switcher label shows the project name",
            p.wait(name_expr, 8),
            p.js("document.getElementById('project-switch-name').textContent"),
        )
        check(
            "picker closes after create",
            p.wait("document.getElementById('projectdlg').open === false", 6),
        )
        time.sleep(0.5)

        p.click("#project-switch")
        check(
            "project menu opens from the switcher",
            p.wait("document.getElementById('project-menu').hidden === false", 5),
        )
        time.sleep(0.3)
        menu_txt = p.js("document.getElementById('project-menu').textContent") or ""
        check("menu lists the current root path", PROJ in menu_txt, menu_txt[:240])
        check(
            "menu lists the new project",
            p.js(
                "[...document.querySelectorAll('#pm-projects .pm-proj')]"
                ".some(b => b.textContent.indexOf(%s) >= 0)" % json.dumps(PROJ_NAME)
            ),
        )
        check("menu has the archived toggle", p.js("!!document.getElementById('pm-archived')"))
        p.shot("switcher.png")
        p.click("#project-switch")
        time.sleep(0.3)

        open_new()
        check(
            "with a project, + New opens the agent dialog",
            p.wait("document.getElementById('newdlg').open === true", 6),
        )
        row = p.js(
            "(() => { const r = document.getElementById('new-project-row');"
            " return r && !r.hidden ? document.getElementById('new-project-text').textContent : ''; })()"
        )
        check("agent dialog shows the project folder", bool(row) and PROJ in row, row)
        p.shot("new-agent-project.png")
        p.js("document.getElementById('newdlg').close()")
        time.sleep(0.3)

        run = api(
            "/api/run",
            {
                "provider": "testbox",
                "model": "tb-1",
                "title": "p-agent",
                "root": PROJ,
            },
        )
        check("POST /api/run returns a session", bool(run.get("session")), run)
        sessions = api("/api/sessions")
        newest = sessions[0] if sessions else {}
        check(
            "newest session carries the project root",
            os.path.normpath(newest.get("root") or "") == os.path.normpath(PROJ),
            newest.get("root"),
        )
        check(
            "sidebar shows the project agent",
            p.wait(
                "document.getElementById('agent-list').textContent.indexOf('p-agent') >= 0",
                14,
            ),
            p.js("document.getElementById('agent-list').textContent.slice(0, 240)"),
        )

        api("/api/run", {"provider": "testbox", "model": "tb-1", "title": "legacy"})
        time.sleep(0.6)
        p.call("Page.navigate", url=BASE + "/")
        check("map reboots after reload", p.wait(ready, 30))
        time.sleep(1.6)
        check(
            "project stays selected across reload",
            p.js("localStorage.getItem('glance-project')") == pid,
            p.js("localStorage.getItem('glance-project')"),
        )
        check("switcher still names the project", p.wait(name_expr, 8))
        time.sleep(1.0)
        sheet_open = p.js(
            "(() => { const a = document.getElementById('agent-panel');"
            " return !!(a && !a.hidden && !document.body.classList.contains('agent-sheet-closed')); })()"
        )
        if sheet_open:
            p.click("#agent-sheet-close")
            time.sleep(0.6)
        check(
            "root-less legacy agent is hidden by default",
            p.js(
                "document.getElementById('agent-list').textContent.indexOf('legacy') < 0"
            ),
            p.js("document.getElementById('agent-list').textContent.slice(0, 240)"),
        )

        p.click("#project-switch")
        check(
            "menu opens for the archive toggle",
            p.wait("document.getElementById('project-menu').hidden === false", 5),
        )
        time.sleep(0.4)
        count0 = p.js("document.getElementById('pm-arch-count').textContent")
        check("archived count counts root-less agents", int(count0 or "0") >= 1, count0)
        p.click("#pm-archived")
        tag_expr = (
            "[...document.querySelectorAll('#agent-list li.agent')].some("
            "li => li.textContent.indexOf('legacy') >= 0 && li.querySelector('.arch-tag'))"
        )
        check(
            "archived toggle reveals legacy with an Archived tag",
            p.wait(tag_expr, 8),
            p.js("document.getElementById('agent-list').textContent.slice(0, 300)"),
        )
        check(
            "archived preference persists",
            p.js("localStorage.getItem('glance-show-archived')") == "1",
        )
        p.key("Escape")
        time.sleep(0.4)

        check(
            "map is scoped to the project folder after reload",
            p.wait(
                "window.glanceMap && window.glanceMap.scopeRoot() === %s" % json.dumps(PROJ),
                12,
            ),
            p.js("window.glanceMap && window.glanceMap.scopeRoot()"),
        )
        check(
            "project button marked active",
            p.js("document.getElementById('map-project').classList.contains('on')"),
        )
        p.shot("scope.png")

        def centre_inside():
            return p.js(
                "(() => { const M = window.glanceMap, n = M.nodeOf(%s), c = M.camera(),"
                " cv = document.getElementById('map'); if (!n || !n.rect) return false;"
                " const cx = c.x + (cv.clientWidth / c.k) / 2, cy = c.y + (cv.clientHeight / c.k) / 2;"
                " return cx >= n.rect[0] && cx <= n.rect[0] + n.rect[2]"
                " && cy >= n.rect[1] && cy <= n.rect[1] + n.rect[3]; })()" % json.dumps(PROJ)
            )

        check("camera centred inside the project after boot", centre_inside())

        fs_wrap = (
            "(() => { window.__fsPaths = []; const of = window.fetch;"
            " window.fetch = (u, a) => { try { const s = String(u);"
            " if (s.indexOf('/api/fs') >= 0) window.__fsPaths.push(s); } catch (e) {}"
            " return of(u, a); }; })()"
        )
        p.js(fs_wrap)
        p.js("window.glanceMap.zoomBy(1 / 8)")
        time.sleep(0.8)
        check("zooming far out stays inside the project", centre_inside())
        redir = p.js(
            "window.glanceMap.zoomTo('/etc', 0).then(n => n && n.path)"
        )
        time.sleep(0.8)
        check(
            "zoomTo outside the project redirects to the project root",
            redir == PROJ,
            redir,
        )
        check("camera still inside after the redirect", centre_inside())
        leaked = p.js(
            "(() => { const bad = []; for (const u of window.__fsPaths) {"
            " try { const pp = new URL(u, location.origin).searchParams.get('path') || '';"
            " if (!(pp === %s || pp.startsWith(%s))) bad.push(pp); } catch (e) {} }"
            " return bad; })()" % (json.dumps(PROJ), json.dumps(PROJ + "/"))
        )
        check("no folder listing above the project while scoped", leaked == [], leaked)

        p.click("#map-all")
        check(
            "Everything clears the scope",
            p.wait("window.glanceMap.scopeRoot() === null", 8),
            p.js("window.glanceMap.scopeRoot()"),
        )
        check(
            "everything button marked active",
            p.js("document.getElementById('map-all').classList.contains('on')"),
        )
        check(
            "world is back in Everything",
            p.wait("!!(window.glanceMap.nodeOf('/') && window.glanceMap.nodeOf('/').rect)", 10),
        )
        p.shot("everything.png")
        p.click("#map-project")
        check(
            "project button re-scopes the map",
            p.wait(
                "window.glanceMap.scopeRoot() === %s" % json.dumps(PROJ),
                10,
            ),
            p.js("window.glanceMap.scopeRoot()"),
        )
        check("camera inside the project again", centre_inside())

        p.key("Escape")
        time.sleep(0.3)
        p.click("#menu")
        time.sleep(0.5)
        picked = p.js(
            "(() => { const li = [...document.querySelectorAll('#agent-list li[data-id]')]"
            ".find(x => x.textContent.indexOf('p-agent') >= 0); if (!li) return false;"
            " li.click(); return true; })()"
        )
        check("project agent row is clickable", picked)
        check(
            "chat dock opens for the selected agent",
            p.wait("!document.getElementById('chat-dock').hidden", 8),
            p.js("document.getElementById('chat-dock').hidden"),
        )
        frac = p.js(
            "(() => { const r = document.getElementById('chat-dock').getBoundingClientRect();"
            " return r.height / window.innerHeight; })()"
        )
        check("dock is about the bottom third", 0.24 <= (frac or 0) <= 0.42, frac)
        p.shot("chat.png")

        p.click("#say")
        p.type("#say", "hello dock chat")
        p.key("Enter")
        check(
            "sent message appears as a user bubble",
            p.wait(
                "document.getElementById('chat-log').textContent.indexOf('hello dock chat') >= 0",
                14,
            ),
            p.js("document.getElementById('chat-log').textContent.slice(0, 300)"),
        )
        check(
            "input disabled while the agent works",
            p.wait("document.getElementById('say').disabled === true", 8),
            p.js("document.getElementById('say').disabled"),
        )
        p.shot("chat-busy.png")

        def inject(ev):
            return p.js(
                "(() => { const seq = ((S.events[S.events.length - 1] || {}).seq || 0) + 1;"
                " apply(Object.assign({ seq, ts: Date.now() / 1000, session: sessionId }, %s));"
                " return true; })()" % json.dumps(ev)
            )

        inject({"agent": "main", "kind": "say", "detail": "hello from the agent", "icon": "say"})
        check(
            "assistant say renders as a bubble",
            p.wait(
                "document.getElementById('chat-log').textContent.indexOf('hello from the agent') >= 0",
                6,
            ),
            p.js("document.getElementById('chat-log').textContent.slice(0, 240)"),
        )
        inject(
            {
                "agent": "main",
                "kind": "gate",
                "phase": "start",
                "id": "e2e-gate-1",
                "icon": "gate",
                "detail": "run this command?",
                "target": "build",
                "data": {"request": "command"},
            }
        )
        check(
            "open gate renders inline approve",
            p.wait(
                "document.querySelector('#chat-requests [data-d=\"approve\"]') !== null",
                6,
            ),
            p.js("document.getElementById('chat-requests').textContent.slice(0, 240)"),
        )
        p.js("document.querySelector('#chat-requests [data-d=\"approve\"]').click()")
        check(
            "inline approve posts an answer (server rejects the synthetic gate)",
            p.wait(
                "document.querySelector('#chat-requests .err') !== null",
                8,
            ),
            p.js("document.getElementById('chat-requests').textContent.slice(0, 240)"),
        )
        p.js("document.getElementById('dock-close').click()")
        check(
            "close hides the dock and shows reopen",
            p.wait(
                "document.getElementById('chat-dock').hidden === true"
                " && document.getElementById('chat-reopen').hidden === false",
                6,
            ),
        )

        p.js("window.glanceMap.select(%s).then(() => true)" % json.dumps(PROJ + "/hello.py"))
        check(
            "selecting a file opens the editor in the dock",
            p.wait(
                "!document.getElementById('file-view').hidden"
                " && !!document.querySelector('#file-view .code-edit')",
                12,
            ),
            p.js(
                "document.getElementById('file-view').textContent.slice(0, 240)"
            ),
        )
        content0 = p.js("document.querySelector('#file-view .code-edit').value")
        check("editor loads the whole file", 'print("hello project")' in (content0 or ""), content0)
        gutter = p.js("document.querySelector('#file-view .code-gutter').textContent")
        check("line gutter rendered", "2" in (gutter or ""), gutter)
        p.shot("editor.png")

        new_content = 'print("hello dock")\n# second line\n'
        p.js(
            "(() => { const ta = document.querySelector('#file-view .code-edit');"
            " ta.value = %s; ta.dispatchEvent(new Event('input', { bubbles: true })); })()"
            % json.dumps(new_content)
        )
        check(
            "editing enables Save",
            p.wait("!document.querySelector('#file-view .file-save').disabled", 6),
        )
        p.click("#file-view .file-save")
        check(
            "save reports Saved",
            p.wait(
                "document.querySelector('#file-view .file-state').textContent === 'Saved'",
                10,
            ),
            p.js("document.querySelector('#file-view .file-state').textContent"),
        )
        with open(os.path.join(PROJ, "hello.py")) as fh:
            on_disk = fh.read()
        check("saved content is on disk", on_disk == new_content, repr(on_disk))

        p.js(
            "(() => { const ta = document.querySelector('#file-view .code-edit');"
            " ta.value = ta.value + 'unsaved\\n';"
            " ta.dispatchEvent(new Event('input', { bubbles: true })); })()"
        )
        time.sleep(0.3)
        p.click("#dock-back")
        time.sleep(0.4)
        check(
            "dirty back asks first",
            p.js("document.getElementById('file-view').hidden") is False
            and p.js("document.getElementById('dock-back').textContent") == "Discard?",
            p.js("document.getElementById('dock-back').textContent"),
        )
        p.click("#dock-back")
        check(
            "second back returns to chat",
            p.wait(
                "!document.getElementById('chat-view').hidden"
                " && document.getElementById('chat-log').textContent.indexOf('hello dock chat') >= 0",
                8,
            ),
        )

        with open(os.path.join(PROJ, "blob.bin"), "wb") as fh:
            fh.write(b"\x00\x01\x02binary")
        p.js("window.glanceMap.reloadPath(%s)" % json.dumps(PROJ))
        time.sleep(1.2)
        p.js("window.glanceMap.select(%s).then(() => true)" % json.dumps(PROJ + "/blob.bin"))
        check(
            "binary file shows an error, not an editor",
            p.wait(
                "!!document.querySelector('#file-view .file-error')"
                " && !document.querySelector('#file-view .code-edit')",
                12,
            ),
            p.js("document.getElementById('file-view').textContent.slice(0, 240)"),
        )
        p.click("#dock-back")
        check(
            "back from a binary returns to chat",
            p.wait("!document.getElementById('chat-view').hidden", 6),
        )
        check("no page errors", p.js("window.__errs") == [], p.js("window.__errs"))
    finally:
        chrome.kill()

    print("ALL PASS" if not fails else "%d check(s) failed" % len(fails))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
