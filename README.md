# glance

An AI harness you watch instead of read: what the agent does is drawn as pictures.

- **Agents on the left**: every agent with its own colour and a live status icon (working, waiting for you, done, error). Click one to watch it; ✕ stops it and gives back its folders.
- **The whole PC as a map**: a zoomable treemap of the filesystem from `/`, system folders included. Folders open as you zoom in (scroll / pinch to zoom, drag to move, double-click a folder, Whole PC / Agent / + / − buttons). Files and folders an agent works on take that agent's colour; a folder too small to open shows dots for the agents active inside it; a pulsing ring shows where each working agent is.
- **Access per agent, on the fly**: select an agent, click a file or folder, choose No access / Read / Read + write. The selected agent's access is outlined in its colour (solid = read+write, dashed = read-only) and everything it cannot reach is dimmed. Changes apply to the agent's next action. Read+write is exclusive: two active agents never write the same folder or file.
- **Plan subway**: the plan as stations (done / current / todo / dropped). Subagents branch off as a side line with their own icons and merge back.
- **Command tiles**: one tile per command, green/red when done, an hourglass with seconds while it runs; tests become a dot grid (green passed, red failed).
- **Activity strip**: one icon per action along the bottom.
- **Attention**: edge glow + big card for "waiting for you", one-way doors (approve/deny), going in circles, errors.
- **Text on demand**: click any tile, icon or station for the details (diff, output, message).

The engine and the views only share the event log (`glance/events.py`, one JSONL file per session).
Action kinds/icons come from the rule table in `glance/classify.py`.

## Install

