# glance features (user view)

| Feature | Where |
|---|---|
| Project map: read = blue, edited = orange + adds/dels bar, new file = dashed, agent cursor with action icon | main area |
| Click a file tile: lines, +/− counts, icons of every action on that file | drawer |
| Plan subway: done / current (ring) / todo / dropped; subagent branch with its action icons, merges back when it ends | right column |
| Command tiles: icon per kind (run, rebuild, download, test, commit), hourglass + seconds while running ≥ 3 s, green/red border, test dot grid | row under the map |
| Activity strip: one icon per action; green/red dot for result; coloured underline for subagents | bottom |
| Status icon: thinking dots / hourglass + seconds / raised hand / door / done | top left |
| Icon legend with hover names | top right |
| One-way door card: Approve / Deny (buttons always on screen on phone and desktop; long commands scroll), yellow edge glow | top centre |
| Question card: option buttons + free answer | top centre |
| Looping and error cards (show / dismiss), loop wins over error | top centre |
| Text on demand: click any icon, tile or station | drawer (left of the plan) |
| Session picker | top bar |
| Colours follow ~/.config/theme/tui.json | everywhere |
| New session: project folder, provider + model, task; error shown in the dialog | New (top bar) |
| Agent tasks: full-width box grows as you type, Enter or Add saves (Shift+Enter new line); a half-typed task survives redraws; long tasks wrap | agent panel (right) |
| Work on tasks: saves a task still in the box first, then starts; with no open task it says so; greyed out only while the agent works | agent panel (right) |
| Continue a finished turn with another message | box in the top bar (when idle) |
| Stop a running turn (kills a running command) | Stop (top bar, while working) |
| Approve / Deny one-way-door commands for real (the command waits); failed answers show the reason and can be retried | attention card |
| Answer the agent's questions (options or free text) | attention card |
| Review / worker subagents drawn as a branch with their own icons and cursor | plan column, map |
| Providers: Claude Code (your Claude subscription, no API key), OpenCode Go, Anthropic, Gemini, OpenRouter free, Dory, Nanbeige, Ollama | New dialog |
| Claude Code agents: run your own `claude` CLI headless; every tool call is checked against the agent's grants, commands run in Claude Code's sandbox built from the grants (no reads outside granted folders, writes only in read+write ones, no PC/LAN/tailnet hosts), same tiles and claims as other agents | New → Claude Code |
| Browse for the project folder: folder list with shortcuts (Home, Projects, /tmp), up, filter box, git badge, hidden toggle; refused folders explain why | New → Browse… |
| Model dropdown per provider, "Other…" for any model id; last provider/model remembered | New → Model |
| Agents sidebar: colour per agent, live status, switch without reload, ✕ to stop and release | left |
| Whole-PC zoomable map from /, folders load as you zoom, system folders included | main area |
| Agent colours on files/folders they work on; dots for activity inside small folders; pulsing ring per working agent | map |
| Files on the move: a file an agent moves/copies (`mv`, `git mv`, `cp`) flies along an arc in its colour from its old place (dashed outline left behind; copies draw a dashed arc) to its new one; created files/folders (`write`, `mkdir`, `touch`) and landed files glow with spreading rings and a new/move badge, fading over 8 s; the folders re-list so the tiles really appear and go; `move` icon in the strip | map |
| Each agent drawn as the icon of what it is doing now (dimmed where it stopped when not working); its last 8 places as numbered dots (1 = oldest) joined by arrows | map |
| Thought bubble: zoom in on a working agent to read its latest thinking (italic) or message | map, zoomed in |
| Select a file/folder: path, size/entries, Parent, Zoom in, Activity | panel bottom-left of the map |
| Per-agent access on the fly: No access / Read / Read + write; selected agent's access outlined, rest dimmed; shows "checking the folder…" while saving and errors on failure | panel + map |
| Read+write exclusive between active agents (also checked when starting an agent) | grants |
| World map above This PC: servers (tailnet Linux peers), devices (router + LAN, tailnet phones/TVs, printers, Bluetooth, USB + drives), GitHub repos; icon per kind, offline dimmed, refreshed every 30 s | map, World button |
| Select a device/server/repo: kind, online/offline, address and facts; drive → Show its files; repo → Open on GitHub | panel bottom-left of the map |
| Keys: W A S D move, Q / E zoom (held = smooth), ignored while typing | map |
| Servers that answer over ssh open like folders: files listed over ssh (never sshfs), secrets protected; panel says which server | map → servers |
| Installable web app over https: own icon, standalone window without address bar, status bar follows theme colour | browser menu → Install app / Add to Home screen |
