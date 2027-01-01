# Project-first glance: folder projects, scoped map, mobile chat dock, file editor

> **For agentic workers:** Implement task-by-task. Read the companion code map
> `2027-01-01-code-map.md` first — it has every `file:line` reference. Checkboxes `- [ ]` track steps.
> **Do NOT git commit or push unless Franz explicitly asks.** Build on the current dirty working tree; never revert the WIP.

**Goal:** Make glance project-first: create a project by choosing a folder (empty allowed) before adding agents; the map is locked to that folder while the global Everything world map becomes a separate view; on phones the selected agent's chat (transcript + approvals + input) occupies the bottom third; selecting a file replaces that panel with an editable code view that saves.

**Architecture:** Reuse the existing `org.py` project entity (it already has `root`, `/api/org` create/update, `check_root` validation) — do NOT add a parallel project store. The missing work is mostly frontend state/DOM/CSS plus three small backend additions: full-file read, file write op, and a user-chat event. The map gains an explicit scope/root abstraction inside the existing single `createMap` instance (do not re-create the map on scope change).

**Tech Stack:** Python 3.13 stdlib HTTP server (no new deps); vanilla JS + Canvas, no build step; CSS with existing `--*` tokens; Chromium CDP e2e tests in `tests/`.

**Spec:** Franz's requests in this session (2027-01-01) + the decisions below. Code facts: `docs/superpowers/plans/2027-01-01-code-map.md`.

## Locked product decisions

1. **Project = a chosen folder.** Picker browses folders (`GET /api/dirs`), validates (`GET /api/checkroot`), creates an org project (`POST /api/org {op:"create_project"}`) with `root` = chosen absolute path. Empty folders are valid. Project `name` defaults to the folder basename.
2. **Agents require a project.** `#new` is gated: with no current project it opens the project picker; the New-agent dialog shows the project and sends `root: project.root` in the existing `/api/run` body (backend already grants rw on root, `agent.py:973-975`).
3. **Map is locked to the project folder** (no zoom/pan/double-click/WASD/`zoomTo` navigation above it; world devices/servers/github layers hidden). **Everything is a separate top-level view** that restores today's `@` world exactly. Whole PC / Devices are sub-actions of Everything.
4. **Top-bar project switcher** (current project name + menu: switch, New project, archived toggle). A full-screen-on-phone picker appears automatically only when there are zero projects (with a "Browse Everything" escape).
5. **Existing root-less sessions are archived, not deleted:** hidden from the sidebar by default, remain on disk and in `events.jsonl`; an "Archived agents (n)" toggle in the project menu reveals them.
6. **Mobile (<=760px):** map top ~2/3; new bottom `#chat-dock` ~33vh. Selecting an agent opens its chat (transcript + inline approve/deny/answer + input + Stop). Selecting a **file** opens the editor state in the same dock (back returns to chat). Folder selection keeps the existing `#selpanel` sheet, repositioned above the dock.
7. **File editor is editable + Save now** (Franz chose this). Full bytes via a new `GET /api/file` (NOT the 64 KiB canvas preview); save via new `fsop` op `write`, confined to the current project root server-side plus existing `fileops._refuse` protections.
8. **Desktop (>760px) layout stays as it is today** (top-bar say box, right agent panel, `#drawer`); the chat dock is mobile-only. The file editor renders in the existing `#drawer` on desktop.
9. Turn-based chat semantics are unchanged: the input is disabled while the agent runs (with Stop); do NOT add mid-run message queuing in this change.

## Global constraints