With Nix (flakes): `nix run github:IceCubeMaker/glance` (then open http://127.0.0.1:47740/), or add the flake as an
input and use `inputs.glance.packages.${system}.default`. Without Nix: Python 3.12+ (plus `anthropic` for the
Anthropic provider), `bubblewrap`, `socat` (Claude Code's sandbox) and `passt` for the command sandbox, then run the server from this folder.

## Phone

Below 760 px wide the page switches to a phone layout: agents behind the ☰ menu, the map on top (drag, pinch,
tap, double-tap), and the selected agent's panel in the bottom third — chat with your messages, its replies and
inline approvals, or, when you tap a file, an editor for that file (Save writes it inside the project folder).
The server listens on 127.0.0.1 only; to reach it from a phone, put a proxy you trust in front (e.g. `tailscale serve
--bg --https=8443 http://127.0.0.1:47740` for your tailnet only)
and name it in `GLANCE_HOSTS` (e.g. `GLANCE_HOSTS=myserver.tail1234.ts.net:8443`), since requests naming any other
host are refused (DNS rebinding). Whoever reaches the page controls the agents: never expose it to the internet.

Glance is project-first: pick a folder (empty is fine) to create a project before adding agents — agents start in
that folder, and the map stays locked inside it (the **Project** toolbar button) while the whole-PC world map is the
separate **Everything** view. The top-bar switcher shows the current project and switches between them; older
sessions without a folder are archived (hidden, kept on disk) under the switcher's Archived toggle.

### On your phone

Installability needs https (e.g. `tailscale serve --bg --https=8443 http://127.0.0.1:47740`) and `GLANCE_HOSTS` set to
that hostname, as above. Open the page in the phone's browser (Chrome on Android, with Tailscale connected), wait
for the map, then browser menu → Install app (⋮ → Install app / Add to Home screen → Install):
glance gets its own icon and opens in its own window without the address bar. The status bar follows the theme colour.
On first run with no projects yet, glance opens its folder picker — dismiss it with Browse Everything, or choose a
folder to create your first project.

## Running

    python3 -m glance.server                                   # http://127.0.0.1:47740/  -> New
    python3 -m glance.server --replay fixtures/demo.jsonl      # the demo session, no model needed

**New** asks for a project folder, a provider/model and the task. While the agent works there is a **Stop**
button; when its turn ends, the box in the top bar sends the next message.

## Agent

`glance/agent.py` runs the loop (model -> tools -> model ... until it answers without a tool call; subagents
for delegated work and reviews). Tools in `glance/tools.py`: read, glob, grep, write, edit, bash, fetch, plan, tasks,
ask_user, request_access, wait_for_user, spawn_subagent. Writes stay inside the granted folders.

**It works until it is finished** (`glance/rounds.py`, both engines). A turn repeats rounds until no task is open (a
message without a task becomes one). A step limit only ends a round; usage limits are waited out; errors are tried
again; after a restart of glance the work goes on. Three rounds without progress, or repeated errors: it asks you
what to do. Stop always stops.

**What it needs from you is queued.** Commands that cannot be undone (see `classify.one_way`), access to more files and
questions become requests; the agent works on meanwhile and waits only when nothing else is left, then gets your
answers together. The "Needs you" list shows the requests of all agents. An approval covers one run of exactly that
command. You choose the access, whatever was asked for. Requests survive a restart of glance.

**Never ask me** (agent panel): it decides itself. Commands that need approval and missing access are refused, never
approved, and stay visible in its log.

**Schedule** (agent panel, `glance/schedule.py`): every day, on some days, every few hours, or once, in local time. A
run that comes due while the agent works starts afterwards; one missed while glance was off (up to 24 h) happens once.

**Access.** Each agent has grants `[{path, mode}]`, mode `rw`, `ro` or `none` (cuts a part out of a wider
grant; the most specific grant wins). They are stored in the session and read again on every tool call. Commands
see only the system runtime (`/nix`, `/etc`, `/usr`, `/bin`, ...; read-only for all) plus the grants. Grants are
refused for protected secrets, `/proc` `/sys` `/dev` `/run` (or anything holding them), network mounts, trees with
sockets or over 300k entries, and read+write that overlaps another active agent's read+write.
A change applies from the agent's next action: a command already running keeps the access it started with until
it ends (Stop ends it at once). Grants are allowed anywhere else on purpose, including `/etc/nixos`: an agent with
read+write there edits your system config, which a rebuild then applies as root. The page warns before that.

**Safety.** The project folder may not be your home folder or contain it, be a system folder (incl. /etc/nixos:
use a git worktree), be /tmp, /mnt, /media, /home, /opt itself, contain a socket, or sit inside a protected folder. read/grep/glob/write/edit reach only inside the project (symlinks resolved), never protected
files (~/.ssh, ~/.gnupg, opencode's keys, ~/.netrc, ...; `tools.HIDDEN`), and never `.git/hooks` or `.git/config`.
Shell commands run in bubblewrap, allowlist style:
- read-only filesystem; writable only the project, a private /tmp and ~/.cache
- $HOME is empty except the nix profile (`tools.HOME_KEEP`) and a cleaned ~/.gitconfig (name/email only)
- /run is empty except the system profile: no D-Bus, Wayland, SSH/GPG agents, docker, tailscaled or cups sockets
- own user/pid/ipc/uts namespaces; .git/hooks and .git/config read-only
- git guard after every command: every gitdir in the project (found by structure, any name, also in
  node_modules) is checked; config files git parses with any key outside a small allowlist (remote url/fetch,
  branch tracking, core basics, user name/email) are restored, new or changed hooks and gitdir pointer files
  are removed. Shown as an error event. Projects over 300k entries are refused (no scan-limit loophole).
- own network namespace: `pasta` (package passt) gives internet; the host's loopback and all of its own
  addresses (LAN, tailnet, docker) are blackholed; without pasta, no network. Other LAN/tailnet machines stay
  reachable like for any program on the internet.

A command you approve at a one-way door runs outside the sandbox (git push needs your SSH key).
`GLANCE_SANDBOX=0` turns the sandbox off; `GLANCE_PASTA` points at pasta if it is not on PATH.
The server answers only requests addressed to 127.0.0.1/localhost/[::1] on its port (DNS-rebinding guard);
`GLANCE_HOSTS` adds names for a proxy.

## Providers

`providers.json` holds the hosted providers only. Your own servers (llama.cpp, vLLM, Ollama on another machine) go
into `~/.config/glance/providers.json`, or `~/.config/glance/providers.d/*.json` for files a config manager writes;
later files add providers or override fields:

    {"mybox": {"label": "My box", "api": "openai", "base_url": "http://mybox:8080/v1", "models": ["qwen3"],
               "host": "mybox", "slots": 1}}

`host` + `slots`: providers on the same machine share its slots (one GPU = one call at a time).

Keys, first found wins: `~/.config/glance/keys.json` (`{"openrouter": "sk-...", "gemini": "..."}`, by provider name;
keep it `chmod 600`), the environment variables below, then opencode's auth.json.

`claude-code` runs your own `claude` CLI headless (your Claude subscription, no API key): every tool call is
checked against the agent's grants, commands run in Claude Code's sandbox built from them. Without a working sandbox
(bubblewrap + socat) it refuses to start. A command you approved runs outside the sandbox, once; the model cannot
choose that itself.



| name | API | key |
|---|---|---|
| opencode-go | OpenAI-compatible | opencode's auth.json (`opencode-go` or `opencode`) |
| anthropic | Messages API via the `anthropic` SDK; Claude Opus 5.5 by default, server-side refusal fallback on | `ANTHROPIC_API_KEY` or ~/.config/glance/anthropic.key |
| gemini | OpenAI-compatible | auth.json `google` |
| openrouter | OpenAI-compatible, free models | auth.json `openrouter` |
| ollama | local, no tool calling: tools described in the prompt, one JSON action per reply | none |

Assistant turns are replayed to the provider exactly as it returned them (keeps Claude thinking blocks and
Gemini thought signatures valid). Rate limits are retried after the delay the server asks for.
