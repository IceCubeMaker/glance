"""E2E test for the Org view through the UI."""
import json, os, sys, time, urllib.request, urllib.error, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch

BASE = sys.argv[1]
OUTDIR = sys.argv[2]
PROVIDER, MODEL = (sys.argv[3], sys.argv[4]) if len(sys.argv) > 4 else ("testbox", "tb-1")
fails = []

def check(n, ok, info=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else " -- " + str(info)), flush=True)
    if not ok: fails.append(n)

def api(path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json", "X-Glance": "1"}
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method if method != "GET" or body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            payload = json.load(e)
        except Exception:
            payload = {"error": str(e)}
        payload["status"] = e.code
        return payload

chrome, p = launch(OUTDIR)
try:
    # create two idle agents via API (no prompt), as the brief requires
    root = "/tmp/glance-orgui/projroot"
    os.makedirs(root, exist_ok=True)
    a = api("/api/run", "POST", {"provider": PROVIDER, "model": MODEL, "root": root, "title": "Agent A"})
    b = api("/api/run", "POST", {"provider": PROVIDER, "model": MODEL, "root": root, "title": "Agent B"})
    sid_a = a.get("session")
    sid_b = b.get("session")
    check("agent A created via API", bool(sid_a), a)
    check("agent B created via API", bool(sid_b), b)
    # add them to org
    ra = api("/api/org", "POST", {"op": "add_agent", "args": {"agent_id": sid_a}})
    rb = api("/api/org", "POST", {"op": "add_agent", "args": {"agent_id": sid_b}})
    check("agent A added to org", ra.get("ok") is True, ra)
    check("agent B added to org", rb.get("ok") is True, rb)

    p.call("Emulation.setDeviceMetricsOverride", width=1280, height=900, deviceScaleFactor=1, mobile=False)
    p.call("Page.addScriptToEvaluateOnNewDocument", source="window.__errs=[];addEventListener('error',e=>__errs.push(String(e.message)));addEventListener('unhandledrejection',e=>__errs.push(String(e.reason)));")
    p.call("Page.navigate", url=BASE + "/"); time.sleep(1.5)

    # Open Org
    p.click("#map-org"); p.wait("!!document.getElementById('org') && !document.getElementById('org').hidden", 5)
    p.shot("1-org-open.png")
    check("Org view visible", p.js("!!document.getElementById('org')") and not p.js("document.getElementById('org').hidden"))
    check("no JS errors (init)", p.js("window.__errs.length === 0"), p.js("window.__errs"))

    # Add project via API
    proj_resp = api("/api/org", "POST", {"op": "create_project", "args": {"name": "Test Proj", "description": "A test project", "root": root, "tests": [{"name": "true", "command": "true"}]}})
    proj = proj_resp.get("org", {})
    pid = list(proj.get("projects", {}).keys())[0] if proj.get("projects") else None
    check("project created via API", pid is not None, proj_resp)

    # Add a desk via API
    desk_resp = api("/api/org", "POST", {"op": "create_desk", "args": {"project_id": pid, "name": "Test Desk"}})
    desk = desk_resp.get("result")
    check("desk created via API", desk is not None, desk_resp)

    # Add a role with read+write
    role_resp = api("/api/org", "POST", {"op": "create_role", "args": {"name": "dev", "description": "developers", "permissions": ["read", "write"]}})
    role = role_resp.get("result")
    check("role created via API", role is not None, role_resp)

    # Add a seat for the role at the desk
    seat_resp = api("/api/org", "POST", {"op": "create_seat", "args": {"desk_id": desk["id"], "role_id": role["id"]}})
    seat = seat_resp.get("result")
    check("seat created via API", seat is not None, seat_resp)

    # Grant role to both agents
    grant_a = api("/api/org", "POST", {"op": "grant_role", "args": {"agent_id": sid_a, "role_id": role["id"]}})
    check("role granted to A", grant_a.get("ok") is True, grant_a)
    grant_resp = api("/api/org", "POST", {"op": "grant_role", "args": {"agent_id": sid_b, "role_id": role["id"]}})
    check("role granted to B", grant_resp.get("ok") is True, grant_resp)

    # Sit agent A
    seat_a = api("/api/org", "POST", {"op": "sit", "args": {"agent_id": sid_a, "seat_id": seat["id"]}})
    check("agent A seated", seat_a.get("ok") is True, seat_a)

    # let UI poll/refresh
    p.js("window.__errs=[]");  # clear
    time.sleep(2.5)
    p.call("Page.reload"); time.sleep(1.5)
    p.js("if(document.getElementById('org').hidden) document.getElementById('map-org').click()")
    p.wait("!!document.getElementById('org') && !document.getElementById('org').hidden", 5)
    time.sleep(1)
    p.shot("2-seat-a-chipped.png")

    # Check B's Seat select does not offer the occupied seat
    seat_select_js = "(() => { const el = document.querySelector('#org .agent-card[data-sid=' + JSON.stringify(%s) + '] select.seat-select'); return el ? el.outerHTML : null; })()" % json.dumps(sid_b)
    # simpler: build selector in python
    seat_select_js = "(() => { const el = document.querySelector('#org .agent-card[data-sid=' + JSON.stringify(" + json.dumps(sid_b) + ") + '] select.seat-select'); return el ? el.outerHTML : null; })()"
    seat_select = p.js(seat_select_js)
    check("B has seat select element", seat_select is not None, seat_select)
    if seat_select is not None:
        seat_options_js = "(() => { const el = document.querySelector('#org .agent-card[data-sid=' + JSON.stringify(" + json.dumps(sid_b) + ") + '] select.seat-select'); return el ? Array.from(el.options).map(o => o.value) : []; })()"
        seat_options = p.js(seat_options_js) or []
        check("B's seat select doesn't include A's seat slot", not any(o == seat["id"] for o in seat_options), seat_options)

    # Add a task via UI
    # fill the first project's task form
    p.type("#org .new-task-title", "test task")
    p.type("#org .new-task-text", "test task text")
    # select role if present
    p.js("(() => { const s=document.querySelector('#org .new-task-role'); if(s && s.options.length){ s.value=s.options[0].value; } })()")
    p.click("#org .add-task-btn")
    p.wait("document.querySelectorAll('#org .task-row').length >= 1", 5)
    check("task added and listed open", p.js("document.querySelectorAll('#org .task-row').length >= 1"), p.js("document.querySelector('#org') ? document.querySelector('#org').innerText.slice(0,500) : 'no org'"))
    p.shot("3-task-added.png")

    # Duplicate agent A
    dup_resp = api("/api/org", "POST", {"op": "duplicate", "args": {"agent_id": sid_a}})
    check("duplicate operation succeeded", dup_resp.get("ok") is True, dup_resp)
    # verify a new agent exists in org
    org_after = dup_resp.get("org", {})
    new_agent_ids = [aid for aid in (org_after.get("agents") or {}) if aid != sid_a and aid != sid_b]
    check("duplicate created new agent", len(new_agent_ids) >= 1, list((org_after.get("agents") or {}).keys()))
    p.shot("4-duplicate-new-agent.png")

    # Run tests and see ✓
    r = api("/api/org", "POST", {"op": "run_project_tests", "args": {"project_id": pid}})
    check("tests ran successfully", r.get("ok") is True, r)
    time.sleep(0.5)
    p.call("Page.reload"); time.sleep(1.2)
    p.js("if(document.getElementById('org').hidden) document.getElementById('map-org').click()")
    p.wait("!!document.getElementById('org') && !document.getElementById('org').hidden", 5)
    time.sleep(1)
    p.shot("5-tests-passed.png")

    # A 400 (e.g. delete the occupied seat) shows a flash
    r400 = api("/api/org", "POST", {"op": "delete_seat", "args": {"seat_id": seat["id"]}})
    check("delete occupied seat returns 400", r400.get("status") == 400 or "error" in r400, r400)
    if "error" in r400:
        check("400 error message shown", len(r400.get("error", "")) > 0, r400.get("error"))

    # trigger the 400 via UI to see flash
    # try clicking delete on the occupied seat in UI
    p.js("window.__errs=[]")
    # find the seat's delete button and click it
    p.js("(() => { const b = document.querySelector('#org .del-seat[data-sid=' + JSON.stringify(" + json.dumps(seat["id"]) + ") + ']'); if(b) b.click(); })()")
    time.sleep(1)
    p.shot("6-400-flash.png")

    # Type into a field during two poll cycles and check the text survives
    # focus a name input and type
    p.click("#org .proj-name")
    p.type("#org .proj-name", "X")
    time.sleep(4.5)  # >2 poll cycles
    val = p.js("(() => { const el = document.querySelector('#org .proj-name'); return el ? el.value : null; })()")
    check("typed text survives poll cycles", val is not None and val.endswith("X"), val)
    check("no JS errors (typing)", p.js("window.__errs.length === 0"), p.js("window.__errs"))
    p.shot("7-typing-survives.png")

    # Summary
    print("FAILED: " + ", ".join(fails) if fails else "ALL PASS")
finally:
    try: chrome.terminate()
    except Exception: pass
