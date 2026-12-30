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
| Work for a set time: pick "for 15 min … 4 hours" next to Work on tasks; the agent is told its deadline and is stopped when it is up ("time is up", not an error; its unfinished tasks stay open); while it runs: "stops at 14:30 · 12 min left" with +15 min and no limit | agent panel (right) |
| Continue a finished turn with another message | box in the top bar (when idle) |
| Run without a task: untick "as a task" next to the box and the agent just does what you typed and stops when it answers (no task made, not sent on, nothing to review); ticked (default) the message becomes a task it keeps working on until done | box in the top bar |
| Stop a running turn (kills a running command) | Stop (top bar, while working) |
| Approve / Deny one-way-door commands for real (one run of exactly that command); failed answers show the reason and can be retried | attention card, Needs you |
| Needs you: requests of all agents in one list, count on ☰ and in the title; answer without switching agent; a half-typed answer stays | agents sidebar (☰ on phones) |
| An agent asks for access to a file or folder: Read, Read + write or Deny | attention card, Needs you |
| Agents work until every task is ready for your review; requests are queued and they wait only when nothing else is left | everywhere |
| Usage limits are waited out ("going on at 14:05"), restarts of glance are survived, being stuck becomes a question | status, attention card |
| Never ask me: the agent decides itself; what needs approval or more access is refused; stuck or failing it is pushed on (resting longer each time), never stops with tasks open | agent panel |
| Schedule: every day, on some days, every few hours, once; on/off, change, remove, next run shown | agent panel |
| Answer the agent's questions (options or free text) | attention card |
| Review / worker subagents drawn as a branch with their own icons and cursor | plan column, map |
| Who belongs to whom: each running subagent (glance's spawn_subagent or Claude Code's Task) is a small dot in its parent's colour where it works, showing what it does, on a dashed leash from its parent (flowing while it runs, fading after it reports back; reviewers double-ringed); listed under its parent in the sidebar on a dashed line | map, agents sidebar |
| Small models drive it too: tool calls written as text (fenced JSON, `<tool_call>` tags) are rescued; near-miss tool and argument names (`read_file`, `file_path`) and broken JSON are repaired and the model is told what was taken as what; wrong or missing arguments get the exact signature and an example before anything runs; tool results are cut to fit the model's context (start and end kept, the cut said); the same call with the same result 3 times in a row gets a "do something different" warning and the looping card; prompt-only models get compact signatures; local Ollama runs near-greedy (temperature 0.2). Rescues and repairs are counted in the log, never passed off as clean calls | every agent (not Claude Code, which has its own loop) |
| Providers: Claude Code (your Claude subscription, no API key), OpenCode Go, Anthropic, Gemini, OpenRouter free, Dory, Nanbeige, Ollama | New dialog |
| Claude Code agents: run your own `claude` CLI headless; every tool call is checked against the agent's grants, commands run in Claude Code's sandbox built from the grants (no reads outside granted folders, writes only in read+write ones, no PC/LAN/tailnet hosts), same tiles and claims as other agents | New → Claude Code |
| Browse for the project folder: folder list with shortcuts (Home, Projects, /tmp), up, filter box, git badge, hidden toggle; refused folders explain why | New → Browse… |
| Model dropdown per provider, "Other…" for any model id; last provider/model remembered | New → Model |
| Agents sidebar: colour per agent, live status, switch without reload, ✕ to stop and release | left |
| Agents give each other tasks: in an agent's panel, "May give tasks to" has a chip per other agent (lit = allowed); an allowed agent gets a give_task tool and the list of whom it may task; the receiver gets the task ("from …" in its list) and starts at once when free; a spark runs from the giver to the receiver on the map | agent panel, map |
| Click an agent in the left bar: it is selected and the camera goes to the folder of the file it works on (or last stopped at) | left → map |
| Groups: type a group in the agent panel (existing names suggested); the left bar lists agents under folding group headers with a count and how many work; a folded group shows one dot per agent (bright = awake); folding remembered | agent panel, left |
| Asleep (nothing to do, or resting until a time: usage limit, stuck): the agent's icon becomes a Z, in the left bar (tooltip: until when) and on its dot on the map | left, map |
| Agents glide to their next place with a short fading trail instead of jumping; the glide takes half the time since the last move (0.12–0.7 s), so hopping fast between files is still followed | map |
| Whole-PC zoomable map from /, drawn as a flowchart: every folder's contents are separate boxes (area = space on disk) hanging off a tree line, folders load as you zoom, system folders included; This PC has arrows to the servers and GitHub beside it | main area |
| Agent colours on files/folders they work on; dots for activity inside small folders; pulsing ring per working agent | map |
| Files on the move: a file an agent moves/copies (`mv`, `git mv`, `cp`) flies along an arc in its colour from its old place (dashed outline left behind; copies draw a dashed arc) to its new one; created files/folders (`write`, `mkdir`, `touch`) and landed files glow with spreading rings and a new/move badge, fading over 8 s; the folders re-list so the tiles really appear and go; `move` icon in the strip | map |
| Each agent drawn as the icon of what it is doing now (dimmed where it stopped when not working); its last 8 places as numbered dots (1 = oldest) joined by arrows; placed on the file itself even when its tile is too small to draw (absolute paths recorded per action, so agents started from the map land in the right place); a working agent off screen is held at the edge with an arrow pointing to it | map |
| Commands on the map: a working agent's command line in a terminal box beside it (its colour while running, seconds after 3 s, then green/red, fading over 5 s) and a dotted line to each program it runs where that program lives on disk (run icon there, flowing while it runs) | map |
| Which programs an agent may run, like file access: select a program on the map (bin/ folders) → Run: Allowed / Ask first / Never for the selected agent, plus the default for programs not set (run / ask first / never); program tiles show the rule (green / yellow / red crossed run icon); Never is refused at once, Ask first becomes an approval request; applies to the agent's next command | panel + map |
| What the agent sees: zoom in on a working agent to see the picture it last looked at beside it (an image file it opened, or the screenshot of the screen it looked at: glance takes it with grim and gives the agent that same picture); a screen without a picture shows the screen icon | map, zoomed in |
| Signals, like Godot's: everything on the map emits signals: a file "changed" / "deleted", a folder "changed" / "file_added" / "file_removed", a device or server "online" / "offline". Select it and its Signals list shows each signal with the agents connected to it (in their colour, on/off, ✕); connect any agent with a task (signal → agent, task, Connect). When the signal is emitted the agent gets the task (files watched every 3 s, devices every 15 s; an agent's own edits do not wake it; while busy it waits). On the map: a dashed wire from the watched file (lightning badge) to its agent; when it fires a spark runs from the agent that changed the file to the file, the file flashes, and the spark runs on to the agent it wakes. Fires at most every 30 s; more than 6 times in 10 minutes switches it off with an error (agents triggering each other) | panel + map |
| Code laid out by use: when a code folder opens on the map, its files are rows of a flowchart, a file above the files it uses (files without references below them); an arrow goes from the bottom of each box to the top of each box it uses, behind other boxes; references between files in different sub-folders are one arrow between those sub-folders with a count, thicker the more there are (zoom in to see the ones inside) | map |
| Which file uses which: select a code file and arrows show what it uses (blue) and what uses it (yellow), listed in the panel as clickable names; select a folder and all references between its code files show as faint arrows. Nix (import ./x, imports = [ ./a ], callPackage ./pkg), Lua (require "a.b", dofile), Python, JavaScript/TypeScript, C/C++ (#include "…"), shell (source), HTML (src/href); the project is found from the nearest .git / flake.nix / package.json / init.lua …; not for / or your whole home | panel + map |
| Thought bubble: zoom in on a working agent to read its latest thinking (italic) or message | map, zoomed in |
| Select a file/folder: path, size/entries, Parent, Zoom in, Activity | panel bottom-left of the map |
| Per-agent access on the fly: No access / Read / Read + write; selected agent's access outlined, rest dimmed; shows "checking the folder…" while saving and errors on failure | panel + map |
| Read+write exclusive between active agents (also checked when starting an agent) | grants |
| The map is This PC (no world box around it); it opens on everything around it: devices on the left, servers and GitHub repos on the right; Everything / Whole PC buttons | map |
| Devices on the map, not as storage: a column left of This PC with a band per kind (phones & tailnet, network, printers, Bluetooth, USB); each device a round icon with its name and a green dot when online (offline dimmed, dashed), tied to the PC by a line; readable at any zoom; click one for its facts (or pick its chip in the dock: the map goes to it) | map |
| Devices dock: what is around this PC as grouped chips with an online dot and a count per group: servers (tailnet Linux peers), phones & tailnet, network (router + LAN), printers, Bluetooth, USB + drives, GitHub repos; refreshed every 30 s; open/closed remembered (closed at first) | Devices button, top right of the map |
| Give an agent a GitHub repo: select the repo (map or dock) and set for the selected agent: Push, Force push, Pull requests, Issues. Then it pushes / opens and edits pull requests / issues on that repo by itself, with your git and gh login (checked where a push really goes; only when the command is just that plus plain git add/commit…, else it asks as before; git hooks off for those runs). The repo is outlined in the agent's colour (solid = push) and the agent is told what it may do | repo panel, map |
| Pick a chip: kind, online/offline, address and facts; a server with files (▸) opens them on the map beside This PC; drive → Show its files; repo → Open on GitHub and its clones marked on the map | dock + panel bottom-left |
| Keys: W A S D move, Q / E zoom (held = smooth), ignored while typing | map |
| Servers that answer over ssh open like folders: files listed over ssh (never sshfs), secrets protected; panel says which server | map → servers |
| Installable web app over https: own icon, standalone window without address bar, status bar follows theme colour | browser menu → Install app / Add to Home screen |