- No new Python dependencies, no npm/build, no framework. Match surrounding style (the JS is plain ES2020, `var/let/const` mixed — follow the file you edit).
- Every POST goes through the existing `post()` helper (sets `X-Glance: 1`); body limit 1 MB.
- **Never restart/stop the live `glance.service` (127.0.0.1:47761, pid in systemd).** Run dev/e2e servers on a scratch port (e.g. 47810) with `GLANCE_STATE=/tmp/opencode/glance-feat/state` and a temp providers file. Do not use 47797 (all-e2e) or 47791/2/4/6/8/9 (other sessions).
- Test browser: system has no `chromium` on PATH. Use the shim already prepared: `PATH=/tmp/opencode/shim:$PATH` (symlink to Playwright Chrome for Testing 153). Python websocket-client is in `/tmp/opencode/glance-e2e-venv/bin/python` (also has qrcode). The nix-shell channel workaround in `tests/all-e2e.sh` is broken on this Debian box.
- Mobile breakpoint is **760 px**. All dock/editor controls >=44 px touch targets; no clipped/overflowing labels (the `ui-text-guard` hook can bounce the session).
- Do not weaken agent grants, claims, the sandbox, or `_refuse` protected-file rules. The project lock is a UI scope; the new write endpoint still enforces server-side containment.
- Fresh state (no org project, empty localStorage) MUST boot to today's Everything world: `tests/e2e_map.py`, `e2e_world.py`, `e2e_phone.py`, `e2e_install.py` assume this. Project mode is opt-in via a selected project.
- Keep the SSE event contract: `events.KINDS` is a closed tuple; the new user message reuses kind `"say"` with `agent:"user"`.

## Review focus (most likely to bite)

