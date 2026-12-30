"use strict";
// glance views: everything is derived from the session's event list (see glance/events.py).
const $ = s => document.querySelector(s);
const NS = "http://www.w3.org/2000/svg";
const Q = new URLSearchParams(location.search);
const BOOT = window.GLANCE_BOOT || null;
const UPTO = Q.has("upto") ? +Q.get("upto") : Infinity;
const COMMAND_KINDS = new Set(["run", "rebuild", "download", "test", "commit"]);
const AGENT_COLOURS = ["var(--accent)", "var(--teal)", "var(--link)", "var(--info)", "var(--peach)"];
const LEGEND = ["explore", "write", "write-new", "move", "run", "rebuild", "download", "test", "review", "plan", "delegate",
  "commit", "say", "wait-model", "wait-command", "wait-user", "gate", "error", "loop", "done"];
const NAMES = {"explore": "reading / searching", "write": "editing code", "write-new": "creating a file", "move": "moving / copying files",
  "run": "running a command", "rebuild": "rebuilding", "download": "downloading", "test": "testing",
  "review": "reviewing", "plan": "planning", "delegate": "delegating to a subagent", "commit": "committing",
  "say": "model message", "wait-model": "waiting for the model", "wait-command": "waiting on a command",
  "wait-user": "waiting for you", "ask": "waiting for you", "gate": "one-way door: needs approval",
  "error": "error", "loop": "going in circles", "done": "done", "start": "session start"};

let S;
let sessionId = null;

function fresh() {
  return {events: [], byId: new Map(), plan: [], planEv: null,
    agents: new Map([["main", AGENT_COLOURS[0]]]), cursor: new Map(), branches: [], tiles: [],
    error: null, loop: null, dismissed: new Set(), done: false, meta: {},
    ctileEls: new Map(), sel: null};
}

const el = (tag, attrs = {}, parent = null) => {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
};
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const now = () => Date.now() / 1000;
const kindOf = ev => (ev.kind === "ask" ? "wait-user" : ev.kind);
const agentColour = a => {
  if (!S.agents.has(a)) S.agents.set(a, AGENT_COLOURS[S.agents.size % AGENT_COLOURS.length]);
  return S.agents.get(a);
};

// ---------- applying events ----------
function apply(ev) {
  if (ev.seq > UPTO) return;
  if (S.events.length && ev.seq <= S.events[S.events.length - 1].seq) return;  // stream reconnect
  S.events.push(ev);
  agentColour(ev.agent || "main");
  const start = ev.phase === "end" ? S.byId.get(ev.id) : null;
  if (ev.phase === "start") S.byId.set(ev.id, ev);
  if (start) start.end = ev;
  const branch = S.branches.find(b => b.agent === ev.agent);
  if (branch && ev.phase !== "end" && ev.kind !== "wait-model" && ev.kind !== "think") branch.events.push(ev);

  switch (ev.kind) {
    case "start":
      S.meta = Object.assign({}, S.meta, ev.data || {});
      S.done = false;
      break;
    case "plan":
      if ((ev.agent || "main") === "main") { S.plan = (ev.data && ev.data.steps) || []; S.planEv = ev; }
      break;
    case "review": case "delegate":
      if (ev.phase === "start") {
        const station = Math.max(0, S.plan.findIndex(s => s.state === "doing"));
        const agent = (ev.data && ev.data.agent) || ev.id;
        agentColour(agent);
        S.branches.push({ev, agent, station, events: [], ended: false});
      } else {
        const b = S.branches.find(b => b.ev.id === ev.id);
        if (b) b.ended = true;
      }
      break;
    case "error": S.error = ev; break;
    case "loop": S.loop = ev; break;
    case "done": S.done = true; S.error = null; S.loop = null; break;
  }
  if (COMMAND_KINDS.has(ev.kind) && ev.phase === "start") S.tiles.push(ev);
  if (start && COMMAND_KINDS.has(ev.kind) && ev.exit === 0) {
    // progress clears stale alarms
    if (S.error && S.error.seq < ev.seq) S.error = null;
    if (S.loop && S.loop.seq < ev.seq && ev.kind === "test") S.loop = null;
  }
  schedule();
}

