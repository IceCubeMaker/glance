# Verifying glance

All from the repo root. Use a scratch state dir and a spare port; never your own browser session. Commands below wrap
browsers in `capped-run.sh` (a local RAM-cap helper: `systemd-run --user --scope -p MemoryMax=…` does the same); drop it if you have none.

1. Unit tests (classifier, event log, server guards, tools, sandbox escapes, agent loop with a scripted model).
   Run once with pasta on PATH (sandboxed network) and once without (no network in the sandbox):

       P=$(nix build --no-link --print-out-paths nixpkgs#passt); PATH=$P/bin:$PATH python3 -m unittest discover -s tests -t .
       python3 -m unittest discover -s tests -t .

2. Static screenshots of any moment of the demo (`snap=1` embeds the events so the page is complete on load;
   `upto=N` cuts the session after event N: 25 = error, 34 = looping, 47 = review subagent, 57 = question):

       export GLANCE_STATE=/tmp/glance-test/state
       python3 -m glance.server --port 47791 --replay fixtures/demo.jsonl --instant &
       SID=$(curl -s localhost:47791/api/sessions | python3 -c 'import json,sys;print(json.load(sys.stdin)[0]["id"])')
       /etc/nixos/scripts/capped-run.sh -m 900M -- chromium --headless=new --disable-gpu --no-sandbox \
         --user-data-dir=/tmp/glance-test/chr --hide-scrollbars --window-size=1600,1000 \
         --screenshot=/tmp/glance-test/shot.png "http://127.0.0.1:47791/?snap=1&session=$SID&upto=34"

3. Live click-through (SSE stream, hourglass, drawer on tile/station/test, Deny on the gate). Start the replay in
   real time (no --instant, speed 1 so the 5 s rebuild shows the hourglass), then:

       /etc/nixos/scripts/capped-run.sh -m 1200M -- nix-shell -p 'python3.withPackages(p:[p.websocket-client])' \
         --run "python3 tests/e2e_cdp.py http://127.0.0.1:47791 $SID /tmp/glance-test/e2e"

   Expect `ALL PASS`; screenshots in /tmp/glance-test/e2e/.

4. Real agent through the UI (costs model calls; default = free OpenRouter Nemotron). Start a plain server
   (no --replay) on a spare port and an empty scratch git repo, then:

       /etc/nixos/scripts/capped-run.sh -m 1200M -- nix-shell -p 'python3.withPackages(p:[p.websocket-client])' \
         --run "python3 tests/e2e_live.py http://127.0.0.1:47791 /tmp/glance-scratch2 /tmp/glance-test/live [provider model]"

   Checks the New dialog (bad folder error, real start), file/command tiles from a real run, a second turn via
   the say box, and Stop killing a running `sleep 120`. Free models get rate-limited: a FAIL with 429 in the
   session's error events is the provider, rerun later or pick another model.

5. Provider check without the UI (which ones answer with tool calls right now):

       python3 -c "from glance import providers as P; print(P.get('gemini','gemini-flash-latest').chat([{'role':'user','content':'Use read on a.txt'}], [{'name':'read','description':'Read','parameters':{'type':'object','properties':{'path':{'type':'string'}},'required':['path']}}]).tool_calls)"

6. Headless on another machine (REMOTE=user@host, Debian or any Linux with nix; when this one is short of RAM; never in
   the user's session), here with a local OpenAI-compatible model the remote reaches on 127.0.0.1:18081 (the providers
   override file points the `dory` entry there):

       rsync -a --delete --exclude __pycache__ tools/glance/ $REMOTE:/tmp/glance-run/
       scp tests/remote/env.sh $REMOTE:/tmp/glance-run-env.sh; scp tests/remote/live.sh $REMOTE:/tmp/glance-run-live.sh
       echo '{"dory": {"base_url": "http://127.0.0.1:18081/v1"}}' | ssh $REMOTE 'cat > /tmp/glance-run-providers.json'
       ssh $REMOTE 'chmod +x /tmp/glance-run-*.sh; systemd-run --user --scope -q -p MemoryMax=2500M /tmp/glance-run-env.sh /tmp/glance-run-live.sh dory dory'

   env.sh pulls python+websocket-client, bubblewrap, passt, chromium, git, iproute2 from nixpkgs (a non-NixOS
   nix needs the explicit flake ref). Screenshots: $REMOTE:/tmp/glance-run-out/live/. Unit tests there:
   `ssh $REMOTE 'cd /tmp/glance-run && /tmp/glance-run-env.sh python3 -m unittest discover -s tests -t .'`

7. Folder picker click-through (needs a target folder two levels under /tmp, e.g. /tmp/glance-pick/inner):

       python3 tests/e2e_browse.py http://127.0.0.1:PORT /tmp/glance-pick/inner /tmp/glance-test/browse

8. Model lists (New dialog + agent panel, priority order, saved through /api/models): needs the fake providers
   testbox and testbox2 in GLANCE_PROVIDERS_FILE (tests/all-e2e.sh writes them), then
   `python3 tests/e2e_models.py http://127.0.0.1:PORT /tmp/glance-test/models` (19 checks).
   Fallback itself: `python3 -m unittest tests.test_fallback`; live, start an agent with models
   [{"provider":"openrouter","model":"does-not/exist:free"}, {"provider":"ollama","model":"qwen3:0.6b"}] and its
   events show "... failed (HTTP 400 ...), using ollama/qwen3:0.6b instead" before the answer.

9. Agents + whole-PC map + access (two REAL agents; Dory recommended):
   `python3 tests/e2e_map.py http://127.0.0.1:PORT /tmp/glance-maptest/w /tmp/glance-maptest/out dory dory` (21 checks,
   incl. reading canvas pixels for the agent colour).

10. Delete confirm survives the 2 s sidebar redraw: `python3 tests/e2e_delete.py http://127.0.0.1:PORT OUT`; saved layout:
    `python3 tests/e2e_layout.py http://127.0.0.1:PORT OUT` (needs a replay server). WASD + Q/E keys are in e2e_map.

10b. Phone permissions (390x664, touch, starts no model): `python3 tests/e2e_phone_permissions.py URL OUT STATE_DIR` —
    folder-access waiting state/errors surviving redraws, and Approve/Deny always on screen for long commands.

12. World map (real machine data, starts no agent): `python3 tests/e2e_world.py http://127.0.0.1:PORT OUT` — areas match
    /api/fs?path=@/servers|@/devices|@/github, router panel, World / Whole PC buttons; screenshots world*.png.
    Since 2026-12-30: This PC fills the map (no world box); devices are chips in the devices dock (#dock-toggle,
    #dock .chip), servers and repos open beside This PC; the test checks the dock chips against the listings.
    Unit: tests/test_world.py (parsers on canned output, world paths never grantable).
    Servers: the same test opens a reachable server's /home over ssh and checks /root/.ssh is refused (INFO when no
    server answers); unit tests/test_remote.py runs the real remote program locally and through a fake ssh.

13. UI glitches (starts no model): `python3 tests/e2e_ui_glitches.py http://127.0.0.1:PORT OUT` — names of tiles reaching
    past the map's left edge stay in view, map drag/double-click/select-all paint no sidebar or top-bar text, the Identity
    box shows its whole text. Agent footsteps for grants-only sessions: `python3 -m unittest tests.test_server -k relative`.

13a. Battery temperature (franz2 host): the SoC/Chassis thermal zones (thermal_zone6 ~47–48°C; zones 7/9 up to ~56°C)
are driven by the headless Chromium browsers of the text-clipping regression suite (item 13b, plus all-e2e), since
there is no battery thermometer (BAT0 → hwmon1, no temp) and the user's UI reads a chassis zone as "battery".
Verified: running `tests/e2e_text_clip.sh` with and without the user cgroup cap (`MemoryMax=2200M`, item 13b)
produces the same result in both cases (desktop 1366x900 passes; mobile 390x844 reports pre-existing off-center
icon findings and exits 1) — the failures are independent of the cap, so `ALL PASS` is not achievable in this
snapshot either way; with the cap in place the browser memory is bounded. The load-thermal correlation holds as
before: while the suites run (loadavg ~5.0) zones 7/9 reach ~56°C, when no chromium runs they drop to ~54°C.
dmesg and /proc/kmsg are unreadable in this session (Operation not permitted), so no thermal trips were
observed in the available logs.

13b. Interaction text clipping (starts its own model-free replay server): `tests/e2e_text_clip.sh` — runs the shared
    opencode `ui-text-guard` at 1366×900 through New-agent/long-title/long-identity/task steps and at 390×844 through the
    mobile drawer, then fails on hard-clipped text or horizontal page overflow. On franz2 wrap the browser run in the user
    memory cgroup:

        systemd-run --user --scope -q -p MemoryMax=2200M -- tests/e2e_text_clip.sh

    It prints `ALL PASS` and the JSON/screenshot evidence directory. For a manually started server use
    `~/.config/opencode/tools/ui-text-guard --require --url http://127.0.0.1:PORT/ --auto --steps '<changed flows>'`.
    Ellipsis/line-clamp are warnings; a deliberate truncation must retain a title/tooltip/detail path or be marked
    `data-text-clip-ok`.

14. Agent icon, numbered footsteps, thought bubble (starts no model): replay server
    `python3 -m glance.server --port PORT --replay fixtures/think.jsonl --instant`, then
    `python3 tests/e2e_thought.py http://127.0.0.1:PORT OUT` — screenshots thought-steps.png, thought-near.png, thought-far.png.

All browser suites in one go (scratch server on :47797, needs Dory awake): `bash tests/all-e2e.sh`, expect ALL PASS
six times. The live test prints INFO instead of checking subtasks when the model skipped `plan`.

11. Packaging (a NixOS module using this flake): build your system with `--impure` if it reads machine files outside the flake (machine/
    files are read from /etc/nixos by absolute path); check sw/bin/glance{,-app}, sw/share/applications/glance.desktop,
    etc/systemd/user/glance.service (not in default.target.wants). Then run the BUILT wrapper as a transient unit with
    the service PATH and point the live test at it:

        systemd-run --user --unit=glance-pkgtest --collect -p Environment=PATH=/run/wrappers/bin:/etc/profiles/per-user/%u/bin:/run/current-system/sw/bin \
          -p Environment=GLANCE_STATE=/tmp/glance-pkgtest/state $TOP/sw/bin/glance --port 47798
        python3 tests/e2e_live.py http://127.0.0.1:47798 /tmp/glance-pkgtest/scratch /tmp/glance-pkgtest/live dory dory

    App window: headless sway (`nix-shell -p sway`, WLR_BACKENDS=headless) + brave with its OWN --user-data-dir (else it
    hands off to the running Brave on the live screen); the window's app_id must equal StartupWMClass in glance.desktop.

13. Claude Code agents (your subscription; Haiku keeps it cheap). Unit, with a fake `claude` speaking the stream-json
    host protocol: `python3 -m unittest tests.test_claudecode`. Real CLI without the UI (grants, sandbox, network):

        GLANCE_STATE=/tmp/cc-gstate python3 -c "from glance import agent; s = agent.start('/tmp/cc-glance', 'claude-code', 'haiku', 'TASK')"

    then read the session's events. Through the UI: `python3 tests/e2e_live.py URL SCRATCH OUT claude-code haiku`.
    Gotchas: the sandbox's denyRead of /tmp also hides Claude Code's proxy socket (/tmp/claude-http-*.sock), which
    must stay in allowRead or every fetch fails with "Proxy CONNECT aborted"; inside the sandbox /tmp is private, so
    an "escaped" write to /tmp only lands there (check the real disk, not the command's exit code).

14. Readability of the map (labels, contrast): `python3 tests/shot.py URL OUT.png 1100x700` (the world at a small window
    size) and `python3 tests/shot.py URL OUT.png 1600x1000 /home/alice` (zoomed in), then look at both: no name drawn over
    another, every area and open folder named, no specks. A plain `chromium --screenshot` fires before folders load.

15. Phone installability (390x844 mobile, starts no agent): `python3 tests/e2e_install.py http://127.0.0.1:PORT OUT` —
    checks `Page.getAppManifest` parses with no errors, `Page.getInstallabilityErrors` is empty (INFO if the browser
    lacks that command), theme-color equals the theme's bg, and no page errors. `test_web_app_manifest` in
    tests/test_server.py checks the manifest's content type and that every icon has its declared pixel size.

15b. Projects, scoped map, phone chat dock and file editor (390x844): `python3 tests/e2e_projects.py URL OUT` against a
    scratch server with a FRESH `GLANCE_STATE` (reused state accumulates duplicate projects/agents and changes boot
    behaviour) and the fake `testbox` provider from tests/all-e2e.sh. Covers: New with no project opens the folder
    picker, typing a path + Enter selects it, Create stores the project and the switcher names it, the agent dialog
    shows the folder and the new session carries it as root, the map is scoped to the folder (zooming out, zoomTo('/etc')
    and folder listings stay inside; Everything restores the world), the bottom-third chat dock (user bubble after send,
    input disabled while busy, inline gate Approve posts /api/answer), the file editor (whole-file load incl. >64 KiB via
    /api/file, edit + Save writes to disk, dirty Back asks first, binary shows an error), the archived root-less filter,
    and no page errors. On a machine without `chromium` on PATH or with the nix channel gone (this Debian/franz2 box),
    run it through a shim dir containing a `chromium` symlink (e.g. Playwright's Chrome for Testing) and a venv with
    websocket-client: `PATH=/tmp/opencode/shim:$PATH /tmp/opencode/glance-e2e-venv/bin/python tests/e2e_projects.py URL OUT`
    (the scratch-server wrapper used while developing lives outside the repo; mirror tests/all-e2e.sh's serve() if you
    need it). Unit coverage: test_fileops (read/write, root confinement, protected refusal, size cap), test_server
    (/api/file, fsop write, user say event, busy rejection without an event).

16. Requests, "never ask me" and schedules (phone, then desktop; starts its own server with a stand-in for claude, costs
    nothing): `python3 tests/e2e_needs.py OUT [PYTHON]`, PYTHON = the interpreter from the glance wrapper. Unit:
    tests/test_rounds.py, tests/test_schedule.py.

17. Claude Code's sandbox is real (after changing `sandbox_settings` or the packaging): with a real agent, let it run
    `ls ~; touch ~/x` without access to home. Both must fail. The stand-in cannot show this: without socat every command
    once ran unconfined while all tests passed. Likewise approve one command that only works outside the sandbox.

18. File moves/creations on the map, no browser needed (web/map.js under node with a recording canvas and a fake
    /api/fs): `node tests/js_fileops.js` (13 checks: flight, outline left behind, rings, glowing tile, old tile gone,
    a vanished path re-listed once only). Unit: `FileOps` in tests/test_classify.py, `test_overview_file_ops` in
    tests/test_server.py.

Stop the test server by the pid listening on its port (`ss -ltnpH 'sport = :47791'`), not by matching its command line.

Task panel (add box, Add/Enter, Work on tasks never silently dead, draft kept across redraws). Fake provider (part of
tests/all-e2e.sh) or a real one, e.g. claude-code opus (the turn is stopped at once):

    python3 tests/e2e_tasks.py http://127.0.0.1:PORT /tmp/glance-test/tasks [PROVIDER MODEL]

## Bend laws (glance/bendlaws.py)

```sh
B=$(nix build .#bend --no-link --print-out-paths)/bin
PATH=$B:$PATH python3 -m unittest tests.test_bendlaws tests.test_classify   # 4 integration tests run the real bend
```
Without `bend` on PATH the integration tests skip silently, so check the output says no skips. bend reports on
stderr. The fixtures in `fixtures/bend/` are a law author round (`author/`), an ill-typed law (`author-bad/`) and a
proven build (`build/`); the tests also prove that a wrong implementation, a changed contract signature and an
edited `LAWS.bend` are refused by `bendlaws.gate`.