1. **No-project regression:** with no selected project the app and all existing e2e tests must behave exactly as before (world at boot, `#sayform` in header on desktop).
2. **Scope lock completeness:** every navigation path (wheel, pinch, drag, double-tap, WASD/QE, `zoomTo`, Agent button) must stay inside the project; no `/api/fs?path=/` or parent fetch while scoped; Everything must fully restore the world (nodes, devices, dock, links).
3. **Chat correctness:** bubbles keyed by `seq`; SSE reconnect replays events without duplicates; the first prompt (already in the `start` event) is not rendered twice; each gate/ask renders its controls once and answers via `/api/answer` exactly once.
4. **Editor data integrity:** load the WHOLE file (a >64 KiB file must not open truncated), reject binary/non-UTF-8, atomic save, preserve existing file mode, reject path traversal and paths outside `root` and protected paths; unsaved-changes guard on Back.
5. **Mobile geometry:** dock is ~33vh and the map canvas actually resizes (trigger the map's resize path); `#selpanel`, `#drawer`, `#attention`, `#plan-wrap` sheet and `#tiles` must not stack under/over the dock; long code lines scroll instead of clipping; 44 px targets.
6. **Project switching:** closes/reopens SSE via the existing `switchSession` path, re-scopes the map, re-filters the sidebar, and never leaks the previous project's agents/files.

## Key existing contracts (verified)

- `events.Session.emit(kind, phase=None, agent="main", **fields)` — `glance/events.py:70`.
- `POST /api/run` already accepts `root` (`server.py:754-772`); `agent._start` creates `grants=[{path:root,mode:"rw"}]` (`agent.py:963-981`).
- `GET /api/dirs?path=&hidden=1` → `{path, parent, entries:[{name,git?,net?}], more, shortcuts}` (`server.py:411-458`). `GET /api/checkroot?path=` → `{ok,error?}` (`server.py:253-259`).
- `POST /api/org` `{op:"create_project", args:{name, root, description?}}`; org projects are stored as a **dict keyed by id** (`org.py:189`), so the frontend must `Object.values(snapshot.projects)`. `create_project` signature `org.py:520-578`; `root` is validated server-side via `tools.check_root` (`server.py:684-688`).
- `POST /api/fsop` (`server.py:709-721`) currently supports `mkdir|touch|trash`; `fileops._refuse(p, what)` (`fileops.py:22-32`) blocks protected/system/ancestor-of-home/net-mount.
- `GET /api/preview` is bounded (64 KiB / 400 lines, `preview.py:100-118`) — do NOT use it for the editable buffer.
- Chat send: `say()` handler `server.py:777-792` → `Runner.say(text, free=)` (`agent.py:499-511`); returns `True` or an error string.
- Request controls are reusable: `requestHtml(n)` + `wireRequest(box, sid, n)` in `web/needs.js:1-69`; open gates/asks from `openOf(kind)` (`app.js:2146-2151`).
- Map public API + creation: `createMap(canvas, hooks)` (`map.js:3`), returned object `map.js:2326-2375`; world node `@` built in `map.js:48-49`; `zoomTo` root handling `map.js:2098-2122`; camera clamp points around `map.js:652` and `2067`; pointer selection hook `app.js:2655-2658`; `renderSelPanel` `app.js:1557-1752`.
- Mobile CSS blocks: `style.css:2421-2646` (first 760 pass), `2649-2785` (phone sheets), `2787-2843` (org). Current mobile `main` grid `style.css:2496-2501` overridden `2671-2673`; agent full-screen sheet `2719-2734`.

---

## Task 1 — Backend: full file read + atomic write

**Files:**
- Modify: `glance/fileops.py` (add `MAX_EDIT_BYTES`, `read_text`, `write`)
- Modify: `glance/server.py` (add `GET /api/file` near `:240`; add `"write"` branch in `_fsop` `:709-721`)
- Test: `tests/test_fileops.py` and/or `tests/test_server.py` (follow their temp-state/Server harness)

**Interfaces:**
```python
MAX_EDIT_BYTES = 5 * 1024 * 1024
def read_text(path: str) -> str: ...          # resolve; must be a regular file; size <= cap; utf-8 strict
def write(path: str, content: str, root: str | None = None) -> str:
    # resolve target; _refuse(p, "edit"); if root: resolve root and require p == root or tools._inside(p, root)
    # content str and len(content.encode()) <= MAX_EDIT_BYTES; atomic tmp+replace in same dir;
    # preserve existing st_mode (os.stat before replace); return str(p)
```
- `GET /api/file?path=...&root=...` → `200 {path, content, size}`; `400/403/409` via `self._error`. Enforce: path required; `read_text` errors mapped to 409; if `root` given and target outside → 403.
- `POST /api/fsop` write body: `{op:"write", path, content, root?}`; validate `content` is `str` and byte length ≤ cap (400 otherwise); call `fileops.write`; call `fsview.forget(path)` and `fsview.forget(str(parent))`; return `{ok:true, path}`.

- [ ] **Step 1:** Add failing tests: (a) write→read round trip and overwrite keeps file mode; (b) `/api/file` returns >64 KiB content whole; (c) `/api/file` on a NUL/binary file errors; (d) write with `root` rejects `../` escape and an absolute path outside root; (e) write to a `_refuse`d protected path (`~/.ssh/x`) is rejected; (f) oversized content → 400.
- [ ] **Step 2:** Run and see them fail: `cd /home/franz/glance && /tmp/opencode/glance-e2e-venv/bin/python -m unittest tests.test_fileops tests.test_server -v 2>&1 | tail -40` (the venv has websocket-client; system python3 also works for these).
- [ ] **Step 3:** Implement `read_text`, `write`, the route and fsop branch. Map `fileops.OpError` to 409 (as existing fsop does); map `ValueError`/`UnicodeError`/`OSError` sensibly.
- [ ] **Step 4:** Re-run; all pass. Also run `python3 -m unittest tests.test_server tests.test_fileops` green.
- [ ] **Step 5:** Checkpoint only — do NOT commit.

## Task 2 — Backend: emit the user's chat message as an event

**Files:** `glance/server.py:777-792` (`say`); test in `tests/test_server.py`.

**Interface:** after `ok = r.say(...) is True`, resolve `s = events.get(body.get("session"))` and `s.emit("say", agent="user", detail=text)`. Emit only on success.

- [ ] **Step 1:** Failing test: start the in-process server, monkeypatch `glance.agent.runner_for` to return a fake runner with `say(text, free=False)` returning `True` and `stop()`; create a real session via `events.create({...})`; POST `/api/say` with `X-Glance:1`; GET `/api/events?session=<sid>`; assert an event `kind=="say"`, `agent=="user"`, `detail==text` exists exactly once.
- [ ] **Step 2:** Run → fails (no user event).
- [ ] **Step 3:** Add the emit in `say()`.
- [ ] **Step 4:** Re-run → passes. Do NOT commit.

## Task 3 — Project state, picker dialog, top-bar switcher, agent gating + archive filter

**Files:**
- Modify: `web/index.html` (header switcher button+menu; `#projectdlg` with name input, path/breadcrumb, `#pick-list`, selected path, error, Create/Cancel)
- Modify: `web/app.js` (boot org fetch; project state/helpers; picker; switcher; gate `#new` at `:2462-2466`; `#go` body at `:2475-2481`; sidebar filter `renderSidebar` `:472-573`)
- Modify: `web/style.css` (dialog + menu; mobile full-screen sheet; >=44 px rows)
- Check: `tests/test_ui_registry.py` / `glance/ui_action.py` — if an id/handler inventory is enforced, update it.

**State/contracts:**
- `localStorage["glance-project"]` = project id; `localStorage["glance-show-archived"]` = `"1"`.
- Boot: `GET /api/org` → snapshot; normalize projects with `Object.values(snap.projects || {})`. Resolve stored id; if missing, `currentProject = null` (do NOT auto-pick the first project — fresh test profiles must stay in Everything).
- `currentProject()` / `projectRoot()` (normalize trailing `/`).
- Picker: load `GET /api/dirs?path=<p>`; render `entries` (folders; show git dot); clicking a folder enters it; "Choose this folder" selects `data.path`; name input defaults to basename; on Create: `POST /api/org {op:"create_project", args:{name, root:selectedPath}}` → use returned snapshot, set current id, persist, `selectProject(id)`. Show `check_root`/create errors in the dialog `.err`.
- Switcher menu: current folder path, each project (click → `selectProject`), New project, archived toggle with count of root-less sessions.
- `selectProject(id)`: set state+storage; close menu; if a map scope API exists (Task 4) call it; re-render sidebar; close any open session? Keep current session only if it belongs to the project, else `switchSession(null)`/show empty state.
- Gate: `#new` click → if `!currentProject()`: open `#projectdlg` (do not open `#newdlg`); else open `#newdlg` and show a read-only "Project: <name> — <root>" row. `#go` body adds `root: projectRoot()`.
- Sidebar filter: when a project is current, list sessions whose normalized `root === projectRoot()`; root-less sessions are hidden unless archived toggle on (then shown with an "Archived" tag). When no project, show all non-archived as today (so Everything remains usable).

- [ ] **Step 1:** Add a CDP e2e `tests/e2e_projects.py` (copy launch/arg pattern from `e2e_install.py`/`e2e_phone.py`; takes `BASE OUT STATE`): fresh state + temp project dir; load `/`; click `#new`; assert `#projectdlg` opens; drive the picker into the temp dir (or set its path input + dispatch, using `/api/dirs`), set name, Create; assert switcher label and `localStorage["glance-project"]`; reload → still selected; click `#new` → `#newdlg` shows project; submit with the fake `testbox` provider (write a temp providers file like `all-e2e.sh:10`) → poll `GET /api/sessions` → newest has `root` equal to the project path.
- [ ] **Step 2:** Watch it fail, then implement.
- [ ] **Step 3:** Run `PATH=/tmp/opencode/shim:$PATH /tmp/opencode/glance-e2e-venv/bin/python tests/e2e_projects.py http://127.0.0.1:47810 /tmp/opencode/glance-feat/p1 <state>` against a scratch server you start with `GLANCE_STATE=/tmp/opencode/glance-feat/state GLANCE_PROVIDERS_FILE=... python3 -m glance.server --port 47810`; iterate until green.
- [ ] **Step 4:** Run `tests/e2e_install.py` and `tests/e2e_phone.py` against the same scratch server (phone test can point at scratch too) — must stay green (adjust only if a surface intentionally changed).

## Task 4 — Locked project map scope + separate Everything view

**Files:** `web/map.js` (scope state + scope-aware root/draw/nav/clamp + public `setScope/scopeRoot`), `web/app.js` (`setMapView`, toolbar wiring `:2671-2680`, boot default, `switchSession` zoom `:712-715`), `web/index.html` (add `#map-project` chip before `#map-all`), `web/style.css` (active chip).

**Design (pick the low-risk variant that meets acceptance):**
- Add `let scopeRoot = null` inside `createMap`; expose `setScope(root|null)`, `scopeRoot()`.
- When scoped: the drawn/laid-out tree root is the project folder node (not `world`); world-only layers (`drawDevices`, world links, server/github columns, `@` handling) are skipped; `zoomTo` resolves and walks from the scope node and ignores/redirects paths outside it; double-click at the scope root stays; clamp wheel/pinch/drag/pan and WASD so the camera cannot leave the subtree (use the existing clamp points near `map.js:652,2067`); never request an ancestor `/api/fs?path=...` above root.
- `setScope(null)` restores the exact current world behaviour (re-show world, devices, dock links; `fit()`).
- After scope/viewport changes call the map's existing resize/redraw path (find the `ResizeObserver`/`resize` listener; dispatch `window.dispatchEvent(new Event('resize'))` if needed).
- App view state: `mapView = "project" | "everything"`. `setMapView("project")` requires a project: `MAP.setScope(root)` then zoom/fit the root; mark `#map-project` active. `setMapView("everything")`: `MAP.setScope(null); MAP.fit()`; mark `#map-all` active. `#map-fit` (Whole PC) and `#dock-toggle` (Devices) switch to Everything first, then run their existing action. `#map-agent` zooms to the agent root within the current scope.
- Boot default: if a current project exists, enter project view after the org snapshot + map ready; otherwise Everything + `MAP.fit()` exactly as today.
- Acceptance test in `e2e_projects.py`: after selecting the project, assert `MAP.scopeRoot()` is the folder; simulate zoom-out/double-click-at-root/drag and assert camera stays within the root rect and no `/api/fs` request for an ancestor path (wrap `window.fetch` before selection to record paths); switch to Everything → world node/devices return and `#map-all` active.

- [ ] **Step 1:** Add the failing scope assertions to `e2e_projects.py`; also run `node tests/js_fileops.js` to ensure the map's node test harness still loads.
- [ ] **Step 2:** Implement `setScope` + clamping + toolbar.
- [ ] **Step 3:** Green `e2e_projects` scope section; run `e2e_phone.py`, `e2e_install.py`; if feasible `e2e_world.py` and `e2e_map.py` (they may need a provider — map/grant assertions mostly work even if the model call fails; report honestly).
- [ ] **Step 4:** Screenshot project map + Everything at 390×844 and 1366×900 via `tests/shot.py` or the CDP helper; inspect them.

## Task 5 — Mobile bottom-third chat dock (transcript + approvals + input)

**Files:** `web/index.html` (add `#chat-dock` with `#dock-head`, `#chat-log`, `#chat-requests`, `#chat-input-slot`; keep `#sayform` where it is in the header as the desktop anchor), `web/app.js` (dock state, `renderChat`, form relocation, selection wiring, busy state), `web/style.css` (new mobile dock section inside/after the 760 blocks; desktop `#chat-dock{display:none}` and header form unchanged).

**Behaviour:**
- At `matchMedia("(max-width:760px)")`: move the existing `#sayform` node into `#chat-input-slot` (a placeholder in the header keeps its desktop position; moving nodes keeps the `:2495-2510` submit listener). On desktop move it back. Add a dock Stop button that invokes the same stop path as `#stop`.
- Dock header: agent colour dot + name + status; tabs/buttons: Chat, Activity (opens the existing `#tiles` strip/sheet), Details (opens `#plan-wrap` agent sheet by removing `agent-sheet-closed`), close ✕ (hides dock, shows a small floating 💬 reopen button). Back arrow `#dock-back` is shown only in file state (Task 6).
- `renderChat()`: incremental — track last rendered `seq`; append bubbles for new `say` events (`agent==="user"` → right/user style; otherwise agent colour/name + prose). For new tool-kind events append a compact row (icon via `web/icons.js`, label/target; click → existing `openEvent(ev)`). Render open `gate`/`ask` events for the selected session into `#chat-requests` using `requestHtml`/`wireRequest` from `needs.js`; re-render that slot when events change. Auto-stick to bottom unless the user scrolled up.
- `renderControls()` (`app.js:2153-2168`): on mobile when dock is open, do NOT hide the form while busy — disable `#say`/checkbox and show Stop; keep current hide behaviour on desktop.
- Selecting an agent (`switchSession` `:684-717`, sidebar row `:545-554`) opens the dock in chat state with that agent. No agent selected → dock shows an empty state ("Select an agent, or + New") and does not render a log.
- Mobile layout: rework the 760 `main` grid (`style.css:2671-2673`) so rows are `minmax(0,1fr) min(33vh,300px)` and `#chat-dock` is row 2; take `#plan-wrap` and `#tiles` out of grid flow on mobile (fixed sheets / hidden until their dock tab). Reposition `#selpanel` mobile bottom offset to `calc(min(33vh,300px) + 16px)` so a folder sheet sits above the dock; cap its height so it fits. Ensure the map resizes after the dock appears.
- Avoid duplicate approval cards: on mobile, when the dock shows the selected session's requests, `renderAttention` should skip that same session's top card (add a body/state flag the attention renderer checks).

- [ ] **Step 1:** Extend `e2e_projects.py` chat section (use a tiny fake OpenAI-compatible server on an ephemeral port returning one final text message, declared via a temp providers file with `api:"openai"`; OR assert against a `--replay fixtures/demo.jsonl --instant` server for assistant bubbles and a live fake for send). Assert: selecting the agent shows `#chat-dock` with height ≈ 33vh; existing `say` events render bubbles; typing + submit calls `/api/say` and the user bubble appears (Task 2 event); an open gate renders Approve/Deny and clicking posts `/api/answer` once.
- [ ] **Step 2:** Implement; iterate.
- [ ] **Step 3:** `e2e_phone.py` + `e2e_install.py` green; run the text-clip mobile flow (Task 8) and inspect a chat screenshot.

## Task 6 — File editor state in the dock (+ desktop drawer)

**Files:** `web/app.js` (`openFileCode(path)`, editor render/save, dock router), `web/index.html` (`#file-view` inside dock), `web/style.css` (`.code-view`, gutter, textarea, Save/Back; desktop drawer editor).

**Behaviour:**
- Map selection hook (`app.js:2655-2658`): if selected node is a **file**:
  - mobile (`<=760`): open the dock in `"file"` state, show `#dock-back`, hide chat pane; call `openFileCode(path)`.
  - desktop: open `#drawer` and render the same editor component there.
  - Folders keep `renderSelPanel` (mobile sheet above dock).
- `openFileCode(path)`: `GET /api/file?path=...&root=<projectRoot>`; for text render a gutter + `<textarea class="code-edit" wrap="off">`; sync gutter scroll and line count; mark dirty on input; Save → `POST /api/fsop {op:"write", path, content, root}` → clear dirty, `MAP.reloadPath(parent)` (existing API), brief "Saved". Back: if dirty confirm (use the existing `confirm`/dialog style; a simple `window.confirm` is acceptable only if the codebase already uses it — otherwise a small inline confirm); then return to chat (or close dock if no agent).
- Non-text/binary: show kind/size and, for images, the existing `/api/thumb` (or `/api/raw` for image/model) preview; no textarea/Save.
- Long lines scroll horizontally (`white-space:pre`); gutter stays aligned; no clipped labels.

- [ ] **Step 1:** Add e2e: create `project/hello.py` with known multi-line content (incl. a >64 KiB case for the read route); reload map; tap the file; assert the editor textarea contains the full content and line gutter count; change a line; Save; read the file from disk in the test and assert the change; tap Back → `#chat-log` visible (or dock closed); binary file shows no textarea.
- [ ] **Step 2:** Implement; green.
- [ ] **Step 3:** Screenshot the editor at 390×844; inspect for clipping/alignment.

## Task 7 — Docs and full verification

- [ ] Update `FEATURES.md`: fix stale rows (`:19` new-session folder claim; `:49` removed Browse picker → new project picker; `:57` whole-PC; `:68` selection; `:71` Everything) and add rows for project-first/locked map/separate Everything, mobile chat dock, file editor+save, archived sessions.
- [ ] Update `VERIFY.md`: add a "Project + phone chat + file editor" recipe with the scratch-server + venv + shim commands and the `e2e_projects.py` invocation; note the chromium shim/venv workaround and that `all-e2e.sh`'s nix-shell line and missing `e2e_org.py`/`e2e_browse.py` are pre-existing breakage.
- [ ] Update `README.md` Phone/Project sections briefly (project-first flow, bottom chat, file editor).
- [ ] Run and record output of: targeted unit tests; `node tests/js_fileops.js`; `e2e_install.py`; `e2e_phone.py`; `e2e_projects.py`; `tests/e2e_text_clip.sh` (compare to the documented pre-existing mobile icon findings in VERIFY.md, do not chase those); screenshots inspected.
- [ ] Spawn the `review` subagent (fresh context) on `git diff` with the goal + how to run; fix real findings.
- [ ] Report exactly what was verified and any test that could not run (e.g. provider-dependent e2e). Do NOT restart the live service. Give Franz the one deploy command for the Python changes: `systemctl --user restart glance.service` (web-only changes are already live; Tasks 1–2 need the restart).

## Deploy note

The live service runs the old Python until restarted. Frontend files are read per request (`Cache-Control: no-store`), so JS/CSS/HTML changes appear on refresh; the new `/api/file`, fsop `write`, and user-say event need the restart. The restart is a service stop/start this session did not own — ask Franz to run it (or explicitly approve it) rather than routing around the guard.