// ---------- whole-PC map overlay: agent colours, access, cursors ----------
// every agent gets one of these; files and folders take the colour of the agent working on them
const PALETTE = ["#ff8fa3", "#7dd3fc", "#a6e3a1", "#f9e2af", "#cba6f7", "#fab387", "#94e2d5", "#f5c2e7"];
const ALWAYS_RO = ["/nix", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64"];   // system runtime every agent reads
let OV = [];          // /api/overview: all recent agents
let MAP = null;
let es = null;
const colourOf = s => PALETTE[((s && s.colour) || 0) % PALETTE.length];
const inside = (p, q) => p === q || q === "/" || p.startsWith(q + "/");
const current = () => OV.find(x => x.id === sessionId);

function accessOf(path, grants, colour) {
  let best = null;
  for (const g of grants) if (inside(path, g.path) && (!best || g.path.length > best.path.length)) best = g;
  if (best) return {mode: best.mode, grant: best.path, colour};
  if (grants.some(g => g.mode !== "none" && inside(g.path, path)) || ALWAYS_RO.some(d => inside(d, path))) return {mode: "partial", colour};
  if (ALWAYS_RO.some(d => inside(path, d))) return {mode: "sys", colour};
  return {mode: "out", colour};
}

function overlay() {
  // every agent you have not deleted: its claims filled in its colour, its access outlined in its colour
  const claims = new Map(), anc = new Map(), outlines = new Map(), cursors = [], trails = [], talks = [], fileops = [];
  const addAnc = (p, c) => { if (!anc.has(p)) anc.set(p, new Set()); anc.get(p).add(c); };
  const agents = OV.filter(s => !s.closed);
  const pos = {};
  for (const s of agents) {
    const c = colourOf(s);
    for (const p of s.claims || []) {
      if (!claims.has(p)) claims.set(p, []);
      claims.get(p).push(c);
      for (let q = p; ;) { const i = q.lastIndexOf("/"); q = i <= 0 ? "/" : q.slice(0, i); addAnc(q, c); if (q === "/") break; }
    }
    for (const g of s.grants || []) {
      if (!outlines.has(g.path)) outlines.set(g.path, []);
      outlines.get(g.path).push({mode: g.mode, colour: c});
    }
    const steps = s.touched.slice(-60).map(t => t.path);
    if (steps.length > 1 && (s.status === "working" || s.status === "waiting" || s.id === sessionId)) trails.push({colour: c, steps});
    const last = s.touched.length ? s.touched[s.touched.length - 1].path : null;
    if (s.cursor) cursors.push({path: s.cursor, colour: c, icon: s.action, label: s.current_task ? "#" + s.current_task : "", thought: s.thought});
    else if (last) cursors.push({path: last, colour: c, idle: true, icon: s.status === "done" ? "done" : s.status === "error" ? "error" : s.action || "start"});
    pos[s.id] = s.cursor || (s.touched.length ? s.touched[s.touched.length - 1].path : null);
    for (const o of s.fileops || []) fileops.push(Object.assign({colour: c}, o, {ts: opSeen.get(s.id + o.ts + o.to) || o.ts}));
  }
  for (const s of agents) for (const k of s.talks || []) for (const to of k.to) {
    talks.push({file: k.file, fromPath: pos[s.id], toPath: pos[to], colour: colourOf(s), pending: k.pending, granted: k.granted, ts: k.ts});
  }
  return {claims, anc, outlines, cursors, trails, talks, fileops};
}

// ---------- agents sidebar ----------
// delete needs two clicks; which agent is waiting for the second click survives the sidebar's 2 s redraws
let pendingDelete = null;
const armed = id => pendingDelete && pendingDelete.id === id && Date.now() < pendingDelete.until;
const STATUS_ICON = {working: "wait-model", waiting: "wait-user", done: "done", error: "error", idle: "start"};
function renderSidebar() {
  const list = $("#agent-list");
  const act = OV.filter(s => !s.closed), old = [];
  const item = s => `<li class="agent${s.id === sessionId ? " sel" : ""}${s.active ? "" : " old"}" data-id="${esc(s.id)}" style="--c:${colourOf(s)}">
      <span class="sw"></span>${iconSvg(STATUS_ICON[s.status] || "start", "k-" + (STATUS_ICON[s.status] || "start"))}
      <span class="nm"><b>${esc(s.title || s.id)}</b><small>${s.current_task ? esc("on task " + s.current_task + ": " + (s.tasks[s.current_task - 1] || {}).text)
        : esc([s.provider, s.model].filter(Boolean).join(" / "))}</small></span>
      <button class="close${armed(s.id) ? " sure" : ""}" title="delete this agent: it stops and gives up its access and claims">${armed(s.id) ? "delete?" : "✕"}</button></li>`;
  list.innerHTML = (act.length ? act.map(item).join("") : `<li class="none">no agents yet: + New</li>`) +
    (old.length ? `<li class="grp">earlier</li>` + old.map(item).join("") : "");
  list.querySelectorAll("li[data-id]").forEach(li => li.onclick = e => {
    if (e.target.closest(".close")) return;
    document.body.classList.remove("agents-open");   // phones: the drawer closes once an agent is picked
    switchSession(li.dataset.id);
  });
  list.querySelectorAll(".close").forEach(b => b.onclick = async e => {
    e.stopPropagation();
    const id = b.closest("li").dataset.id;
    if (!armed(id)) { pendingDelete = {id, until: Date.now() + 6000}; renderSidebar(); setTimeout(renderSidebar, 6100); return; }
    pendingDelete = null;
    const r = await post("/api/close", {session: id});
    if (!r.ok) flash(r.data.error || "could not delete the agent");
    if (id === sessionId) switchSession(null);
    refreshOverview();
  });
}

async function refreshOverview() {
  try { OV = await (await fetch("/api/overview")).json(); } catch (e) { return; }
  renderSidebar();
  renderSelPanel();
  renderAgentPanel();
  if (MAP) {
    // file operations new since the last look are animated from now (the server's clock may differ from this one)
    const fresh = [];
    for (const s of OV) for (const o of s.fileops || []) {
      const k = s.id + o.ts + o.to;
      if (!opSeen.has(k)) { opSeen.set(k, overviewSeen ? Date.now() / 1000 : o.ts); fresh.push(o.to); }
    }
    overviewSeen = true;
    // files agents created after their folder was listed: list that folder again
    MAP.refreshPaths([].concat(...OV.filter(s => s.active || s.id === sessionId).map(s => s.touched.map(t => t.path))), fresh);
    // files moved away since: once the map has flown them over, list the folder they left again so the old tile goes
    for (const s of OV) for (const o of s.fileops || []) {
      const key = s.id + o.ts + o.from;
      if (o.op !== "move" || !o.from || movesSeen.has(key)) continue;
      movesSeen.add(key);
      const dir = o.from.slice(0, o.from.lastIndexOf("/")) || "/";
      if (Date.now() / 1000 - opSeen.get(s.id + o.ts + o.to) < 60) setTimeout(() => MAP.reloadPath(dir), 1800);
    }
    MAP.redraw();
  }
  const s = current();
  if (s) S.meta = Object.assign({}, S.meta, {title: s.title, provider: s.provider, model: s.model, root: s.root});
  schedule();
}
const movesSeen = new Set(), opSeen = new Map();
let overviewSeen = false;
let ovTimer = null;
function refreshSoon() { clearTimeout(ovTimer); ovTimer = setTimeout(refreshOverview, 250); }

function switchSession(id) {
  if (es) es.close();
  sessionId = id;
  history.replaceState(null, "", id ? "?session=" + encodeURIComponent(id) : location.pathname);
  S = fresh();
  $("#tiles").innerHTML = ""; $("#drawer").hidden = true;
  document.body.classList.remove("drawer-open");
  const s = current();
  if (s) S.meta = {title: s.title, provider: s.provider, model: s.model, root: s.root};
  if (id) {
    es = new EventSource("/api/stream?session=" + encodeURIComponent(id));
    es.onmessage = m => { apply(JSON.parse(m.data)); refreshSoon(); };
  }
  renderSidebar(); renderSelPanel(); renderAgentPanel(true);
  if (s && s.root && MAP) MAP.zoomTo(s.root);
  schedule();
}

// ---------- agent panel: name, identity, tasks (editable any time) ----------
let brief = {id: null, dirty: false};
function fmtTime(ts) { return ts ? new Date(ts * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"}) : ""; }
function autosize(el) {
  if (!el) return;
  el.style.height = "auto";
  const h = el.scrollHeight + 2;   // include the 1px borders (scrollHeight excludes them)
  const max = parseFloat(getComputedStyle(el).lineHeight || "18") * 8 + 14;
  el.style.height = Math.min(h, max) + "px";
  el.style.overflowY = h > max ? "auto" : "hidden";
}
function renderAgentPanel(force) {
  const box = $("#agent-panel"), s = current();
  if (!s || s.closed) { box.hidden = true; return; }
  box.hidden = false;
  const editing = box.contains(document.activeElement) && document.activeElement.matches("input, textarea");
  if (!force && brief.id === s.id && (editing || brief.dirty)) return;   // never overwrite what you are typing
  // redraw only when something shown changed (a redraw would close open lists under your mouse)
  const sig = JSON.stringify([s.id, s.title, s.identity, s.tasks, s.task_times, s.task_changes, s.current_task, s.status]);
  if (!force && brief.id === s.id && brief.sig === sig) return;
  const openLists = new Set([...box.querySelectorAll("details.chg[open]")].map(d => d.closest("li").dataset.i));
  const oldAdd = box.querySelector(".add-task textarea"), draft = brief.id === s.id && oldAdd ? oldAdd.value : "";
  brief = {id: s.id, dirty: false, sig};
  const T = s.task_times || [];
  const STATE = {todo: "to do", doing: "doing", review: "done? review it", accepted: "accepted", redo: "redo"};
  box.style.setProperty("--c", colourOf(s));
  box.innerHTML = `<input class="title" value="${esc(s.title)}" title="name">
    <label>Identity <textarea class="identity" rows="3" placeholder="who this agent is and what it is for">${esc(s.identity || "")}</textarea></label>
    <div class="tasks-hd">Tasks${s.current_task ? ` <small>on #${s.current_task}</small>` : ""}</div>
    <ol class="tasks">${(s.tasks || []).map((t, i) => `<li class="t-${t.state}" data-i="${i}">
      <button class="st" title="${esc(STATE[t.state] || t.state)}">${t.state === "accepted" ? "✓" : t.state === "review" ? "?" : t.state === "doing" ? "▶" : t.state === "redo" ? "↺" : "○"}</button>
      <span class="tx"><textarea rows="1">${esc(t.text)}</textarea><small>${[T[i] && T[i].doing ? "started " + fmtTime(T[i].doing) : "", T[i] && T[i].review ? "crossed off " + fmtTime(T[i].review) : "",
        T[i] && T[i].accepted ? "accepted " + fmtTime(T[i].accepted) : "", t.state === "redo" && t.feedback ? "feedback: " + esc(t.feedback) : ""].filter(Boolean).join(" · ")}</small>
      ${(t.subtasks || []).length ? `<ul class="subs">${t.subtasks.map(st => `<li class="s-${esc(st.state)}">${st.state === "done" ? "✓" : st.state === "doing" ? "▶" : st.state === "dropped" ? "–" : "○"} ${esc(st.text)}</li>`).join("")}</ul>` : ""}
      ${(s.task_changes || [])[i] && s.task_changes[i].length && ["review", "accepted", "redo", "doing"].includes(t.state) ? `<details class="chg"><summary>${s.task_changes[i].length} file${s.task_changes[i].length > 1 ? "s" : ""} changed</summary>
        <ul>${s.task_changes[i].map((c, j) => `<li><a href="#" data-diff="${j}" title="${esc(c.path)}">${esc(c.path.split("/").pop())}</a>${c.new ? " <em>new</em>" : ""} <span class="add">+${c.adds}</span> <span class="del">−${c.dels}</span> <button class="mini" data-show="${j}" title="show on the map">map</button></li>`).join("")}</ul></details>` : ""}
      ${t.state === "review" ? `<span class="rv"><button class="yes" data-acc>Accept</button><button data-redo>Redo…</button></span><form class="fb" hidden><input placeholder="what should change?"><button>Send back</button></form>` : ""}</span>
      <button class="del" title="remove">✕</button></li>`).join("")}</ol>
    <form class="add-task"><textarea rows="2" placeholder="New task… (Enter adds, Shift+Enter new line)"></textarea><div class="add-row"><button type="submit">Add</button></div></form>
    <div class="btns"><button class="save" hidden>Save</button><button class="yes" data-work ${s.status === "working" ? "disabled" : ""} title="${s.status === "working" ? "the agent is working" : ""}">Work on tasks</button></div>`;
  box.querySelectorAll("details.chg").forEach(d => { if (openLists.has(d.closest("li").dataset.i)) d.open = true; });
  const tasks = () => [...box.querySelectorAll(".tasks > li")].map(li => {
    const t = (s.tasks || [])[+li.dataset.i] || {};
    return Object.assign({}, t, {text: li.querySelector(".tx textarea").value});
  });
  const save = async (extra) => {
    const body = Object.assign({session: s.id, title: box.querySelector(".title").value, identity: box.querySelector(".identity").value, tasks: tasks()}, extra || {});
    const r = await post("/api/agent", body);
    if (!r.ok) { flash(r.data.error || "could not save"); return r; }
    brief.dirty = false;
    await refreshOverview();
    renderAgentPanel(true);
    return r;
  };
  const markDirty = () => { brief.dirty = true; box.querySelector(".save").hidden = false; };
  box.querySelectorAll(".title, .identity, .tx textarea").forEach(i => {
    i.oninput = () => { markDirty(); autosize(i); };
  });
  box.querySelectorAll(".identity, .tx textarea, .add-task textarea").forEach(autosize);
  box.querySelector(".save").onclick = () => save();
  box.querySelectorAll(".tasks > li").forEach(li => {
    const i = +li.dataset.i;
    li.querySelector(".tx textarea").onkeydown = e => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); save(); }
    };
    li.querySelector(".del").onclick = () => { const ts = tasks(); ts.splice(i, 1); save({tasks: ts}); };
    li.querySelector(".st").onclick = () => {   // you can also move a task yourself: to do -> doing -> to do
      const ts = tasks(); ts[i].state = ts[i].state === "todo" ? "doing" : ts[i].state === "accepted" ? "accepted" : "todo"; save({tasks: ts});
    };
    const ch = (s.task_changes || [])[i] || [];
    li.querySelectorAll("[data-diff]").forEach(x => x.onclick = e => {
      e.preventDefault();
      const c = ch[+x.dataset.diff];
      showDrawer(iconSvg("write", "k-write"), c.path, `<dl><dt>task</dt><dd>${i + 1}. ${esc((s.tasks[i] || {}).text)}</dd><dt>changes</dt><dd><span class="add">+${c.adds}</span> <span class="del">−${c.dels}</span>${c.new ? " (new file)" : ""}</dd></dl>` +
        (c.diff ? `<pre>${c.diff.split("\n").map(l => `<span class="${l[0] === "+" ? "add" : l[0] === "-" ? "del" : ""}">${esc(l)}</span>`).join("\n")}</pre>` : `<p class="hint">no diff recorded</p>`));
    });
    li.querySelectorAll("[data-show]").forEach(x => x.onclick = () => MAP.select(ch[+x.dataset.show].path));
    const acc = li.querySelector("[data-acc]");
    if (acc) acc.onclick = async () => { const r = await post("/api/review", {session: s.id, number: i + 1, accept: true}); if (!r.ok) flash(r.data.error); await refreshOverview(); renderAgentPanel(true); };
    const redo = li.querySelector("[data-redo]");
    if (redo) redo.onclick = () => { const f = li.querySelector(".fb"); f.hidden = false; f.querySelector("input").focus(); };
    const fb = li.querySelector(".fb");
    if (fb) fb.onsubmit = async e => {
      e.preventDefault();
      const r = await post("/api/review", {session: s.id, number: i + 1, accept: false, feedback: fb.querySelector("input").value});
      if (!r.ok) flash(r.data.error);
      await refreshOverview(); renderAgentPanel(true);
    };
  });
  const addTa = box.querySelector(".add-task textarea");
  addTa.value = draft;   // a half-typed task survives redraws
  autosize(addTa);
  const addTask = async () => {
    const v = addTa.value.trim();
    if (!v) return null;
    const r = await save({tasks: tasks().concat([{text: v, state: "todo"}])});
    if (r && r.ok) { addTa.value = ""; autosize(addTa); }
    return r;
  };
  addTa.oninput = () => autosize(addTa);
  addTa.onkeydown = e => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); addTask(); }
  };
  box.querySelector(".add-task").onsubmit = e => { e.preventDefault(); addTask(); };
  box.querySelector("[data-work]").onclick = async () => {
    if (addTa.value.trim()) {
      const r = await addTask();
      if (!r || !r.ok) return;
    }
    const fresh = current();
    if (!(fresh && (fresh.tasks || []).some(t => ["todo", "doing", "redo"].includes(t.state)))) {
      flash("Add a task first — type it above and press Enter or Add");
      return;
    }
    const r = await post("/api/say", {session: fresh.id, text: "Work on your tasks."});
    if (!r.ok) flash(r.data.error || "could not start");
    refreshSoon();
  };
}

// ---------- selection panel: what is this, and what may the selected agent do with it ----------
let SEL = null;
function fmtSize(n) { return n < 1024 ? n + " B" : n < 1048576 ? (n / 1024).toFixed(1) + " KB" : n < 1073741824 ? (n / 1048576).toFixed(1) + " MB" : (n / 1073741824).toFixed(1) + " GB"; }
// a tile of the world (servers, devices, GitHub): what it is, no access or file buttons (yet)
const DEVICE_KIND = {server: ["server", "server"], tailnet: ["phone", "tailnet device"], router: ["router", "router"],
  lan: ["lan", "device on the local network"], printer: ["printer", "printer"], bluetooth: ["bluetooth", "Bluetooth device"],
  usb: ["usb", "USB device"], drive: ["drive", "USB drive"], repo: ["repo", "GitHub repository"]};
function renderWorldPanel(box, n) {
  const srv = /^@\/servers\/([^/]+)\/(.+)$/.exec(n.path);   // a folder or file on a server
  const dv = n.info.device, [icon, kind] = dv ? DEVICE_KIND[dv.kind] || ["lan", dv.kind]
    : srv ? (n.dir ? ["folder", "folder on " + srv[1] + ": /" + srv[2]] : ["write", fmtSize(n.info.size || 0) + " on " + srv[1] + ": /" + srv[2]])
    : ["folder", "area"];
  const facts = dv ? [["status", dv.online ? "online" : "offline"], dv.address ? ["address", dv.address] : null]
    .concat(Object.entries(dv.detail || {}).filter(([, v]) => v)).filter(Boolean) : [];
  const url = dv && dv.detail && /^https:\/\/github\.com\//.test(dv.detail.url || "") ? dv.detail.url : "";
  box.innerHTML = `<div class="hd">${iconSvg(icon, dv && dv.online ? "k-review" : "k-wait-model")}<code title="${esc(n.path)}">${esc(n.name)}</code><button class="x" title="close">✕</button></div>
    <div class="meta">${esc(kind)}${n.dir && n.children ? " · " + n.children.length + " inside" : ""}</div>
    ${facts.length ? `<dl class="facts">${facts.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>` : ""}
    <div class="btns">${n.dir ? `<button data-zoom>Zoom in</button>` : ""}${dv && dv.kind === "drive" && dv.detail.mount ? `<button data-mount>Show its files</button>` : ""}${url ? `<a class="btnlink" href="${esc(url)}" target="_blank" rel="noopener">Open on GitHub</a>` : ""}</div>`;
  box.querySelector(".x").onclick = () => { SEL = null; renderSelPanel(); };
  const z = box.querySelector("[data-zoom]");
  if (z) z.onclick = () => MAP.zoomTo(n.path);
  if (dv && dv.kind === "repo") showRepoPlaces(box, n);
  const m = box.querySelector("[data-mount]");
  if (m) m.onclick = () => MAP.select(dv.detail.mount);
}

// where a GitHub repo is cloned and referenced: listed in its panel and drawn as lines on the map
const PLACES = new Map();   // repo -> {t, d}: the panel is redrawn every 2 s, the answer is reused for 30 s
async function showRepoPlaces(box, n) {
  const holder = document.createElement("div");
  holder.className = "places";
  holder.innerHTML = `<p class="hint">looking for clones…</p>`;
  box.querySelector(".btns").before(holder);
  let hit = PLACES.get(n.name), d;
  if (hit && Date.now() - hit.t < 30000 && !hit.d.indexing) d = hit.d;
  else {
    try { d = await (await fetch("/api/where?repo=" + encodeURIComponent(n.name))).json(); } catch (e) { d = {places: []}; }
    PLACES.set(n.name, {t: Date.now(), d});
  }
  if (SEL !== n || !holder.isConnected) return;
  const places = d.places || [];
  const clones = places.filter(p => p.kind === "clone"), refs = places.filter(p => p.kind === "reference");
  const row = p => `<li><a href="#" data-go="${esc(p.path)}" title="${esc(p.path)}">${esc(p.path.replace(/^\/home\/[^/]+/, "~"))}</a>${p.how ? ` <small>${esc(p.how)}</small>` : ""}</li>`;
  holder.innerHTML = d.indexing && !places.length ? `<p class="hint">indexing this PC for clones… (about 15 s)</p>`
    : `<div class="ph">cloned at</div>${clones.length ? `<ul>${clones.map(row).join("")}</ul>` : `<p class="hint">not cloned on this PC</p>`}
       ${refs.length ? `<div class="ph">referenced in</div><ul>${refs.map(row).join("")}</ul>` : ""}`;
  holder.querySelectorAll("[data-go]").forEach(a => a.onclick = e => { e.preventDefault(); MAP.zoomTo(a.dataset.go); });
  MAP.setLinks(places.map(p => ({from: n.path, to: p.path, colour: p.kind === "clone" ? "#a6e3a1" : "#f9e2af",
    icon: p.kind === "clone" ? "folder" : "write", dashed: p.kind !== "clone"})));
  if (d.indexing && !places.length) setTimeout(() => { if (SEL === n) { PLACES.delete(n.name); renderSelPanel(); } }, 5000);
}

let accessPending = null;
let accessError = null;

function renderSelPanel(msg) {
  if (MAP && !(SEL && SEL.info && SEL.info.device && SEL.info.device.kind === "repo")) MAP.setLinks([]);
  const box = $("#selpanel");
  if (!SEL) { box.hidden = true; return; }
  box.hidden = false;
  if (SEL.path[0] === "@") return renderWorldPanel(box, SEL);
  const n = SEL, s = current(), info = n.info || {};
  const what = n.dir ? [info.used != null ? (info.measuring ? "≈ " : "") + fmtSize(info.used) + (info.measuring ? " (measuring)" : " on disk") : "",
      info.n != null ? info.n + (info.n >= 1000 ? "+" : "") + " entries" : ""].filter(Boolean).join(" · ") || "folder"
    : info.link ? "link" : fmtSize(info.size || 0) + (info.used != null && Math.abs(info.used - (info.size || 0)) > 8192 ? " (" + fmtSize(info.used) + " on disk)" : "");
  let accessHtml = "";
  if (!s) accessHtml = `<p class="hint">Select an agent (in the agents list) to set what it may use.</p>`;
  else if (s.closed) accessHtml = `<p class="hint">This agent was deleted.</p>`;
  else if (info.protected) accessHtml = `<p class="hint">Protected (keys and secrets): never given to agents.</p>`;
  else {
    const a = accessOf(n.path, s.grants, colourOf(s));
    const eff = a.mode === "rw" ? "rw" : a.mode === "ro" || a.mode === "sys" ? "ro" : "none";
    const from = a.grant && a.grant !== n.path ? `<small>inherited from ${esc(a.grant)}</small>` : a.mode === "sys" ? `<small>system runtime: every agent can read it</small>` : "";
    const busy = accessPending && accessPending.session === s.id && accessPending.path === n.path;
    const wait = accessPending && !busy;
    const name = accessPending ? accessPending.path.split("/").pop() || accessPending.path : "";
    const btn = (m, label) => `<button data-m="${m}" class="${eff === m ? "on" : ""}${busy && accessPending.mode === m ? " wait" : ""}"${accessPending ? " disabled" : ""}>${label}</button>`;
    const note = busy ? `<small class="waitmsg">checking the folder…</small>` : wait ? `<small class="waitmsg">still checking ${esc(name)}…</small>` : from;
    accessHtml = `<div class="acc" style="--c:${colourOf(s)}"><span class="who"><span class="sw"></span>${esc(s.title || s.id)}</span>
      <div class="seg">${btn("none", "No access")}${btn("ro", "Read")}${btn("rw", "Read + write")}</div>${note}</div>`;
  }
  const err = msg || (s && accessError && accessError.session === s.id && accessError.path === n.path ? accessError.error : "");
  box.innerHTML = `<div class="hd">${iconSvg(n.dir ? "folder" : "write", n.dir ? "k-download" : "k-explore")}<code title="${esc(n.path)}">${esc(n.path)}</code><button class="x" title="close">✕</button></div>
    <div class="meta">${esc(what)}${info.net ? " · network mount" : ""}${info.virtual ? " · system (virtual)" : ""}</div>
    ${accessHtml}${err ? `<p class="err">${esc(err)}</p>` : ""}
    <div class="btns">${n.path !== "/" ? `<button data-up title="select the folder this is in">Parent</button>` : ""}<button data-zoom>Zoom in</button>${S.events.length ? `<button data-act>Activity</button>` : ""}</div>
    ${info.protected ? "" : `<div class="btns files">${n.dir ? `<button data-new="touch">New file</button><button data-new="mkdir">New folder</button>` : ""}<button class="danger" data-trash>Move to trash</button></div>
    <form class="newname" hidden><input placeholder="name" autocomplete="off"><button class="yes">Create</button></form>`}`;
  box.querySelector(".x").onclick = () => { SEL = null; renderSelPanel(); };
  const up = box.querySelector("[data-up]");
  if (up) up.onclick = () => MAP.select(n.path.slice(0, n.path.lastIndexOf("/")) || "/");
  box.querySelector("[data-zoom]").onclick = () => MAP.zoomTo(n.dir ? n.path : n.path.slice(0, n.path.lastIndexOf("/")) || "/");
  const act = box.querySelector("[data-act]");
  if (act) act.onclick = () => openFile(n.path);
  box.querySelectorAll("[data-m]").forEach(b => b.onclick = () => setAccess(n.path, b.dataset.m));
  // files: new file / new folder in this folder, move to trash (restorable from the file manager's Trash)
  const form = box.querySelector(".newname");
  box.querySelectorAll("[data-new]").forEach(b => b.onclick = () => {
    form.hidden = false; form.dataset.op = b.dataset.new;
    form.querySelector("input").placeholder = b.dataset.new === "mkdir" ? "folder name" : "file name";
    form.querySelector("input").focus();
  });
  if (form) form.onsubmit = async e => {
    e.preventDefault();
    const name = form.querySelector("input").value.trim();
    if (!name) return;
    const r = await post("/api/fsop", {op: form.dataset.op, path: n.path, name});
    if (!r.ok) { renderSelPanel(r.data.error || "could not create it"); return; }
    MAP.reloadPath(n.path);
    setTimeout(() => MAP.select(r.data.path), 300);
  };
  const tr = box.querySelector("[data-trash]");
  if (tr) tr.onclick = async () => {
    if (!tr.classList.contains("sure")) { tr.classList.add("sure"); tr.textContent = "Really move to trash?"; return; }
    const r = await post("/api/fsop", {op: "trash", path: n.path});
    if (!r.ok) { renderSelPanel(r.data.error || "could not move it to the trash"); return; }
    const parent = n.path.slice(0, n.path.lastIndexOf("/")) || "/";
    MAP.reloadPath(parent);
    SEL = null; renderSelPanel();
    flash("Moved to the trash: " + n.path + " (restore it from your file manager's Trash)");
  };
}

function flash(text) {
  const f = $("#flash");
  f.textContent = text; f.hidden = false;
  clearTimeout(flash.t); flash.t = setTimeout(() => { f.hidden = true; }, 6000);
}

async function setAccess(path, mode) {
  const s = current();
  if (!s || accessPending) return;
  accessPending = {session: s.id, path, mode};
  accessError = null;
  renderSelPanel();
  const others = s.grants.filter(g => g.path !== path);
  const inherited = accessOf(path, others, "");
  const eff = inherited.mode === "rw" ? "rw" : inherited.mode === "ro" ? "ro" : "none";
  const grants = mode === eff ? others : others.concat([{path, mode}]);   // only what differs from the folder above
  const r = await post("/api/grants", {session: s.id, grants});
  accessPending = null;
  if (!r.ok) {
    const err = r.data.error || "could not change access";
    const same = current() && current().id === s.id && SEL && SEL.path === path;
    if (same) { accessError = {session: s.id, path, error: err}; renderSelPanel(); }
    else { flash(path + ": " + err); renderSelPanel(); }
    refreshSoon();
    return;
  }
  s.grants = r.data.grants;
  accessError = null;
  renderSelPanel();
  MAP.redraw();
  refreshSoon();
}

// ---------- plan subway ----------
function renderPlan() {
  const svg = $("#plan");
  svg.innerHTML = "";
  const X = 26, GAP = 56, LANE = 34;
  el("text", {class: "title", x: 14, y: 22}, svg).textContent = "PLAN";
  const wrapped = S.plan.map(s => {
    const lines = [""];
    // words longer than a line (paths, URLs) are cut into line-sized pieces
    const words = String(s.text || "").split(/\s+/).flatMap(w => w.match(/.{1,26}/g) || []);
    for (const w of words) {
      if ((lines[lines.length - 1] + " " + w).trim().length > 26 && lines[lines.length - 1]) lines.push(w);
      else lines[lines.length - 1] = (lines[lines.length - 1] + " " + w).trim();
    }
    return lines.slice(0, 3);
  });
  const ys = [], lanes = [];
  let y = 50;
  S.plan.forEach((s, i) => {
    ys.push(y);
    lanes.push(y + 16 + 15 * wrapped[i].length);   // first branch lane sits below the station's text
    y += GAP + 15 * (wrapped[i].length - 1) + S.branches.filter(b => b.station === i).length * LANE;
  });
  S.plan.forEach((s, i) => {
    if (i + 1 < S.plan.length) el("path", {class: "line" + (s.state === "done" ? " done" : ""), d: `M${X} ${ys[i]}V${ys[i + 1]}`}, svg);
  });
  S.plan.forEach((s, i) => {
    let k = 0;
    for (const b of S.branches.filter(b => b.station === i)) {
      const by = lanes[i] + k * LANE; k++;
      const col = agentColour(b.agent);
      const shown = b.events.slice(-8);
      const endX = 68 + shown.length * 20;
      let d = `M${X} ${ys[i] + 9}C${X} ${by}, ${X + 8} ${by}, ${X + 24} ${by}H${endX}`;
      if (b.ended && i + 1 < S.plan.length) d += `C${endX + 18} ${by}, ${X + 30} ${ys[i + 1] - 4}, ${X + 6} ${ys[i + 1] - 6}`;
      el("path", {class: "branch", d, stroke: col}, svg);
      el("circle", {cx: X + 30, cy: by, r: 12, fill: "var(--panel)", stroke: col, "stroke-width": 2}, svg);
      const kind = el("use", {href: "#i-" + b.ev.kind, x: X + 21, y: by - 9, width: 18, height: 18, class: "k-" + b.ev.kind}, svg);
      kind.style.cursor = "pointer";
      kind.addEventListener("click", () => openEvent(b.ev));
      shown.forEach((e, j) => {
        el("rect", {x: 66 + j * 20, y: by - 9, width: 18, height: 18, rx: 4, fill: "var(--panel)"}, svg);
        const u = el("use", {href: "#i-" + e.icon, x: 67 + j * 20, y: by - 8, width: 16, height: 16, class: "k-" + kindOf(e)}, svg);
        u.style.cursor = "pointer";
        u.addEventListener("click", () => openEvent(e));
      });
      if (b.ended) el("circle", {cx: endX + 2, cy: by, r: 4, fill: col}, svg);
    }
  });
  S.plan.forEach((s, i) => {
    const c = el("circle", {class: "st " + (s.state || "todo"), cx: X, cy: ys[i], r: 9}, svg);
    c.addEventListener("click", () => S.planEv && openEvent(S.planEv));
    const t = el("text", {x: X + 20, y: ys[i] + 4.5, class: s.state || "todo"}, svg);
    wrapped[i].forEach((l, j) => {
      const sp = el("tspan", {x: X + 20, dy: j ? 15 : 0}, t);
      sp.textContent = l;
    });
  });
  svg.setAttribute("height", Math.max(y, 60));
}

// ---------- command / test tiles ----------
const shortCmd = c => String(c || "").replace(/^\s*cd\s+\S+\s*(&&|;)\s*/, "");
function renderTiles() {
  const box = $("#tiles");
  const t = now();
  let added = false;
  for (const ev of S.tiles) {
    let d = S.ctileEls.get(ev.id);
    if (!d) {
      d = document.createElement("div");
      d.className = "ctile";
      d.addEventListener("click", () => openEvent(ev));
      box.appendChild(d);
      S.ctileEls.set(ev.id, d);
      added = true;
    }
    const end = ev.end, running = !end;
    const secs = Math.round((end ? end.ts : t) - ev.ts);
    const waiting = running && secs >= 3 && !BOOT;
    const icon = waiting ? "wait-command" : ev.icon;
    const data = (end && end.data) || {};
    let dots = "";
    if (data.passed != null || data.failed != null) {
      const p = data.passed || 0, f = data.failed || 0, scale = Math.max(1, Math.ceil((p + f) / 40));
      dots = `<div class="dots" title="${p} passed, ${f} failed">${"<i></i>".repeat(Math.ceil(p / scale))}${'<i class="f"></i>'.repeat(Math.ceil(f / scale))}</div>`;
    }
    const sub = ev.agent && ev.agent !== "main" ? `<span class="sub" style="background:${agentColour(ev.agent)}"></span>` : "";
    const html = `<div class="row">${iconSvg(icon, "k-" + (waiting ? "wait-command" : ev.kind))}${sub}<span class="el">${running ? (waiting ? secs + "s" : "") : (secs >= 1 ? secs + "s" : "")}</span></div><div class="t">${esc(shortCmd(ev.target))}</div>${dots}`;
    if (d._html !== html) { d.innerHTML = html; d._html = html; }
    d.classList.toggle("running", running);
    d.classList.toggle("ok", !!end && end.exit === 0);
    d.classList.toggle("fail", !!end && end.exit != null && end.exit !== 0);
    d.title = `${NAMES[ev.kind] || ev.kind}: ${ev.target || ""}`;
  }
  if (added) box.scrollLeft = box.scrollWidth;
}

// ---------- status + attention ----------
function openOf(kind) { return S.events.filter(e => e.phase === "start" && !e.end && e.kind === kind); }

function renderControls() {
  const s = current();
  const busy = s && (s.status === "working" || s.status === "waiting");
  $("#sayform").hidden = !s || s.closed || busy;
  $("#stop").hidden = !s || s.closed || !busy;
  $("#say").placeholder = s && !s.grants.length ? "give it access on the map first, then tell it what to do…" : "tell the agent…";
  // a new agent: explain the next step on the map
  const hint = $("#map-start");
  const fresh = s && !s.closed && !s.grants.length && s.status !== "working";
  hint.hidden = !fresh;
  if (fresh) hint.innerHTML = `<b style="color:${colourOf(s)}">${esc(s.title)}</b> has no access yet. Click files and folders on the map and choose
    <em>Read</em> or <em>Read + write</em>. Then give it tasks on the right, or type to it in the box at the top.`;
}

function renderStatus() {
  const t = now();
  let icon = "start", cls = "start", text = "";
  const tools = S.events.filter(e => e.phase === "start" && !e.end && !["gate", "ask", "wait-model", "review", "delegate"].includes(e.kind));
  if (openOf("gate").length) { icon = "gate"; cls = "gate"; text = "waiting for you"; }
  else if (openOf("ask").length) { icon = "wait-user"; cls = "wait-user"; text = "waiting for you"; }
  else if (openOf("wait-model").length) { icon = "wait-model"; cls = "wait-model"; }
  else if (tools.length) {
    const e = tools[tools.length - 1], secs = Math.round(t - e.ts);
    if (secs >= 3 && !BOOT) { icon = "wait-command"; cls = "wait-command"; text = secs + "s"; }
    else { icon = e.icon; cls = e.kind; }
  } else if (S.done) { icon = "done"; cls = "done"; }
  else if (S.events.length) { const e = S.events[S.events.length - 1]; icon = e.icon; cls = kindOf(e); }
  const st = $("#status");
  st.className = "k-" + cls;
  st.title = NAMES[icon] || icon;
  st.innerHTML = iconSvg(icon) + `<span>${esc(text)}</span>`;
  const m = S.meta;
  $("#who").textContent = [m.title, m.provider && m.model ? `${m.provider}/${m.model}` : m.provider].filter(Boolean).join("  ·  ");
}

function renderAttention() {
  const box = $("#attention");
  const gate = openOf("gate")[0], ask = openOf("ask")[0];
  const err = S.error && !S.dismissed.has(S.error.seq) ? S.error : null;
  const loop = S.loop && !S.dismissed.has(S.loop.seq) ? S.loop : null;
  // a loop is a repeated failure, so it says more than the latest error
  const a = gate || ask || loop || err;
  document.body.classList.remove("att-gate", "att-ask", "att-error", "att-loop");
  if (!a) { box.hidden = true; box._key = null; return; }
  document.body.classList.add("att-" + a.kind);
  const key = a.seq;
  box.hidden = false;
  if (box._key === key) return;
  box._key = key;
  box.className = "k-" + kindOf(a);
  let what = "", btns = "";
  if (a.kind === "gate") {
    what = `<b>${esc(a.detail || "one-way door")}</b><code>${esc(a.target)}</code>`;
    btns = `<button class="yes" data-d="approve">${iconSvg("done")}Approve</button><button class="no" data-d="deny">${iconSvg("error")}Deny</button>`;
  } else if (a.kind === "ask") {
    const opts = (a.data && a.data.options) || [];
    what = `<b>${esc(a.detail)}</b>`;
    btns = opts.map(o => `<button data-a="${esc(o)}">${esc(o)}</button>`).join("") + `<input placeholder="answer…"><button data-send>send</button>`;
  } else {
    what = `<b>${esc(a.detail || NAMES[a.kind])}</b>`;
    btns = `<button data-show>show</button><button data-dismiss>dismiss</button>`;
  }
  box.innerHTML = iconSvg(a.icon) + `<div class="what">${what}</div><div class="btns">${btns}</div>`;
  box.querySelectorAll("[data-d]").forEach(b => b.onclick = () => answer(a, {decision: b.dataset.d}));
  box.querySelectorAll("[data-a]").forEach(b => b.onclick = () => answer(a, {answer: b.dataset.a}));
  const inp = box.querySelector("input");
  if (inp) {
    const send = () => inp.value.trim() && answer(a, {answer: inp.value.trim()});
    box.querySelector("[data-send]").onclick = send;
    inp.onkeydown = e => e.key === "Enter" && send();
  }
  const show = box.querySelector("[data-show]");
  if (show) show.onclick = () => {
    const ref = a.data && a.data.ref && S.byId.get(a.data.ref);
    openEvent(ref || a);
  };
  const dis = box.querySelector("[data-dismiss]");
  if (dis) dis.onclick = () => { S.dismissed.add(a.seq); schedule(); };
}

async function post(path, body, timeout = 60000) {
  const signal = AbortSignal.timeout(timeout);
  try {
    const r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json", "X-Glance": "1"},
      body: JSON.stringify(body), signal});
    let data = {};
    try { data = await r.json(); } catch (e) { if (signal.aborted) throw e; }
    return {ok: r.ok, status: r.status, data};
  } catch (e) {
    return {ok: false, status: 0, data: {error: e && e.name === "TimeoutError" ? "glance did not answer, try again" : "no connection to glance, try again"}};
  }
}

async function answer(ev, payload) {
  const box = $("#attention");
  const ctl = () => Array.from(box.querySelectorAll("button, input"));
  if (box._key === ev.seq) {
    ctl().forEach(b => { b.disabled = true; });
    box.querySelectorAll(".err").forEach(e => e.remove());
  }
  const r = await post("/api/answer", Object.assign({session: sessionId, id: ev.id}, payload));
  if (!r.ok && box._key === ev.seq) {
    ctl().forEach(b => { b.disabled = false; });
    const err = document.createElement("p");
    err.className = "err";
    err.textContent = r.data.error || "could not send the answer (" + r.status + ")";
    box.querySelector(".btns").before(err);
  }
}

// ---------- starting and steering sessions ----------
async function setupControls() {
  const providers = await (await fetch("/api/providers")).json();
  const f = $("#newform"), dlg = $("#newdlg");
  f.provider.innerHTML = providers.map(p => `<option value="${esc(p.name)}">${esc(p.label)}${p.has_key ? "" : " (no key)"}</option>`).join("");
  // model dropdown: the provider's models, plus "Other…" for an id that is not listed
  const OTHER = "__other__";
  const otherRow = $("#model-other-row");
  const syncOther = () => { otherRow.hidden = f.model.value !== OTHER; if (!otherRow.hidden) f.model_other.focus(); };
  const models = (want) => {
    const p = providers.find(p => p.name === f.provider.value);
    const list = p ? p.models : [];
    f.model.innerHTML = list.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join("") + `<option value="${OTHER}">Other…</option>`;
    if (want && list.includes(want)) f.model.value = want;
    else if (want) { f.model.value = OTHER; f.model_other.value = want; }
    else f.model.value = list.length ? list[0] : OTHER;
    syncOther();
  };
  f.provider.onchange = () => models();
  f.model.onchange = syncOther;
  const last = JSON.parse(localStorage.getItem("glance-new") || "{}");
  if (last.provider && providers.some(p => p.name === last.provider)) f.provider.value = last.provider;
  models(last.provider === f.provider.value ? last.model : null);
  $("#new").onclick = () => { f.querySelector(".err").hidden = true; dlg.showModal(); f.title.focus(); };
  $("#go").onclick = async e => {
    e.preventDefault();
    const model = f.model.value === OTHER ? f.model_other.value.trim() : f.model.value;
    if (!model) { const err = f.querySelector(".err"); err.textContent = "pick a model or type one under Other…"; err.hidden = false; return; }
    const body = {provider: f.provider.value, model, title: f.title.value.trim(), identity: f.identity.value.trim()};
    const r = await post("/api/run", body);
    if (!r.ok) { const err = f.querySelector(".err"); err.textContent = r.data.error || "failed (" + r.status + ")"; err.hidden = false; return; }
    localStorage.setItem("glance-new", JSON.stringify({provider: body.provider, model: body.model}));
    dlg.close();
    f.title.value = ""; f.identity.value = "";
    await refreshOverview();
    switchSession(r.data.session);
  };
  $("#sayform").onsubmit = async e => {
    e.preventDefault();
    const inp = $("#say"), text = inp.value.trim();
    if (!text) return;
    const r = await post("/api/say", {session: sessionId, text});
    if (r.ok) inp.value = "";
    else { inp.value = ""; inp.placeholder = r.data.error || "failed"; }
  };
  $("#stop").onclick = () => post("/api/stop", {session: sessionId});
}

// ---------- text on demand ----------
function absPath(t) {
  if (!t || /\s/.test(t) || /^[a-z]+:\/\//.test(t)) return null;
  const root = S.meta.root || "/";
  return (t.startsWith("/") ? t : root.replace(/\/$/, "") + "/" + t.replace(/^\.\//, ""));
}
function openFile(path) {
  const evs = S.events.filter(e => e.phase === "start" && absPath(e.target) && inside(absPath(e.target), path));
  showDrawer(iconSvg("explore", "k-explore"), path,
    evs.length ? `<p>${evs.map(e => `<span class="ev k-${kindOf(e)}" style="display:inline-grid" data-seq="${e.seq}" title="${esc(e.target)}">${iconSvg(e.icon)}</span>`).join("")}</p>`
      : `<p class="hint">This agent has not touched it.</p>`);
  $("#drawer").querySelectorAll("[data-seq]").forEach(n => n.onclick = () => openEvent(S.events.find(e => e.seq === +n.dataset.seq)));
}

function openEvent(ev) {
  S.sel = ev;
  const end = ev.end || {};
  const data = Object.assign({}, ev.data || {}, end.data || {});
  const rows = [["agent", ev.agent], ["target", ev.target], ["exit", end.exit ?? ev.exit],
    ["took", end.ts ? (end.ts - ev.ts).toFixed(1) + " s" : (ev.phase === "start" ? "running" : null)],
    ["time", new Date(ev.ts * 1000).toLocaleTimeString()]];
  for (const k of ["passed", "failed", "adds", "dels", "verdict", "decision", "answer"]) if (data[k] != null) rows.push([k, data[k]]);
  let body = `<dl>${rows.filter(r => r[1] != null && r[1] !== "").map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`;
  if (ev.detail) body += `<pre>${esc(ev.detail)}</pre>`;
  if (ev.kind === "plan") body += `<pre>${(data.steps || []).map(s => `[${s.state}] ${esc(s.text)}`).join("\n")}</pre>`;
  if (data.diff) body += `<pre>${String(data.diff).split("\n").map(l => `<span class="${l[0] === "+" ? "add" : l[0] === "-" ? "del" : ""}">${esc(l)}</span>`).join("\n")}</pre>`;
  if (data.output) body += `<pre>${esc(data.output)}</pre>`;
  showDrawer(iconSvg(ev.icon, "k-" + kindOf(ev)), NAMES[ev.icon] || NAMES[ev.kind] || ev.kind, body);
  schedule();
}

function showDrawer(icon, title, body) {
  const d = $("#drawer");
  d.hidden = false;
  document.body.classList.add("drawer-open");
  d.innerHTML = `<h2>${icon}<span>${esc(title)}</span><button class="x">✕</button></h2>${body}`;
  d.querySelector(".x").onclick = () => { d.hidden = true; document.body.classList.remove("drawer-open"); S.sel = null; schedule(); };
}

// ---------- loop ----------
let pending = false;
function schedule() {
  if (pending) return;
  pending = true;
  requestAnimationFrame(() => { pending = false; render(); });
}
function render() {
  renderPlan(); renderTiles(); renderStatus(); renderAttention(); renderControls();
}

function applyTheme(c) {
  for (const [k, v] of Object.entries(c || {})) document.documentElement.style.setProperty("--" + k, "#" + v);
  const bg = (c && c.bg) || "1a110f";
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", "#" + bg);
}

function legend() {
  $("#legend").innerHTML = LEGEND.map(k => `<span class="k-${k}" title="${esc(NAMES[k])}">${iconSvg(k)}</span>`).join("");
}

async function boot() {
  S = fresh();
  legend();
  fetch("/api/theme").then(r => r.json()).then(c => { applyTheme(c); if (MAP) MAP.redraw(); });
  await refreshOverview();   // before the map's first listing, so agents' folders get room on it
  const info = await (await fetch("/api/info")).json();
  MAP = createMap($("#map"), {
    overlay,
    onSelect: n => { SEL = n; renderSelPanel(); },
    colourOfSession: id => colourOf(OV.find(x => x.id === id)),
    // paths the map always lists and gives room: home, and every agent's folder and grants
    interesting: () => [info.home].concat(...OV.filter(s => s.active || s.id === sessionId).map(s => [s.root].concat(s.grants.map(g => g.path)))).filter(Boolean),
  });
  window.glanceMap = MAP;   // for the end-to-end tests
  $("#map-world").onclick = () => MAP.fit();
  $("#map-fit").onclick = () => MAP.fitPC();
  $("#map-agent").onclick = () => { const s = current(); if (s && s.root) MAP.zoomTo(s.root); };
  $("#map-in").onclick = () => MAP.zoomBy(1.6);
  $("#map-out").onclick = () => MAP.zoomBy(1 / 1.6);
  setupControls();
  // phones: the agents list is a drawer behind the menu button; tapping beside it closes it
  $("#menu").onclick = () => document.body.classList.toggle("agents-open");
  document.addEventListener("click", e => {
    if (document.body.classList.contains("agents-open") && !e.target.closest("#agents, #menu")) document.body.classList.remove("agents-open");
  });
  $("#new").addEventListener("click", () => document.body.classList.remove("agents-open"));
  setInterval(refreshOverview, 2000);
  setInterval(() => {
    if (S.events.some(e => e.phase === "start" && !e.end)) schedule();
  }, 1000);
  const want = Q.get("session") || (OV.find(s => s.active) || {}).id || null;
  switchSession(want);
  if (!want) $("#new").click();
}

boot();
