"use strict";
// glance views: everything is derived from the session's event list (see glance/events.py).
const D = new Map();
const $ = (s) => {
  if (s[0] === "#" && !/[\s.>\[:]/.test(s.slice(1))) {
    const id = s.slice(1);
    let n = D.get(id);
    if (n && n.isConnected) return n;
    n = document.getElementById(id);
    if (n) D.set(id, n);
    return n;
  }
  return document.querySelector(s);
};
const NS = "http://www.w3.org/2000/svg";
const Q = new URLSearchParams(location.search);
const BOOT = window.GLANCE_BOOT || null;
const UPTO = Q.has("upto") ? +Q.get("upto") : Infinity;
const COMMAND_KINDS = new Set(["run", "rebuild", "download", "test", "commit"]);
const AGENT_COLOURS = [
  "var(--accent)",
  "var(--teal)",
  "var(--link)",
  "var(--info)",
  "var(--peach)",
];
const LEGEND = [
  "explore",
  "write",
  "write-new",
  "move",
  "run",
  "rebuild",
  "download",
  "web",
  "test",
  "review",
  "plan",
  "delegate",
  "commit",
  "say",
  "wait-model",
  "wait-command",
  "wait-user",
  "gate",
  "error",
  "loop",
  "done",
];
const NAMES = {
  explore: "reading / searching",
  write: "editing code",
  "write-new": "creating a file",
  move: "moving / copying files",
  trigger: "woken by a file change",
  run: "running a command",
  rebuild: "rebuilding",
  download: "downloading (saved to disk)",
  web: "reading from the internet",
  test: "testing",
  review: "reviewing",
  plan: "planning",
  delegate: "delegating to a subagent",
  commit: "committing",
  say: "model message",
  "wait-model": "waiting for the model",
  "wait-command": "waiting on a command",
  "wait-user": "waiting for you",
  ask: "waiting for you",
  gate: "one-way door: needs approval",
  error: "error",
  loop: "going in circles",
  done: "done",
  start: "session start",
  sleep: "asleep",
  access: "access",
  tasks: "tasks changed",
  continue: "tasks still open: going on",
};

let S;
let sessionId = null;
let currentProjectId = localStorage.getItem("glance-project") || null;
let archivedShown = localStorage.getItem("glance-show-archived") === "1";
let projectRootCache = "";
let mapView = "everything";
let dockOpen = false;
let dockView = "chat";
let dockFileName = "";
let chatRenderedSeq = 0;
let chatStick = true;
let chatReqKey = "";
let chatSessionId = null;
let fileEdit = { path: "", saved: "", dirty: false };
let fileOpenSeq = 0;
let backArmed = false;
let backTimer = null;

function fresh() {
  return {
    events: [],
    byId: new Map(),
    plan: [],
    planEv: null,
    agents: new Map([["main", AGENT_COLOURS[0]]]),
    cursor: new Map(),
    branches: [],
    tiles: [],
    error: null,
    loop: null,
    dismissed: new Set(),
    done: false,
    meta: {},
    ctileEls: new Map(),
    sel: null,
  };
}

const el = (tag, attrs = {}, parent = null) => {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
};
const esc = (s) =>
  String(s ?? "").replace(
    /[&<>"]/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c],
  );
const now = () => Date.now() / 1000;
const kindOf = (ev) => (ev.kind === "ask" ? "wait-user" : ev.kind);
const agentColour = (a) => {
  if (!S.agents.has(a))
    S.agents.set(a, AGENT_COLOURS[S.agents.size % AGENT_COLOURS.length]);
  return S.agents.get(a);
};
// an agent's identity as shown next to its name: the first model's provider/model, then " +N" for the rest
function modelIdent(s) {
  const ms =
    s && s.models && s.models.length
      ? s.models
      : s && s.provider
        ? [{ provider: s.provider, model: s.model }]
        : [];
  if (!ms.length) return "";
  const first = ms[0];
  let t = [first.provider, first.model].filter(Boolean).join(" / ");
  if (ms.length > 1) t += " +" + (ms.length - 1);
  return t;
}

// ---------- applying events ----------
function apply(ev) {
  if (ev.seq > UPTO) return;
  if (S.events.length && ev.seq <= S.events[S.events.length - 1].seq) return; // stream reconnect
  S.events.push(ev);
  agentColour(ev.agent || "main");
  const start = ev.phase === "end" ? S.byId.get(ev.id) : null;
  if (ev.phase === "start") S.byId.set(ev.id, ev);
  if (start) start.end = ev;
  const branch = S.branches.find((b) => b.agent === ev.agent);
  if (
    branch &&
    ev.phase !== "end" &&
    ev.kind !== "wait-model" &&
    ev.kind !== "think"
  )
    branch.events.push(ev);

  switch (ev.kind) {
    case "start":
      S.meta = Object.assign({}, S.meta, ev.data || {});
      S.done = false;
      break;
    case "plan":
      if ((ev.agent || "main") === "main") {
        S.plan = (ev.data && ev.data.steps) || [];
        S.planEv = ev;
      }
      break;
    case "review":
    case "delegate":
      if (ev.phase === "start") {
        const station = Math.max(
          0,
          S.plan.findIndex((s) => s.state === "doing"),
        );
        const agent = (ev.data && ev.data.agent) || ev.id;
        agentColour(agent);
        S.branches.push({ ev, agent, station, events: [], ended: false });
      } else {
        const b = S.branches.find((b) => b.ev.id === ev.id);
        if (b) b.ended = true;
      }
      break;
    case "error":
      S.error = ev;
      break;
    case "loop":
      S.loop = ev;
      break;
    case "done":
      S.done = true;
      S.error = null;
      S.loop = null;
      break;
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
const PALETTE = [
  "#ff8fa3",
  "#7dd3fc",
  "#a6e3a1",
  "#f9e2af",
  "#cba6f7",
  "#fab387",
  "#94e2d5",
  "#f5c2e7",
];
const ALWAYS_RO = ["/nix", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64"]; // system runtime every agent reads
let OV = []; // /api/overview: all recent agents
let MAP = null;
let es = null;
const colourOf = (s) => PALETTE[((s && s.colour) || 0) % PALETTE.length];
const inside = (p, q) => p === q || q === "/" || p.startsWith(q + "/");
const current = () => OV.find((x) => x.id === sessionId);

function accessOf(path, grants, colour) {
  let best = null;
  for (const g of grants)
    if (inside(path, g.path) && (!best || g.path.length > best.path.length))
      best = g;
  if (best) return { mode: best.mode, grant: best.path, colour };
  if (
    grants.some((g) => g.mode !== "none" && inside(g.path, path)) ||
    ALWAYS_RO.some((d) => inside(d, path))
  )
    return { mode: "partial", colour };
  if (ALWAYS_RO.some((d) => inside(path, d))) return { mode: "sys", colour };
  return { mode: "out", colour };
}

function overlay() {
  // every agent you have not deleted: its claims filled in its colour, its access outlined in its colour
  const claims = new Map(),
    anc = new Map(),
    outlines = new Map(),
    cursors = [],
    trails = [],
    talks = [],
    fileops = [];
  const addAnc = (p, c) => {
    if (!anc.has(p)) anc.set(p, new Set());
    anc.get(p).add(c);
  };
  const agents = OV.filter((s) => !s.closed);
  const pos = {};
  for (const s of agents) {
    const c = colourOf(s);
    for (const p of s.claims || []) {
      if (!claims.has(p)) claims.set(p, []);
      claims.get(p).push(c);
      for (let q = p; ;) {
        const i = q.lastIndexOf("/");
        q = i <= 0 ? "/" : q.slice(0, i);
        addAnc(q, c);
        if (q === "/") break;
      }
    }
    for (const g of s.grants || []) {
      if (!outlines.has(g.path)) outlines.set(g.path, []);
      outlines.get(g.path).push({ mode: g.mode, colour: c });
    }
    // GitHub repos it was given: outlined like its folders (solid = it may push, dashed = pull requests / issues only)
    const gh = (DOCK || []).find((gr) => gr.path === "@/github");
    if (gh && s.repos)
      for (const e of gh.items) {
        const p = s.repos[repoFull(e.device.detail.url)],
          at = "@/github/" + e.name;
        if (!p) continue;
        if (!outlines.has(at)) outlines.set(at, []);
        outlines.get(at).push({ mode: p.push ? "rw" : "ro", colour: c });
      }
    const touched = s.touched || [];
    const last = touched.length ? touched[touched.length - 1].path : null;
    if (
      touched.length > 1 &&
      (s.status === "working" || s.status === "waiting" || s.id === sessionId)
    ) {
      const start = touched.length > 60 ? touched.length - 60 : 0;
      const steps = [];
      for (let i = start; i < touched.length; i++) steps.push(touched[i].path);
      if (steps.length > 1) trails.push({ colour: c, steps });
    }
    if (s.cursor)
      cursors.push({
        id: s.id,
        asleep: s.asleep,
        path: s.cursor,
        colour: c,
        icon: s.action,
        label: s.current_task ? "#" + s.current_task : "",
        thought: s.thought,
        subs: s.subagents || [],
        cmds: commandsOf(s),
        seeing: s.seeing,
      });
    else if (last)
      cursors.push({
        id: s.id,
        asleep: s.asleep,
        path: last,
        colour: c,
        idle: true,
        icon:
          s.status === "done"
            ? "done"
            : s.status === "error"
              ? "error"
              : s.action || "start",
      });
    pos[s.id] = s.cursor || last;
    for (const o of s.fileops || [])
      fileops.push(
        Object.assign({ colour: c }, o, {
          ts: opSeen.get(s.id + o.ts + o.to) || o.ts,
        }),
      );
  }
  for (const s of agents)
    for (const k of s.talks || [])
      for (const to of k.to) {
        talks.push({
          file: k.file,
          fromPath: pos[s.id],
          toPath: pos[to],
          colour: colourOf(s),
          pending: k.pending,
          granted: k.granted,
          ts: k.ts,
        });
      }
  // file triggers: a wire from the watched file to its agent; a spark along it when it fires (from the agent that
  // changed the file, if one did), timed by this page's clock from when it first saw the firing
  const wires = [],
    sparks = [],
    now = Date.now() / 1000;
  for (const s of agents) {
    const c = colourOf(s),
      at = pos[s.id] || s.root;
    for (const t of s.triggers || [])
      wires.push({
        path: t.path,
        to: at,
        colour: c,
        on: t.on,
        text: t.text,
        signal: t.signal || "changed",
      });
    for (const f of s.fires || []) {
      const key = s.id + f.ts;
      if (!fireSeen.has(key)) fireSeen.set(key, overviewSeen ? now : 0);
      const age = now - fireSeen.get(key);
      if (age > 6) continue;
      const by = f.by && OV.find((x) => x.id === f.by);
      sparks.push({
        path: f.path,
        file: (f.changed || [])[0] || f.path,
        to: at,
        colour: c,
        age,
        from: by ? pos[by.id] : null,
        fromColour: by ? colourOf(by) : null,
      });
    }
    // a task it gave another agent: a spark from it to that agent
    for (const gv of s.gives || []) {
      const key = s.id + gv.ts + "give";
      if (!fireSeen.has(key)) fireSeen.set(key, overviewSeen ? now : 0);
      const age = now - fireSeen.get(key),
        to = pos[gv.to];
      if (age <= 6 && at && to)
        sparks.push({
          path: at,
          file: at,
          to,
          colour: c,
          age,
          from: null,
          fromColour: null,
        });
    }
  }
  // which programs the selected agent may run, for the marks on program tiles (bin/ folders)
  const sel = current(),
    rules = sel && !sel.closed ? sel.command_rules || {} : {};
  return {
    claims,
    anc,
    outlines,
    cursors,
    trails,
    talks,
    fileops,
    wires,
    sparks,
    runRules:
      sel && !sel.closed
        ? { programs: rules.programs || {}, default: rules.default || "allow" }
        : null,
  };
}

// an agent's commands for the map: running ones, and finished ones fading out over 5 s (timed by this page's clock,
// from when it first saw them start / end)
const cmdSeen = new Map(),
  fireSeen = new Map();
function commandsOf(s) {
  const t = Date.now() / 1000;
  const cmds = s.commands || [];
  const out = [];
  for (let i = 0; i < cmds.length; i++) {
    const k = cmds[i];
    const key = s.id + k.ts;
    if (!cmdSeen.has(key)) cmdSeen.set(key, { start: t });
    const seen = cmdSeen.get(key);
    if (k.end && !seen.end) seen.end = t;
    const gone = seen.end ? t - seen.end : 0;
    if (gone > 5) continue;
    const progs = [];
    const raw = k.programs || [];
    for (let j = 0; j < raw.length; j++)
      if (raw[j].path) progs.push(raw[j].path);
    out.push({
      cmd: k.cmd,
      icon: k.icon,
      running: !k.end,
      ok: k.exit === 0,
      fade: 1 - gone / 5,
      secs: t - seen.start,
      progs,
    });
  }
  return out;
}

// ---------- agents sidebar ----------
function foldedGroups() {
  try {
    return new Set(JSON.parse(localStorage.getItem("glance-folded") || "[]"));
  } catch (e) {
    return new Set();
  }
}
// the camera goes to where the agent is: the folder of the file it works on now, or where it last stopped
function lookAt(s) {
  if (!s || !MAP) return;
  const at =
    s.cursor ||
    (s.touched && s.touched.length
      ? s.touched[s.touched.length - 1].path
      : null);
  if (at && at !== s.root) MAP.zoomTo(at.slice(0, at.lastIndexOf("/")) || "/");
  else if (s.root) MAP.zoomTo(s.root);
  else if ((s.grants || []).length) MAP.zoomTo(s.grants[0].path);
}
// delete needs two clicks; which agent is waiting for the second click survives the sidebar's 2 s redraws
let pendingDelete = null;
const armed = (id) =>
  pendingDelete && pendingDelete.id === id && Date.now() < pendingDelete.until;
const STATUS_ICON = {
  working: "wait-model",
  waiting: "wait-user",
  done: "done",
  error: "error",
  idle: "start",
};
function renderSidebar() {
  const list = $("#agent-list");
  const act = visibleSessions();
  // asleep (nothing to do, or resting until a set time: usage limit): its status icon is a Z, the time in its tooltip
  const icon = (s) =>
    s.asleep
      ? `<span class="zz" title="${esc(s.sleep_until ? "asleep: resting until " + fmtTime(s.sleep_until) : "asleep: nothing to do")}">${iconSvg("sleep", "k-sleep")}</span>`
      : iconSvg(
          STATUS_ICON[s.status] || "start",
          "k-" + (STATUS_ICON[s.status] || "start"),
        );
  const item = (s) =>
    `<li class="agent${s.id === sessionId ? " sel" : ""}${s.active ? "" : " old"}${s.asleep ? " asleep" : ""}" data-id="${esc(s.id)}" style="--c:${colourOf(s)}">
      <span class="sw"></span>${icon(s)}
      <span class="nm"><span class="nm-title"><b>${esc(s.title || s.id)}</b>${
        normRoot(s.root)
          ? ""
          : `<em class="arch-tag" title="legacy agent without a project folder">Archived</em>`
      }</span><small>${
        s.current_task
          ? esc(
              "on task " +
                s.current_task +
                ": " +
                (s.tasks[s.current_task - 1] || {}).text,
            )
          : esc(modelIdent(s))
      }</small></span>
      <button class="close${armed(s.id) ? " sure" : ""}" title="delete this agent: it stops and gives up its access and claims">${armed(s.id) ? "delete?" : "✕"}</button></li>` +
    // its subagents, hung under it in its colour (the same dots on leashes on the map)
    (s.subagents || [])
      .map(
        (
          sb,
        ) => `<li class="sub${sb.active ? "" : " old"}" style="--c:${colourOf(s)}" title="${esc(sb.task || "")}">
      <span class="sw"></span>${iconSvg(sb.icon || "delegate", "k-" + (sb.role === "review" ? "review" : "delegate"))}
      <span class="nm"><b>${sb.role === "review" ? "reviewer" : "subagent"}</b><small>${esc(sb.task || "")}</small></span></li>`,
      )
      .join("");
  // groups (set in the agent panel): agents without one first, then each group under a header that folds; a folded
  // group still shows one dot per agent in its colour (bright = working)
  const groups = new Map([["", []]]);
  for (const s of act) {
    const k = s.group || "";
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(s);
  }
  const folded = foldedGroups();
  let html = "";
  for (const [name, members] of groups) {
    if (!name) {
      html += members.map(item).join("");
      continue;
    }
    const shut = folded.has(name),
      busy = members.filter(
        (s) => s.status === "working" || s.status === "waiting",
      ).length;
    html += `<li class="ghd${shut ? " shut" : ""}" data-grp="${esc(name)}"><span class="tw">${shut ? "▸" : "▾"}</span><b>${esc(name)}</b>
      <small>${members.length}${busy ? " · " + busy + " working" : ""}</small>
      ${shut ? `<span class="gdots">${members.map((s) => `<i style="--c:${colourOf(s)}" class="${s.asleep ? "" : "on"}"></i>`).join("")}</span>` : ""}</li>`;
    if (!shut)
      html += `<li class="gbody"><ul>${members.map(item).join("")}</ul></li>`;
  }
  list.innerHTML = act.length
    ? html
    : `<li class="none">no agents yet: + New</li>`;
  list.querySelectorAll("li.ghd").forEach(
    (h) =>
      (h.onclick = () => {
        const f = foldedGroups(),
          k = h.dataset.grp;
        f.has(k) ? f.delete(k) : f.add(k);
        localStorage.setItem("glance-folded", JSON.stringify([...f]));
        renderSidebar();
      }),
  );
  list.querySelectorAll("li[data-id]").forEach(
    (li) =>
      (li.onclick = (e) => {
        if (e.target.closest(".close")) return;
        document.body.classList.remove("agents-open"); // phones: the drawer closes once an agent is picked
        const id = li.dataset.id;
        switchSession(id);
        lookAt(OV.find((x) => x.id === id));
      }),
  );
  list.querySelectorAll(".close").forEach(
    (b) =>
      (b.onclick = async (e) => {
        e.stopPropagation();
        const id = b.closest("li").dataset.id;
        if (!armed(id)) {
          pendingDelete = { id, until: Date.now() + 6000 };
          renderSidebar();
          setTimeout(renderSidebar, 6100);
          return;
        }
        pendingDelete = null;
        const r = await post("/api/close", { session: id });
        if (!r.ok) flash(r.data.error || "could not delete the agent");
        if (id === sessionId) switchSession(null);
        refreshOverview();
      }),
  );
}

// overview answers can arrive out of order (a periodic one started before a save ends after it): only the newest counts
let ovAsked = 0,
  ovShown = 0,
  ovSig = "";
async function refreshOverview() {
  const mine = ++ovAsked;
  let got;
  try {
    got = await (await fetch("/api/overview")).json();
  } catch (e) {
    return;
  }
  if (mine < ovShown) return; // an older answer than the one already shown
  ovShown = mine;
  OV = got;
  const sig = JSON.stringify(OV);
  const changed = sig !== ovSig;
  if (changed) {
    renderSidebar();
    renderNeeds();
    renderSelPanel();
    renderAgentPanel();
    ovSig = sig;
  }
  if (changed || !overviewSeen) {
    const fresh = [];
    const written = [];
    const touchedPaths = [];
    const nowSec = Date.now() / 1000;
    for (const s of OV) {
      const active = s.active || s.id === sessionId;
      const ops = s.fileops || [];
      for (let i = 0; i < ops.length; i++) {
        const o = ops[i];
        const k = s.id + o.ts + o.to;
        if (!opSeen.has(k)) {
          opSeen.set(k, overviewSeen ? nowSec : o.ts);
          if (overviewSeen) fresh.push(o.to);
        }
      }
      const touched = s.touched || [];
      for (let i = 0; i < touched.length; i++) {
        const t = touched[i];
        if (active && t.path) touchedPaths.push(t.path);
        if (t.kind !== "write") continue;
        const k = s.id + t.ts + t.path;
        if (!writeSeen.has(k)) {
          writeSeen.add(k);
          if (overviewSeen) written.push(t.path);
        }
      }
    }
    if (MAP) {
      if (overviewSeen) {
        MAP.refreshPaths(
          touchedPaths,
          fresh,
          fresh.length ? written.concat(fresh) : written,
        );
        for (const s of OV) {
          const ops = s.fileops || [];
          for (let i = 0; i < ops.length; i++) {
            const o = ops[i];
            if (o.op !== "move" || !o.from) continue;
            const key = s.id + o.ts + o.from;
            if (movesSeen.has(key)) continue;
            movesSeen.add(key);
            const dir = o.from.slice(0, o.from.lastIndexOf("/")) || "/";
            if (nowSec - (opSeen.get(s.id + o.ts + o.to) || 0) < 60)
              setTimeout(() => MAP.reloadPath(dir), 1800);
          }
        }
      } else {
        for (const s of OV) {
          const ops = s.fileops || [];
          for (let i = 0; i < ops.length; i++) {
            const o = ops[i];
            if (o.op !== "move" || !o.from) continue;
            movesSeen.add(s.id + o.ts + o.from);
          }
        }
      }
      MAP.redraw();
      overviewSeen = true;
    }
  }
  if (changed) {
    const s = current();
    if (s)
      S.meta = Object.assign({}, S.meta, {
        title: s.title,
        provider: s.provider,
        model: s.model,
        root: s.root,
        models: s.models,
      });
    schedule();
  }
}
const movesSeen = new Set(),
  opSeen = new Map(),
  writeSeen = new Set();
let overviewSeen = false;
let ovTimer = null;
function refreshSoon() {
  clearTimeout(ovTimer);
  ovTimer = setTimeout(refreshOverview, 250);
}

function switchSession(id) {
  if (es) es.close();
  sessionId = id;
  history.replaceState(
    null,
    "",
    id ? "?session=" + encodeURIComponent(id) : location.pathname,
  );
  S = fresh();
  $("#tiles").innerHTML = "";
  $("#drawer").hidden = true;
  document.body.classList.remove("drawer-open");
  if (isMobileDock()) document.body.classList.add("agent-sheet-closed");
  else document.body.classList.remove("agent-sheet-closed");
  const s = current();
  if (s)
    S.meta = {
      title: s.title,
      provider: s.provider,
      model: s.model,
      root: s.root,
      models: s.models,
    };
  if (id) {
    es = new EventSource("/api/stream?session=" + encodeURIComponent(id));
    es.onmessage = (m) => {
      apply(JSON.parse(m.data));
      refreshSoon();
    };
  }
  renderSidebar();
  renderSelPanel();
  renderAgentPanel(true);
  if (s && s.root && MAP) MAP.zoomTo(s.root);
  if (id) openDock("chat");
  else closeDock();
  schedule();
}

// ---------- agent panel: name, identity, tasks (editable any time) ----------
let brief = { id: null, dirty: false };
const workFor = new Map(); // agent -> minutes picked next to "Work on tasks" (0 = no time limit)
// how far its work can be trusted: tasks you accepted / sent back, and how often its checks passed when they ran
function recordHtml(s) {
  const r = s.record;
  if (!r || !(r.accepted || r.sent_back || r.checks_run)) return "";
  return `<div class="record" title="tasks you accepted and sent back, and how often its checks passed when they ran">
    <span class="ok">✓ ${r.accepted} accepted</span> · <span class="${r.sent_back ? "bad" : ""}">↺ ${r.sent_back} sent back</span>
    ${r.checks_run ? ` · checks ${r.checks_passed}/${r.checks_run} passed` : ""}</div>`;
}
function fmtTime(ts) {
  return ts
    ? new Date(ts * 1000).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
      })
    : "";
}
function autosize(el) {
  if (!el) return;
  el.style.height = "auto";
  const h = el.scrollHeight + 2; // include the 1px borders (scrollHeight excludes them)
  const max = parseFloat(getComputedStyle(el).lineHeight || "18") * 8 + 14;
  el.style.height = Math.min(h, max) + "px";
  el.style.overflowY = h > max ? "auto" : "hidden";
}
function renderAgentPanel(force) {
  const box = $("#agent-panel"),
    s = current();
  if (!s || s.closed) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const editing =
    box.contains(document.activeElement) &&
    document.activeElement.matches("input, textarea, select");
  if (
    !force &&
    brief.id === s.id &&
    (editing || brief.dirty || (schedEdit && schedEdit.session === s.id))
  )
    return; // never overwrite what you are typing
  // redraw only when something shown changed (a redraw would close open lists under your mouse)
  const sig = JSON.stringify([
    s.id,
    s.title,
    s.identity,
    s.tasks,
    s.task_times,
    s.task_changes,
    s.current_task,
    s.status,
    s.no_questions,
    s.schedules,
    s.group,
    s.can_task,
    s.gates,
    s.gate_results,
    s.record,
    s.models,
    OV.filter((x) => !x.closed && x.id !== s.id).map((x) => [x.id, x.title]),
    s.deadline,
    s.deadline && Math.round((s.deadline - Date.now() / 1000) / 60),
  ]); // (minutes left: redrawn each minute)
  if (!force && brief.id === s.id && brief.sig === sig) return;
  const openLists = new Set(
    [...box.querySelectorAll("details.chg[open]")].map(
      (d) => d.closest("li").dataset.i,
    ),
  );
  const oldAdd = box.querySelector(".add-task textarea"),
    draft = brief.id === s.id && oldAdd ? oldAdd.value : "";
  brief = { id: s.id, dirty: false, sig };
  const T = s.task_times || [];
  const STATE = {
    todo: "to do",
    doing: "doing",
    review: "done? review it",
    accepted: "accepted",
    redo: "redo",
  };
  box.style.setProperty("--c", colourOf(s));
  const groupNames = [
    ...new Set(OV.filter((x) => !x.closed && x.group).map((x) => x.group)),
  ];
  const others = OV.filter((x) => !x.closed && x.id !== s.id);
  box.innerHTML = `<input class="title" value="${esc(s.title)}" title="name">
    <label class="grouprow">Group <input class="group" list="group-names" value="${esc(s.group || "")}" placeholder="none: type a name to group agents in the left bar" autocomplete="off">
      <datalist id="group-names">${groupNames.map((g) => `<option value="${esc(g)}">`).join("")}</datalist></label>
    <div class="models"><span>Models</span><div class="medit"></div></div>
    ${
      others.length
        ? `<div class="cantask" title="which agents this one may give tasks to (with its give_task tool)"><span>May give tasks to</span>
      ${others.map((o) => `<button class="chip${(s.can_task || []).includes(o.id) ? " on" : ""}" data-to="${esc(o.id)}" style="--c:${colourOf(o)}">${esc(o.title || o.id)}</button>`).join("")}</div>`
        : ""
    }
    <label>Identity <textarea class="identity" rows="3" placeholder="who this agent is and what it is for">${esc(s.identity || "")}</textarea></label>
    ${recordHtml(s)}
    <div class="tasks-hd">Tasks${s.current_task ? ` <small>on #${s.current_task}</small>` : ""}</div>
    <ol class="tasks">${(s.tasks || [])
      .map(
        (t, i) => `<li class="t-${t.state}" data-i="${i}">
      <button class="st" title="${esc(STATE[t.state] || t.state)}">${t.state === "accepted" ? "✓" : t.state === "review" ? "?" : t.state === "doing" ? "▶" : t.state === "redo" ? "↺" : "○"}</button>
      <span class="tx"><textarea rows="1">${esc(t.text)}</textarea><small>${[
        T[i] && T[i].doing ? "started " + fmtTime(T[i].doing) : "",
        T[i] && T[i].review ? "crossed off " + fmtTime(T[i].review) : "",
        T[i] && T[i].accepted ? "accepted " + fmtTime(T[i].accepted) : "",
        t.state === "redo" && t.feedback ? "feedback: " + esc(t.feedback) : "",
        t.from
          ? "from " +
            esc(
              (OV.find((x) => x.id === t.from) || {}).title || "another agent",
            )
          : "",
      ]
        .filter(Boolean)
        .join(" · ")}</small>
      ${
        t.check
          ? `<button class="chk${t.checked ? (t.checked.ok ? " ok" : " bad") : ""}" data-check title="must pass before the task counts as done (glance runs it when the agent crosses it off); click to change">
        ${t.checked ? (t.checked.ok ? "✓" : "✗") : "○"} check <code>${esc(t.check)}</code>${t.checked ? "" : " <small>not run yet</small>"}</button>`
          : `<button class="chk add" data-check title="a command that must pass before this task counts as done, e.g. a test">+ check…</button>`
      }
      ${
        t.min_minutes
          ? `<button class="chk${(t.worked || 0) >= t.min_minutes * 60 ? " ok" : ""}" data-min title="the agent must work on it this long before it can be done (it keeps looking for more within the task, and is started again if it stops); click to change">
        ⏱ ${Math.floor((t.worked || 0) / 60)} / ${t.min_minutes} min</button>`
          : `<button class="chk add" data-min title="make the agent work on it for at least this long before it can be done">⏱ min time…</button>`
      }
      ${(t.subtasks || []).length ? `<ul class="subs">${t.subtasks.map((st) => `<li class="s-${esc(st.state)}">${st.state === "done" ? "✓" : st.state === "doing" ? "▶" : st.state === "dropped" ? "–" : "○"} ${esc(st.text)}</li>`).join("")}</ul>` : ""}
      ${
        (s.task_changes || [])[i] &&
        s.task_changes[i].length &&
        ["review", "accepted", "redo", "doing"].includes(t.state)
          ? `<details class="chg"><summary>${s.task_changes[i].length} file${s.task_changes[i].length > 1 ? "s" : ""} changed</summary>
        <ul>${s.task_changes[i].map((c, j) => `<li><a href="#" data-diff="${j}" title="${esc(c.path)}">${esc(c.path.split("/").pop())}</a>${c.new ? " <em>new</em>" : ""} <span class="add">+${c.adds}</span> <span class="del">−${c.dels}</span> <button class="mini" data-show="${j}" title="show on the map">map</button></li>`).join("")}</ul></details>`
          : ""
      }
      ${t.state === "review" ? `<span class="rv"><button class="yes" data-acc>Accept</button><button data-redo>Redo…</button></span><form class="fb" hidden><input class="fbtext" placeholder="what should change?"><input class="fbcheck" placeholder="check that proves it is fixed (optional), e.g. pytest tests/test_login.py"><button>Send back</button></form>` : ""}</span>
      <button class="del" title="remove">✕</button></li>`,
      )
      .join("")}</ol>
    <div class="gates" title="commands every task must pass before it counts as done: lint, type check, tests (glance runs them when the agent crosses a task off)">
      <div class="gh2">Checks for every task <button class="mini" data-gates>edit…</button></div>
      ${
        (s.gates || [])
          .map((g) => {
            const res = (s.gate_results || {})[g];
            return `<div class="chk${res ? (res.ok ? " ok" : " bad") : ""}">${res ? (res.ok ? "✓" : "✗") : "○"} <code>${esc(g)}</code></div>`;
          })
          .join("") ||
        `<small>none: add lint, type checks or tests that every task must pass</small>`
      }</div>
    <form class="add-task"><textarea rows="2" placeholder="New task… (Enter adds, Shift+Enter new line)"></textarea><div class="add-row"><button type="submit">Add</button></div></form>
    ${
      s.deadline
        ? `<div class="timeleft">${iconSvg("wait-command", "k-run")} stops at ${fmtTime(s.deadline)} · ${Math.max(0, Math.round((s.deadline - Date.now() / 1000) / 60))} min left
      <button class="mini" data-more>+15 min</button><button class="mini" data-nolimit>no limit</button></div>`
        : ""
    }
    <div class="btns"><button class="save" hidden>Save</button>
      <select class="for" title="stop it automatically after this long"><option value="0">no time limit</option><option value="15">for 15 min</option>
        <option value="30">for 30 min</option><option value="60">for 1 hour</option><option value="120">for 2 hours</option><option value="240">for 4 hours</option></select>
      <button class="yes" data-work ${s.status === "working" ? "disabled" : ""} title="${s.status === "working" ? "the agent is working" : ""}">Work on tasks</button></div>${settingsHtml(s)}`;
  const medit = box.querySelector(".medit");
  if (medit)
    modelEditor(
      medit,
      s.models && s.models.length
        ? s.models
        : [{ provider: s.provider, model: s.model }],
      PROVIDERS,
      (models) => {
        if (models.some((m) => !m.model)) return; // an Other… row without an id yet: saved once it has one
        modelSaves = modelSaves.then(async () => {
          // one save at a time, in the order of the clicks
          const r = await post("/api/models", { session: s.id, models });
          if (!r.ok) flash(r.data.error);
          await refreshOverview();
          renderAgentPanel(true);
        });
      },
    );
  const forSel = box.querySelector(".for");
  forSel.value = String(workFor.get(s.id) || 0); // (the choice survives redraws)
  forSel.onchange = () => workFor.set(s.id, +forSel.value);
  const more = box.querySelector("[data-more]"),
    nolimit = box.querySelector("[data-nolimit]");
  if (more)
    more.onclick = async () => {
      await post("/api/deadline", { session: s.id, minutes: 15, add: true });
      await refreshOverview();
      renderAgentPanel(true);
    };
  if (nolimit)
    nolimit.onclick = async () => {
      await post("/api/deadline", { session: s.id, minutes: 0 });
      await refreshOverview();
      renderAgentPanel(true);
    };
  wireSettings(box, s);
  box.querySelector("[data-gates]").onclick = () => {
    // one command per line
    const g = box.querySelector(".gates");
    g.innerHTML = `<div class="gh2">Checks for every task <small>one command per line</small></div>
      <textarea rows="3" placeholder="e.g.&#10;ruff check .&#10;python3 -m pytest -q">${esc((s.gates || []).join("\n"))}</textarea>
      <div class="add-row"><button class="mini" data-gsave>Save</button></div>`;
    const ta = g.querySelector("textarea");
    ta.focus();
    g.querySelector("[data-gsave]").onclick = async () => {
      const r = await post("/api/gates", {
        session: s.id,
        gates: ta.value.split("\n"),
      });
      if (!r.ok) {
        flash(r.data.error || "could not save the checks");
        return;
      }
      s.gates = r.data.gates;
      ta.blur();
      renderAgentPanel(true);
      refreshSoon();
    };
  };
  const grp = box.querySelector(".group");
  const saveGroup = async () => {
    if (grp.value.trim() === (s.group || "")) return;
    const r = await post("/api/group", { session: s.id, group: grp.value });
    if (!r.ok) {
      flash(r.data.error || "could not change the group");
      return;
    }
    s.group = r.data.group;
    renderSidebar();
    refreshSoon();
  };
  grp.onchange = saveGroup;
  box.querySelectorAll(".cantask .chip").forEach(
    (b) =>
      (b.onclick = async () => {
        const now = new Set(s.can_task || []),
          id = b.dataset.to;
        now.has(id) ? now.delete(id) : now.add(id);
        const r = await post("/api/cantask", { session: s.id, to: [...now] });
        if (!r.ok) {
          flash(r.data.error || "could not change it");
          return;
        }
        s.can_task = r.data.can_task;
        renderAgentPanel(true);
        refreshSoon();
      }),
  );
  grp.onkeydown = (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      grp.blur();
    }
  };
  box.querySelectorAll("details.chg").forEach((d) => {
    if (openLists.has(d.closest("li").dataset.i)) d.open = true;
  });
  const tasks = () =>
    [...box.querySelectorAll(".tasks > li")].map((li) => {
      const t = (s.tasks || [])[+li.dataset.i] || {};
      return Object.assign({}, t, {
        text: li.querySelector(".tx textarea").value,
      });
    });
  const save = async (extra) => {
    const body = Object.assign(
      {
        session: s.id,
        title: box.querySelector(".title").value,
        identity: box.querySelector(".identity").value,
        tasks: tasks(),
      },
      extra || {},
    );
    // one save at a time: a second click before the redraw would work from the old list (and its old numbers)
    const taskBtns = box.querySelectorAll(".tasks button, .add-task button");
    taskBtns.forEach((b) => {
      b.disabled = true;
    });
    const r = await post("/api/agent", body);
    if (!r.ok) {
      taskBtns.forEach((b) => {
        b.disabled = false;
      });
      flash(r.data.error || "could not save");
      return r;
    }
    brief.dirty = false;
    // drawn from what the server saved, at once (not only after the next overview, which may fail or be older)
    const cur = current();
    if (cur && cur.id === s.id)
      Object.assign(cur, {
        tasks: r.data.tasks,
        title: r.data.title,
        identity: r.data.identity,
      });
    renderAgentPanel(true);
    await refreshOverview();
    renderAgentPanel(true);
    return r;
  };
  const markDirty = () => {
    brief.dirty = true;
    box.querySelector(".save").hidden = false;
  };
  box.querySelectorAll(".title, .identity, .tx textarea").forEach((i) => {
    i.oninput = () => {
      markDirty();
      autosize(i);
    };
  });
  box
    .querySelectorAll(".identity, .tx textarea, .add-task textarea")
    .forEach(autosize);
  box.querySelector(".save").onclick = () => save();
  box.querySelectorAll(".tasks > li").forEach((li) => {
    const i = +li.dataset.i;
    li.querySelector(".tx textarea").onkeydown = (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        save();
      }
    };
    li.querySelector(".del").onclick = () => {
      const ts = tasks();
      ts.splice(i, 1);
      save({ tasks: ts });
    };
    li.querySelector("[data-min]").onclick = () => {
      // how long the agent must work on it before it can be done
      const v = prompt(
        "Minutes the agent must work on this task before it can be done (it looks for more to do within it, " +
          "and is started again if it stops). Empty or 0: no minimum.",
        (s.tasks[i] || {}).min_minutes || "",
      );
      if (v === null) return;
      const m = parseInt(v, 10),
        ts = tasks();
      if (m > 0) ts[i].min_minutes = Math.min(m, 1440);
      else delete ts[i].min_minutes;
      save({ tasks: ts });
    };
    li.querySelector("[data-check]").onclick = () => {
      // the check that decides when this task is done
      const v = prompt(
        "A command that must pass before this task counts as done (e.g. pytest tests/test_login.py).\nEmpty: no check.",
        (s.tasks[i] || {}).check || "",
      );
      if (v === null) return;
      const ts = tasks();
      ts[i].check = v.trim();
      save({ tasks: ts });
    };
    li.querySelector(".st").onclick = () => {
      // you can also move a task yourself: to do -> doing -> to do
      const ts = tasks();
      ts[i].state =
        ts[i].state === "todo"
          ? "doing"
          : ts[i].state === "accepted"
            ? "accepted"
            : "todo";
      save({ tasks: ts });
    };
    const ch = (s.task_changes || [])[i] || [];
    li.querySelectorAll("[data-diff]").forEach(
      (x) =>
        (x.onclick = (e) => {
          e.preventDefault();
          const c = ch[+x.dataset.diff];
          showDrawer(
            iconSvg("write", "k-write"),
            c.path,
            `<dl><dt>task</dt><dd>${i + 1}. ${esc((s.tasks[i] || {}).text)}</dd><dt>changes</dt><dd><span class="add">+${c.adds}</span> <span class="del">−${c.dels}</span>${c.new ? " (new file)" : ""}</dd></dl>` +
              (c.diff
                ? `<pre>${c.diff
                    .split("\n")
                    .map(
                      (l) =>
                        `<span class="${l[0] === "+" ? "add" : l[0] === "-" ? "del" : ""}">${esc(l)}</span>`,
                    )
                    .join("\n")}</pre>`
                : `<p class="hint">no diff recorded</p>`),
          );
        }),
    );
    li.querySelectorAll("[data-show]").forEach(
      (x) => (x.onclick = () => MAP.select(ch[+x.dataset.show].path)),
    );
    const acc = li.querySelector("[data-acc]");
    if (acc)
      acc.onclick = async () => {
        const r = await post("/api/review", {
          session: s.id,
          number: i + 1,
          accept: true,
        });
        if (!r.ok) flash(r.data.error);
        await refreshOverview();
        renderAgentPanel(true);
      };
    const redo = li.querySelector("[data-redo]");
    if (redo)
      redo.onclick = () => {
        const f = li.querySelector(".fb");
        f.hidden = false;
        f.querySelector("input").focus();
      };
    const fb = li.querySelector(".fb");
    if (fb)
      fb.onsubmit = async (e) => {
        e.preventDefault();
        const r = await post("/api/review", {
          session: s.id,
          number: i + 1,
          accept: false,
          feedback: fb.querySelector(".fbtext").value,
          check: fb.querySelector(".fbcheck").value,
        });
        if (!r.ok) flash(r.data.error);
        await refreshOverview();
        renderAgentPanel(true);
      };
  });
  const addTa = box.querySelector(".add-task textarea");
  addTa.value = draft; // a half-typed task survives redraws
  autosize(addTa);
  const addTask = async () => {
    const v = addTa.value.trim();
    if (!v) return null;
    const r = await save({
      tasks: tasks().concat([{ text: v, state: "todo" }]),
    });
    if (r && r.ok) {
      addTa.value = "";
      autosize(addTa);
    }
    return r;
  };
  addTa.oninput = () => autosize(addTa);
  addTa.onkeydown = (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      addTask();
    }
  };
  box.querySelector(".add-task").onsubmit = (e) => {
    e.preventDefault();
    addTask();
  };
  box.querySelector("[data-work]").onclick = async () => {
    if (addTa.value.trim()) {
      const r = await addTask();
      if (!r || !r.ok) return;
    }
    const fresh = current();
    if (!(
      fresh &&
      (fresh.tasks || []).some((t) =>
        ["todo", "doing", "redo"].includes(t.state),
      )
    )) {
      flash("Add a task first — type it above and press Enter or Add");
      return;
    }
    const mins = workFor.get(fresh.id) || 0;
    if (mins) {
      // only this long, then it is stopped
      const d = await post("/api/deadline", {
        session: fresh.id,
        minutes: mins,
      });
      if (!d.ok) {
        flash(d.data.error || "could not set the time limit");
        return;
      }
    }
    const r = await post("/api/say", {
      session: fresh.id,
      text: "Work on your tasks.",
    });
    if (!r.ok) flash(r.data.error || "could not start");
    refreshSoon();
  };
}

// ---------- selection panel: what is this, and what may the selected agent do with it ----------
let SEL = null;
function fmtSize(n) {
  return n < 1024
    ? n + " B"
    : n < 1048576
      ? (n / 1024).toFixed(1) + " KB"
      : n < 1073741824
        ? (n / 1048576).toFixed(1) + " MB"
        : (n / 1073741824).toFixed(1) + " GB";
}
// a tile of the world (servers, devices, GitHub): what it is, no access or file buttons (yet)
const DEVICE_KIND = {
  server: ["server", "server"],
  tailnet: ["phone", "tailnet device"],
  router: ["router", "router"],
  lan: ["lan", "device on the local network"],
  printer: ["printer", "printer"],
  bluetooth: ["bluetooth", "Bluetooth device"],
  usb: ["usb", "USB device"],
  drive: ["drive", "USB drive"],
  repo: ["repo", "GitHub repository"],
};
function renderWorldPanel(box, n) {
  const srv = /^@\/servers\/([^/]+)\/(.+)$/.exec(n.path); // a folder or file on a server
  const dv = n.info.device,
    [icon, kind] = dv
      ? DEVICE_KIND[dv.kind] || ["lan", dv.kind]
      : srv
        ? n.dir
          ? ["folder", "folder on " + srv[1] + ": /" + srv[2]]
          : [
              "write",
              fmtSize(n.info.size || 0) + " on " + srv[1] + ": /" + srv[2],
            ]
        : ["folder", "area"];
  const facts = dv
    ? [
        ["status", dv.online ? "online" : "offline"],
        dv.address ? ["address", dv.address] : null,
      ]
        .concat(Object.entries(dv.detail || {}).filter(([, v]) => v))
        .filter(Boolean)
    : [];
  const url =
    dv && dv.detail && /^https:\/\/github\.com\//.test(dv.detail.url || "")
      ? dv.detail.url
      : "";
  const signals = dv && dv.kind !== "repo"; // devices and servers emit online / offline
  // a GitHub repo: what the selected agent may do on it without asking (pushes with your git / gh login)
  const full = dv && dv.kind === "repo" ? repoFull(url) : null,
    ag = current();
  let repoHtml = "";
  if (full && ag && !ag.closed) {
    const perms = (ag.repos || {})[full] || {};
    const tb = (k, label) =>
      `<button data-rp="${k}" class="${perms[k] ? "on" : ""}">${label}</button>`;
    repoHtml = `<div class="acc" style="--c:${colourOf(ag)}"><span class="who"><span class="sw"></span>${esc(ag.title || ag.id)} on ${esc(full)}</span>
      <div class="seg">${tb("push", "Push")}${tb("force", "Force push")}${tb("prs", "Pull requests")}${tb("issues", "Issues")}</div>
      <small>${Object.keys(perms).length ? "it does these without asking you, with your git / gh login" : "nothing: pushing and pull requests ask you first"}</small></div>`;
  }
  const draft = signals ? signalDraft(box, n) : null;
  box.innerHTML = `<div class="hd">${iconSvg(icon, dv && dv.online ? "k-review" : "k-wait-model")}<code title="${esc(n.path)}">${esc(n.name)}</code><button class="x" title="close">✕</button></div>
    <div class="meta">${esc(kind)}${n.dir && n.children ? " · " + n.children.length + " inside" : ""}</div>
    ${facts.length ? `<dl class="facts">${facts.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>` : ""}
    ${signals ? signalsHtml(n) : ""}${repoHtml}
    <div class="btns">${n.dir ? `<button data-zoom>Zoom in</button>` : ""}${dv && dv.kind === "drive" && dv.detail.mount ? `<button data-mount>Show its files</button>` : ""}${url ? `<a class="btnlink" href="${esc(url)}" target="_blank" rel="noopener">Open on GitHub</a>` : ""}</div>`;
  box.querySelector(".x").onclick = () => {
    SEL = null;
    renderSelPanel();
  };
  if (signals) wireSignals(box, n, draft);
  box.querySelectorAll("[data-rp]").forEach(
    (b) =>
      (b.onclick = async () => {
        const perms = Object.assign({}, (ag.repos || {})[full] || {}),
          k = b.dataset.rp;
        perms[k] = !perms[k];
        if (k === "force" && perms.force) perms.push = true; // force push is a kind of push
        if (k === "push" && !perms.push) perms.force = false;
        const r = await post("/api/repos", {
          session: ag.id,
          repo: full,
          perms: Object.fromEntries(
            Object.entries(perms).map(([x, v]) => [x, !!v]),
          ),
        });
        if (!r.ok) {
          flash(r.data.error || "could not change it");
          return;
        }
        ag.repos = r.data.repos;
        renderSelPanel();
        MAP.redraw();
        refreshSoon();
      }),
  );
  const z = box.querySelector("[data-zoom]");
  if (z) z.onclick = () => MAP.zoomTo(n.path);
  if (dv && dv.kind === "repo") showRepoPlaces(box, n);
  const m = box.querySelector("[data-mount]");
  if (m) m.onclick = () => MAP.select(dv.detail.mount);
}

// ---------- devices dock: what is around this PC, as icons rather than map areas ----------
// Servers, phones, the network, printers, Bluetooth, USB and GitHub repos hold no files on this PC (servers: over
// ssh), so they are chips here, grouped, with an online dot, instead of tiles sized like folders. A chip opens its
// facts in the selection panel; a server that answers over ssh opens its files on the map, beside This PC.
const DOCK_GROUPS = [
  ["Servers", "@/servers"],
  ["Phones & tailnet", "@/devices/tailnet"],
  ["Network", "@/devices/network"],
  ["Printers", "@/devices/printers"],
  ["Bluetooth", "@/devices/bluetooth"],
  ["USB", "@/devices/usb"],
  ["GitHub", "@/github"],
];
let DOCK = null; // [{title, path, items: [entry]}], null until loaded
async function loadDock() {
  const got = await Promise.all(
    DOCK_GROUPS.map(async ([title, path]) => {
      try {
        const r = await fetch("/api/fs?path=" + encodeURIComponent(path));
        if (!r.ok) return null;
        const d = await r.json();
        return {
          title,
          path,
          items: (d.entries || []).filter((e) => e.device),
        };
      } catch (e) {
        return null;
      }
    }),
  );
  DOCK = got.filter((g) => g && g.items.length);
  if (MAP) MAP.setDevices(DOCK); // drawn on the map too: round icons left of This PC
  renderDock();
}
function renderDock() {
  const box = $("#dock");
  if (box.hidden) return;
  if (!DOCK) {
    box.innerHTML = `<p class="hint">looking around…</p>`;
    return;
  }
  if (!DOCK.length) {
    box.innerHTML = `<p class="hint">nothing found around this PC</p>`;
    return;
  }
  box.innerHTML = DOCK.map(
    (
      grp,
      gi,
    ) => `<div class="grp"><div class="gh">${esc(grp.title)} <small>${grp.items.filter((e) => e.device.online).length}/${grp.items.length}</small></div>
    <div class="chips">${grp.items
      .map(
        (
          e,
          i,
        ) => `<button class="chip${e.device.online ? " on" : ""}${SEL && SEL.path === grp.path + "/" + e.name ? " sel" : ""}" data-g="${gi}" data-i="${i}"
      title="${esc(e.name + (e.device.address ? " · " + e.device.address : "") + (e.device.online ? "" : " · offline"))}">${iconSvg((DEVICE_KIND[e.device.kind] || ["lan"])[0])}<span>${esc(e.name)}</span>${e.dir ? `<em title="has files: opens on the map">▸</em>` : ""}</button>`,
      )
      .join("")}</div></div>`,
  ).join("");
  box.querySelectorAll(".chip").forEach(
    (b) =>
      (b.onclick = () => {
        const grp = DOCK[+b.dataset.g],
          e = grp.items[+b.dataset.i],
          path = grp.path + "/" + e.name;
        SEL = (MAP && MAP.nodeOf(path)) || {
          path,
          name: e.name,
          dir: !!e.dir,
          info: e,
          children: null,
        };
        if (MAP && (e.dir || MAP.isDevice(path))) MAP.select(path); // a server's files, or the device's icon, on the map
        renderSelPanel();
        renderDock();
      }),
  );
}
function setupDock() {
  const box = $("#dock"),
    btn = $("#dock-toggle");
  const show = (on) => {
    box.hidden = !on;
    btn.classList.toggle("on", on);
    localStorage.setItem("glance-dock", on ? "1" : "0");
    if (on) renderDock();
  };
  btn.onclick = () => show(box.hidden);
  show(localStorage.getItem("glance-dock") === "1"); // (closed at first: the devices are on the map too)
  loadDock();
  setInterval(loadDock, 30000); // devices come and go (phones, Bluetooth, USB)
}

// owner/name (lower case) of a GitHub URL, the key of an agent's repo access
const repoFull = (url) => {
  const m = /github\.com[:/]+([\w.-]+)\/([\w.-]+?)(\.git)?\/?$/i.exec(
    url || "",
  );
  return m ? (m[1] + "/" + m[2]).toLowerCase() : null;
};

// where a GitHub repo is cloned and referenced: listed in its panel and drawn as lines on the map
const PLACES = new Map(); // repo -> {t, d}: the panel is redrawn every 2 s, the answer is reused for 30 s
async function showRepoPlaces(box, n) {
  const holder = document.createElement("div");
  holder.className = "places";
  holder.innerHTML = `<p class="hint">looking for clones…</p>`;
  box.querySelector(".btns").before(holder);
  let hit = PLACES.get(n.name),
    d;
  if (hit && Date.now() - hit.t < 30000 && !hit.d.indexing) d = hit.d;
  else {
    try {
      d = await (
        await fetch("/api/where?repo=" + encodeURIComponent(n.name))
      ).json();
    } catch (e) {
      d = { places: [] };
    }
    PLACES.set(n.name, { t: Date.now(), d });
  }
  if (SEL !== n || !holder.isConnected) return;
  const places = d.places || [];
  const clones = places.filter((p) => p.kind === "clone"),
    refs = places.filter((p) => p.kind === "reference");
  const row = (p) =>
    `<li><a href="#" data-go="${esc(p.path)}" title="${esc(p.path)}">${esc(p.path.replace(/^\/home\/[^/]+/, "~"))}</a>${p.how ? ` <small>${esc(p.how)}</small>` : ""}</li>`;
  holder.innerHTML =
    d.indexing && !places.length
      ? `<p class="hint">indexing this PC for clones… (about 15 s)</p>`
      : `<div class="ph">cloned at</div>${clones.length ? `<ul>${clones.map(row).join("")}</ul>` : `<p class="hint">not cloned on this PC</p>`}
       ${refs.length ? `<div class="ph">referenced in</div><ul>${refs.map(row).join("")}</ul>` : ""}`;
  holder.querySelectorAll("[data-go]").forEach(
    (a) =>
      (a.onclick = (e) => {
        e.preventDefault();
        MAP.zoomTo(a.dataset.go);
      }),
  );
  MAP.setLinks(
    places.map((p) => ({
      from: n.path,
      to: p.path,
      colour: p.kind === "clone" ? "#a6e3a1" : "#f9e2af",
      icon: p.kind === "clone" ? "folder" : "write",
      dashed: p.kind !== "clone",
    })),
  );
  if (d.indexing && !places.length)
    setTimeout(() => {
      if (SEL === n) {
        PLACES.delete(n.name);
        renderSelPanel();
      }
    }, 5000);
}

// code references (glance/refs.py): a file's imports (it uses) and importers (used by) as arrows on the map and
// names in the panel; a folder's references between its files as faint arrows
const CODE_EXT =
  /\.(nix|lua|py|m?js|cjs|jsx|tsx?|c|h|cc|cpp|hpp|sh|bash|html?)$/i;
const REFS = new Map(); // path -> {t, d}: the panel is redrawn every 2 s, the answer is reused for 10 s
async function showRefs(box, n) {
  if (!n.dir && !CODE_EXT.test(n.name)) {
    if (MAP) MAP.setRefs([]);
    return;
  }
  let hit = REFS.get(n.path),
    d;
  if (hit && Date.now() - hit.t < 10000) d = hit.d;
  else {
    try {
      const r = await fetch("/api/refs?path=" + encodeURIComponent(n.path));
      d = r.ok ? await r.json() : null;
    } catch (e) {
      d = null;
    }
    REFS.set(n.path, { t: Date.now(), d });
    if (REFS.size > 50) REFS.delete(REFS.keys().next().value);
  }
  if (SEL !== n || !box.isConnected || !d) return;
  const edges = d.edges || [],
    base = (p) => p.split("/").pop();
  let html = "";
  if (n.dir) {
    const pre = n.path + "/",
      here = edges.filter((e) => e[0].startsWith(pre) && e[1].startsWith(pre));
    MAP.setRefs(
      here.slice(0, 600).map((e) => ({ from: e[0], to: e[1], dir: "all" })),
    );
    html = here.length
      ? `<small>${here.length} reference${here.length > 1 ? "s" : ""} between the code files here (arrows: who uses whom)</small>`
      : d.note
        ? `<small>${esc(d.note)} to see which file uses which</small>`
        : "";
  } else {
    const out = edges.filter((e) => e[0] === n.path),
      inn = edges.filter((e) => e[1] === n.path);
    if (MAP)
      MAP.setRefs(
        out
          .map((e) => ({ from: e[0], to: e[1], dir: "out" }))
          .concat(inn.map((e) => ({ from: e[0], to: e[1], dir: "in" }))),
      );
    const list = (es, i) =>
      es
        .map(
          (e) =>
            `<a href="#" data-ref="${esc(e[i])}" title="${esc(e[i])}">${esc(base(e[i]))}</a>`,
        )
        .join(", ");
    html =
      (out.length
        ? `<div><span class="ru">uses</span> ${list(out, 1)}</div>`
        : "") +
        (inn.length
          ? `<div><span class="rb">used by</span> ${list(inn, 0)}</div>`
          : "") ||
      `<small>no references to or from other files in ${esc(base(d.root))}</small>`;
  }
  let holder = box.querySelector(".refs");
  if (!holder) {
    holder = document.createElement("div");
    holder.className = "refs";
    box.querySelector(".meta").after(holder);
  }
  holder.innerHTML = html;
  holder.querySelectorAll("[data-ref]").forEach(
    (a) =>
      (a.onclick = (e) => {
        e.preventDefault();
        MAP.select(a.dataset.ref);
      }),
  );
}

let accessPending = null;
let accessError = null;

function renderSelPanel(msg) {
  if (
    MAP &&
    !(SEL && SEL.info && SEL.info.device && SEL.info.device.kind === "repo")
  )
    MAP.setLinks([]);
  const box = $("#selpanel");
  if (!SEL || SEL.path[0] === "@") {
    if (MAP) MAP.setRefs([]);
  }
  if (!SEL) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  if (SEL.path[0] === "@") return renderWorldPanel(box, SEL);
  const n = SEL,
    s = current(),
    info = n.info || {};
  const draft = signalDraft(box, n);
  const what = n.dir
    ? [
        info.used != null
          ? (info.measuring ? "≈ " : "") +
            fmtSize(info.used) +
            (info.measuring ? " (measuring)" : " on disk")
          : "",
        info.n != null ? info.n + (info.n >= 1000 ? "+" : "") + " entries" : "",
      ]
        .filter(Boolean)
        .join(" · ") || "folder"
    : info.link
      ? "link"
      : fmtSize(info.size || 0) +
        (info.used != null && Math.abs(info.used - (info.size || 0)) > 8192
          ? " (" + fmtSize(info.used) + " on disk)"
          : "");
  let accessHtml = "";
  if (!s)
    accessHtml = `<p class="hint">Select an agent (in the agents list) to set what it may use.</p>`;
  else if (s.closed) accessHtml = `<p class="hint">This agent was deleted.</p>`;
  else if (info.protected)
    accessHtml = `<p class="hint">Protected (keys and secrets): never given to agents.</p>`;
  else {
    const a = accessOf(n.path, s.grants, colourOf(s));
    const eff =
      a.mode === "rw"
        ? "rw"
        : a.mode === "ro" || a.mode === "sys"
          ? "ro"
          : "none";
    const from =
      a.grant && a.grant !== n.path
        ? `<small>inherited from ${esc(a.grant)}</small>`
        : a.mode === "sys"
          ? `<small>system runtime: every agent can read it</small>`
          : "";
    const busy =
      accessPending &&
      accessPending.session === s.id &&
      accessPending.path === n.path;
    const wait = accessPending && !busy;
    const name = accessPending
      ? accessPending.path.split("/").pop() || accessPending.path
      : "";
    const btn = (m, label) =>
      `<button data-m="${m}" class="${eff === m ? "on" : ""}${busy && accessPending.mode === m ? " wait" : ""}"${accessPending ? " disabled" : ""}>${label}</button>`;
    const note = busy
      ? `<small class="waitmsg">checking the folder…</small>`
      : wait
        ? `<small class="waitmsg">still checking ${esc(name)}…</small>`
        : from;
    accessHtml = `<div class="acc" style="--c:${colourOf(s)}"><span class="who"><span class="sw"></span>${esc(s.title || s.id)}</span>
      <div class="seg">${btn("none", "No access")}${btn("ro", "Read")}${btn("rw", "Read + write")}</div>${note}</div>`;
    if (!n.dir && info.exec) {
      // a program: may this agent run it?
      const rules = s.command_rules || {},
        def = rules.default || "allow",
        own = (rules.programs || {})[n.name];
      const eff = own || def;
      const rb = (m, label) =>
        `<button data-run="${m}" class="${eff === m ? "on" : ""}">${label}</button>`;
      const db = (m, label) =>
        `<button data-rundef="${m}" class="${def === m ? "on" : ""}">${label}</button>`;
      accessHtml += `<div class="acc run" style="--c:${colourOf(s)}"><span class="who">${iconSvg("run", "k-run")} run <code>${esc(n.name)}</code></span>
        <div class="seg">${rb("allow", "Allowed")}${rb("ask", "Ask first")}${rb("deny", "Never")}</div>
        ${own ? `<small>set for ${esc(n.name)} · <a href="#" data-runreset>use the default</a></small>` : `<small>the default for programs not set</small>`}
        <div class="seg small"><span>other programs:</span>${db("allow", "run")}${db("ask", "ask first")}${db("deny", "never")}</div></div>`;
    }
  }
  const err =
    msg ||
    (s &&
    accessError &&
    accessError.session === s.id &&
    accessError.path === n.path
      ? accessError.error
      : "");
  box.innerHTML = `<div class="hd">${iconSvg(n.dir ? "folder" : "write", n.dir ? "k-download" : "k-explore")}<code title="${esc(n.path)}">${esc(n.path)}</code><button class="x" title="close">✕</button></div>
    <div class="meta">${esc(what)}${info.net ? " · network mount" : ""}${info.virtual ? " · system (virtual)" : ""}</div>
    ${accessHtml}${info.protected || info.more ? "" : signalsHtml(n)}${err ? `<p class="err">${esc(err)}</p>` : ""}
    <div class="btns">${n.path !== "/" ? `<button data-up title="select the folder this is in">Parent</button>` : ""}<button data-zoom>Zoom in</button>${S.events.length ? `<button data-act>Activity</button>` : ""}</div>
    ${
      info.protected
        ? ""
        : `<div class="btns files">${n.dir ? `<button data-new="touch">New file</button><button data-new="mkdir">New folder</button>` : ""}<button class="danger" data-trash>Move to trash</button></div>
    <form class="newname" hidden><input placeholder="name" autocomplete="off"><button class="yes">Create</button></form>`
    }`;
  box.querySelector(".x").onclick = () => {
    SEL = null;
    renderSelPanel();
  };
  const up = box.querySelector("[data-up]");
  if (up)
    up.onclick = () =>
      MAP.select(n.path.slice(0, n.path.lastIndexOf("/")) || "/");
  box.querySelector("[data-zoom]").onclick = () =>
    MAP.zoomTo(
      n.dir ? n.path : n.path.slice(0, n.path.lastIndexOf("/")) || "/",
    );
  const act = box.querySelector("[data-act]");
  if (act) act.onclick = () => openFile(n.path);
  box
    .querySelectorAll("[data-m]")
    .forEach((b) => (b.onclick = () => setAccess(n.path, b.dataset.m)));
  if (info.protected || info.more) MAP.setRefs([]);
  else showRefs(box, n);
  wireSignals(box, n, draft);
  box
    .querySelectorAll("[data-run]")
    .forEach(
      (b) =>
        (b.onclick = () => setRun({ program: n.name, mode: b.dataset.run })),
    );
  box
    .querySelectorAll("[data-rundef]")
    .forEach((b) => (b.onclick = () => setRun({ default: b.dataset.rundef })));
  const rr = box.querySelector("[data-runreset]");
  if (rr)
    rr.onclick = (e) => {
      e.preventDefault();
      setRun({ program: n.name, mode: "inherit" });
    };
  // files: new file / new folder in this folder, move to trash (restorable from the file manager's Trash)
  const form = box.querySelector(".newname");
  box.querySelectorAll("[data-new]").forEach(
    (b) =>
      (b.onclick = () => {
        form.hidden = false;
        form.dataset.op = b.dataset.new;
        form.querySelector("input").placeholder =
          b.dataset.new === "mkdir" ? "folder name" : "file name";
        form.querySelector("input").focus();
      }),
  );
  if (form)
    form.onsubmit = async (e) => {
      e.preventDefault();
      const name = form.querySelector("input").value.trim();
      if (!name) return;
      const r = await post("/api/fsop", {
        op: form.dataset.op,
        path: n.path,
        name,
      });
      if (!r.ok) {
        renderSelPanel(r.data.error || "could not create it");
        return;
      }
      MAP.reloadPath(n.path);
      setTimeout(() => MAP.select(r.data.path), 300);
    };
  const tr = box.querySelector("[data-trash]");
  if (tr)
    tr.onclick = async () => {
      if (!tr.classList.contains("sure")) {
        tr.classList.add("sure");
        tr.textContent = "Really move to trash?";
        return;
      }
      const r = await post("/api/fsop", { op: "trash", path: n.path });
      if (!r.ok) {
        renderSelPanel(r.data.error || "could not move it to the trash");
        return;
      }
      const parent = n.path.slice(0, n.path.lastIndexOf("/")) || "/";
      MAP.reloadPath(parent);
      SEL = null;
      renderSelPanel();
      flash(
        "Moved to the trash: " +
          n.path +
          " (restore it from your file manager's Trash)",
      );
    };
}

function flash(text) {
  const f = $("#flash");
  f.textContent = text;
  f.hidden = false;
  clearTimeout(flash.t);
  flash.t = setTimeout(() => {
    f.hidden = true;
  }, 6000);
}

// ---------- signals (like Godot's): what this emits, and which agents are connected to it ----------
// Files, folders and devices emit signals (glance/triggers.py); an agent connected to one gets its task when it is
// emitted. The panel lists each signal with its connections (any agent, in its colour) and connects a new one.
const SIGNALS = {
  file: { changed: "its content changes", deleted: "it is deleted" },
  folder: {
    changed: "anything in it changes",
    file_added: "a file appears in it",
    file_removed: "a file goes from it",
  },
  device: { online: "it comes online", offline: "it goes offline" },
};
const kindOfNode = (n) =>
  n.path[0] === "@" ? "device" : n.dir ? "folder" : "file";
function signalsHtml(n) {
  const kind = kindOfNode(n),
    sigs = SIGNALS[kind],
    agents = OV.filter((s) => !s.closed);
  const conns = (sig) =>
    agents.flatMap((s) =>
      (s.triggers || [])
        .filter((t) => t.path === n.path && (t.signal || "changed") === sig)
        .map((t) => ({ s, t })),
    );
  const pick =
    current() && !current().closed ? current().id : (agents[0] || {}).id;
  return `<div class="acc sig"><span class="who">${iconSvg("trigger", "k-run")} signals</span>
    ${Object.entries(sigs)
      .map(
        ([
          sig,
          when,
        ]) => `<div class="sg"><code title="emitted when ${esc(when)}">${sig}</code><small>${esc(when)}</small>
      ${conns(sig)
        .map(
          ({
            s,
            t,
          }) => `<div class="trow${t.on ? "" : " off"}" data-sid="${esc(s.id)}" data-tid="${esc(t.id)}"><i style="--c:${colourOf(s)}"></i>
        <span title="${esc(t.text)}">${esc(s.title || s.id)}: ${esc(t.text)}</span>
        <button class="mini" data-ton>${t.on ? "on" : "off"}</button><button class="mini" data-tdel title="disconnect">✕</button></div>`,
        )
        .join("")}</div>`,
      )
      .join("")}
    ${
      agents.length
        ? `<form class="sigadd"><div class="row"><select name="sig">${Object.keys(
            sigs,
          )
            .map((k) => `<option>${k}</option>`)
            .join("")}</select>→
      <select name="agent">${agents.map((s) => `<option value="${esc(s.id)}"${s.id === pick ? " selected" : ""}>${esc(s.title || s.id)}</option>`).join("")}</select></div>
      <div class="row"><input name="text" placeholder="task when it is emitted (e.g. update the docs)" autocomplete="off"><button>Connect</button></div></form>`
        : `<small>make an agent first, then connect it here</small>`
    }</div>`;
}
// what was being typed into the connect form survives the panel's redraws (every 2 s)
function signalDraft(box, n) {
  const f = box.querySelector(".sigadd");
  if (!f || box.dataset.path !== n.path) return null;
  return {
    sig: f.sig.value,
    agent: f.agent.value,
    text: f.text.value,
    focus: document.activeElement === f.text,
  };
}
function wireSignals(box, n, draft) {
  box.dataset.path = n.path;
  const f = box.querySelector(".sigadd");
  if (f && draft) {
    if ([...f.sig.options].some((o) => o.value === draft.sig))
      f.sig.value = draft.sig;
    if ([...f.agent.options].some((o) => o.value === draft.agent))
      f.agent.value = draft.agent;
    f.text.value = draft.text;
    if (draft.focus) f.text.focus();
  }
  if (f)
    f.onsubmit = async (e) => {
      e.preventDefault();
      const text = f.text.value.trim();
      if (!text) {
        f.text.focus();
        return;
      }
      if (
        await setTriggersFor(f.agent.value, (ts) =>
          ts.concat([{ path: n.path, signal: f.sig.value, text, on: true }]),
        )
      )
        f.text.value = "";
      renderSelPanel();
    };
  box.querySelectorAll(".sig .trow").forEach((row) => {
    const sid = row.dataset.sid,
      id = row.dataset.tid;
    row.querySelector("[data-ton]").onclick = async () => {
      await setTriggersFor(sid, (ts) =>
        ts.map((t) => (t.id === id ? Object.assign({}, t, { on: !t.on }) : t)),
      );
      renderSelPanel();
    };
    row.querySelector("[data-tdel]").onclick = async () => {
      await setTriggersFor(sid, (ts) => ts.filter((t) => t.id !== id));
      renderSelPanel();
    };
  });
}
// one agent's connections, changed as a whole (the server checks each: an emitter it may read, a signal, a task)
async function setTriggersFor(sid, change) {
  const s = OV.find((x) => x.id === sid);
  if (!s) return false;
  const list = change(
    (s.triggers || []).map((t) => ({
      id: t.id,
      path: t.path,
      signal: t.signal,
      text: t.text,
      on: t.on,
    })),
  );
  const r = await post("/api/triggers", { session: sid, triggers: list });
  if (!r.ok) {
    flash(r.data.error || "could not change the connections");
    return false;
  }
  s.triggers = r.data.triggers;
  MAP.redraw();
  refreshSoon();
  return true;
}

// which programs the selected agent may run (applies to its next command)
async function setRun(change) {
  const s = current();
  if (!s) return;
  const r = await post(
    "/api/commands",
    Object.assign({ session: s.id }, change),
  );
  if (!r.ok) {
    renderSelPanel(r.data.error || "could not change it");
    return;
  }
  s.command_rules = r.data.commands;
  renderSelPanel();
  MAP.redraw();
  refreshSoon();
}

async function setAccess(path, mode) {
  const s = current();
  if (!s || accessPending) return;
  accessPending = { session: s.id, path, mode };
  accessError = null;
  renderSelPanel();
  const others = s.grants.filter((g) => g.path !== path);
  const inherited = accessOf(path, others, "");
  const eff =
    inherited.mode === "rw" ? "rw" : inherited.mode === "ro" ? "ro" : "none";
  const grants = mode === eff ? others : others.concat([{ path, mode }]); // only what differs from the folder above
  const r = await post("/api/grants", { session: s.id, grants });
  accessPending = null;
  if (!r.ok) {
    const err = r.data.error || "could not change access";
    const same = current() && current().id === s.id && SEL && SEL.path === path;
    if (same) {
      accessError = { session: s.id, path, error: err };
      renderSelPanel();
    } else {
      flash(path + ": " + err);
      renderSelPanel();
    }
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
  const X = 26;
  const GAP = 56;
  const LANE = 34;
  el("text", { class: "title", x: 14, y: 22 }, svg).textContent = "PLAN";
  const wrapped = S.plan.map((s) => {
    const lines = [""];
    const words = String(s.text || "")
      .split(/\s+/)
      .flatMap((w) => w.match(/.{1,26}/g) || []);
    for (const w of words) {
      const last = lines[lines.length - 1];
      const next = (last + " " + w).trim();
      if (next.length > 26 && last) lines.push(w);
      else lines[lines.length - 1] = next;
    }
    return lines.slice(0, 3);
  });
  const byStation = new Map();
  for (const b of S.branches) {
    let list = byStation.get(b.station);
    if (!list) {
      list = [];
      byStation.set(b.station, list);
    }
    list.push(b);
  }
  const ys = [];
  const lanes = [];
  let y = 50;
  S.plan.forEach((s, i) => {
    ys.push(y);
    lanes.push(y + 16 + 15 * wrapped[i].length);
    const branchCount = byStation.has(i) ? byStation.get(i).length : 0;
    y += GAP + 15 * (wrapped[i].length - 1) + branchCount * LANE;
  });
  S.plan.forEach((s, i) => {
    if (i + 1 < S.plan.length)
      el(
        "path",
        {
          class: "line" + (s.state === "done" ? " done" : ""),
          d: `M${X} ${ys[i]}V${ys[i + 1]}`,
        },
        svg,
      );
  });
  S.plan.forEach((s, i) => {
    let k = 0;
    const stationBranches = byStation.get(i) || [];
    for (const b of stationBranches) {
      const by = lanes[i] + k * LANE;
      k++;
      const col = agentColour(b.agent);
      const shown = b.events.slice(-8);
      const endX = 68 + shown.length * 20;
      let d = `M${X} ${ys[i] + 9}C${X} ${by}, ${X + 8} ${by}, ${X + 24} ${by}H${endX}`;
      if (b.ended && i + 1 < S.plan.length)
        d += `C${endX + 18} ${by}, ${X + 30} ${ys[i + 1] - 4}, ${X + 6} ${ys[i + 1] - 6}`;
      el("path", { class: "branch", d, stroke: col }, svg);
      el(
        "circle",
        {
          cx: X + 30,
          cy: by,
          r: 12,
          fill: "var(--panel)",
          stroke: col,
          "stroke-width": 2,
        },
        svg,
      );
      const kind = el(
        "use",
        {
          href: "#i-" + b.ev.kind,
          x: X + 21,
          y: by - 9,
          width: 18,
          height: 18,
          class: "k-" + b.ev.kind,
        },
        svg,
      );
      kind.style.cursor = "pointer";
      kind.addEventListener("click", () => openEvent(b.ev));
      shown.forEach((e, j) => {
        el(
          "rect",
          {
            x: 66 + j * 20,
            y: by - 9,
            width: 18,
            height: 18,
            rx: 4,
            fill: "var(--panel)",
          },
          svg,
        );
        const u = el(
          "use",
          {
            href: "#i-" + e.icon,
            x: 67 + j * 20,
            y: by - 8,
            width: 16,
            height: 16,
            class: "k-" + kindOf(e),
          },
          svg,
        );
        u.style.cursor = "pointer";
        u.addEventListener("click", () => openEvent(e));
      });
      if (b.ended) el("circle", { cx: endX + 2, cy: by, r: 4, fill: col }, svg);
    }
  });
  S.plan.forEach((s, i) => {
    const c = el(
      "circle",
      { class: "st " + (s.state || "todo"), cx: X, cy: ys[i], r: 9 },
      svg,
    );
    c.addEventListener("click", () => S.planEv && openEvent(S.planEv));
    const t = el(
      "text",
      { x: X + 20, y: ys[i] + 4.5, class: s.state || "todo" },
      svg,
    );
    wrapped[i].forEach((l, j) => {
      const sp = el("tspan", { x: X + 20, dy: j ? 15 : 0 }, t);
      sp.textContent = l;
    });
  });
  svg.setAttribute("height", Math.max(y, 60));
}

// ---------- command / test tiles ----------
const shortCmd = (c) => String(c || "").replace(/^\s*cd\s+\S+\s*(&&|;)\s*/, "");
function renderTiles() {
  const box = $("#tiles");
  const t = now();
  let added = false;
  for (const ev of S.tiles) {
    let d = S.ctileEls.get(ev.id);
    if (!d) {
      d = document.createElement("div");
      d.className = "ctile";
      d.addEventListener("click", () => {
        const drawer = $("#drawer");
        if (!drawer.hidden && S.sel === ev) {
          drawer.hidden = true;
          document.body.classList.remove("drawer-open");
          S.sel = null;
          schedule();
        } else {
          openEvent(ev);
        }
      });
      box.appendChild(d);
      S.ctileEls.set(ev.id, d);
      added = true;
    }
    const end = ev.end,
      running = !end;
    const secs = Math.round((end ? end.ts : t) - ev.ts);
    const waiting = running && secs >= 3 && !BOOT;
    const icon = waiting ? "wait-command" : ev.icon;
    const data = (end && end.data) || {};
    let dots = "";
    if (data.passed != null || data.failed != null) {
      const p = data.passed || 0,
        f = data.failed || 0,
        scale = Math.max(1, Math.ceil((p + f) / 40));
      dots = `<div class="dots" title="${p} passed, ${f} failed">${"<i></i>".repeat(Math.ceil(p / scale))}${'<i class="f"></i>'.repeat(Math.ceil(f / scale))}</div>`;
    }
    const sub =
      ev.agent && ev.agent !== "main"
        ? `<span class="sub" style="background:${agentColour(ev.agent)}"></span>`
        : "";
    const html = `<div class="row">${iconSvg(icon, "k-" + (waiting ? "wait-command" : ev.kind))}${sub}<span class="el">${running ? (waiting ? secs + "s" : "") : secs >= 1 ? secs + "s" : ""}</span></div><div class="t">${esc(shortCmd(ev.target))}</div>${dots}`;
    if (d._html !== html) {
      d.innerHTML = html;
      d._html = html;
    }
    d.classList.toggle("running", running);
    d.classList.toggle("ok", !!end && end.exit === 0);
    d.classList.toggle("fail", !!end && end.exit != null && end.exit !== 0);
    d.title = `${NAMES[ev.kind] || ev.kind}: ${ev.target || ""}`;
  }
  if (added) box.scrollLeft = box.scrollWidth;
}

// ---------- status + attention ----------
function openOf(kind) {
  const out = [];
  for (const e of S.events)
    if (e.phase === "start" && !e.end && e.kind === kind) out.push(e);
  return out;
}

function isMobileDock() {
  return window.matchMedia("(max-width: 760px)").matches;
}
function setDockView(view) {
  dockView = view === "file" ? "file" : "chat";
  const chat = $("#chat-view"),
    file = $("#file-view"),
    slot = $("#chat-input-slot"),
    back = $("#dock-back"),
    title = $("#dock-title");
  if (chat) chat.hidden = dockView !== "chat";
  if (file) file.hidden = dockView !== "file";
  if (slot) slot.hidden = dockView !== "chat";
  if (back) back.hidden = dockView !== "file";
  if (title && dockView === "chat") {
    const s = current();
    title.textContent = s ? s.title || "Chat" : "Chat";
  }
  if (title && dockView === "file") title.textContent = dockFileName || "File";
}
function openDock(view) {
  dockOpen = true;
  document.body.classList.add("dock-open");
  const dock = $("#chat-dock"),
    reopen = $("#chat-reopen");
  if (dock) dock.hidden = !isMobileDock();
  if (reopen) reopen.hidden = true;
  setDockView(view || "chat");
  renderChat(true);
}
function closeDock() {
  dockOpen = false;
  document.body.classList.remove("dock-open");
  const dock = $("#chat-dock"),
    reopen = $("#chat-reopen");
  if (dock) dock.hidden = true;
  if (reopen) reopen.hidden = !(isMobileDock() && sessionId);
}
function syncDock() {
  const dock = $("#chat-dock"),
    reopen = $("#chat-reopen");
  if (!dock) return;
  if (!isMobileDock()) {
    dock.hidden = true;
    if (reopen) reopen.hidden = true;
    return;
  }
  dock.hidden = !(dockOpen && sessionId);
  if (reopen) reopen.hidden = !(sessionId && !dockOpen);
}
function appendChatBubble(log, ev, s) {
  const mine = ev.agent === "user";
  const wrap = document.createElement("div");
  wrap.className = "chat-msg " + (mine ? "user" : "agent");
  wrap.dataset.seq = String(ev.seq || 0);
  const who = document.createElement("div");
  who.className = "who";
  who.textContent = mine
    ? "You"
    : ev.agent && ev.agent !== "main"
      ? ev.agent
      : s.title || "Agent";
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.textContent = ev.detail || "";
  wrap.append(who, bubble);
  log.append(wrap);
}
function appendChatRow(log, ev) {
  const row = document.createElement("button");
  row.type = "button";
  row.className = "chat-row";
  row.dataset.seq = String(ev.seq || 0);
  const ic = document.createElement("span");
  ic.className = "k-" + (ev.icon || ev.kind);
  ic.innerHTML = iconSvg(ev.icon || ev.kind);
  const tx = document.createElement("span");
  tx.className = "chat-row-text";
  tx.textContent =
    (NAMES[ev.kind] || ev.kind) + (ev.target ? " · " + ev.target : "");
  row.append(ic, tx);
  row.onclick = () => openEvent(ev);
  log.append(row);
}
function renderChatRequests() {
  const box = $("#chat-requests");
  if (!box) return;
  const open = [...openOf("gate"), ...openOf("ask")].sort(
    (a, b) => a.seq - b.seq,
  );
  const key = sessionId + "/" + open.map((e) => e.id).join(",");
  if (key === chatReqKey) return;
  chatReqKey = key;
  box.innerHTML = "";
  for (const n of open) {
    const card = document.createElement("div");
    card.className = "chat-req";
    const h = requestHtml(n);
    card.innerHTML = `<div class="what">${h.what}</div><div class="btns">${h.btns}</div>`;
    box.append(card);
    wireRequest(card, sessionId, n);
  }
}
function renderChat(force) {
  const log = $("#chat-log");
  if (!log) return;
  const s = current();
  const empty = $("#chat-empty");
  if (empty) empty.hidden = !!s;
  if (!s) {
    log.innerHTML = "";
    chatRenderedSeq = 0;
    chatSessionId = null;
    chatReqKey = "";
    renderChatRequests();
    return;
  }
  if (chatSessionId !== sessionId || force) {
    log.innerHTML = "";
    chatRenderedSeq = 0;
    chatSessionId = sessionId;
    chatReqKey = "";
    chatStick = true;
    const first = S.events.find((e) => e.kind === "start");
    const prompt = first && first.data && first.data.prompt;
    if (prompt)
      appendChatBubble(log, { seq: 0, agent: "user", detail: prompt }, s);
  }
  for (const ev of S.events) {
    if (ev.seq <= chatRenderedSeq) continue;
    chatRenderedSeq = Math.max(chatRenderedSeq, ev.seq);
    if (ev.kind === "say" && ev.detail) appendChatBubble(log, ev, s);
    else if (
      ev.kind !== "start" &&
      ev.kind !== "gate" &&
      ev.kind !== "ask" &&
      ev.kind !== "wait-model" &&
      ev.kind !== "think" &&
      ev.kind !== "plan" &&
      ev.kind !== "tasks" &&
      (ev.phase === "start" || !ev.phase)
    )
      appendChatRow(log, ev);
  }
  renderChatRequests();
  const title = $("#dock-title"),
    dot = $("#dock-dot"),
    status = $("#dock-status");
  if (title && dockView === "chat") title.textContent = s.title || "Chat";
  if (dot) dot.style.background = colourOf(s);
  if (status) status.textContent = s.status || "";
  if (chatStick) log.scrollTop = log.scrollHeight;
}
function backFromFile() {
  if (fileEdit.dirty && !backArmed) {
    backArmed = true;
    const b = $("#dock-back");
    if (b) b.textContent = "Discard?";
    const st = $("#file-view .file-state");
    if (st) st.textContent = "Unsaved changes — tap Discard? to leave";
    backTimer = setTimeout(() => {
      backArmed = false;
      const b2 = $("#dock-back");
      if (b2) b2.textContent = "Back";
    }, 3000);
    return;
  }
  clearTimeout(backTimer);
  backArmed = false;
  const b = $("#dock-back");
  if (b) b.textContent = "Back";
  setDockView("chat");
}
function buildEditorInto(container, path, content) {
  fileEdit = { path, saved: content, dirty: false };
  container.innerHTML = "";
  const head = document.createElement("div");
  head.className = "file-head";
  const pth = document.createElement("span");
  pth.className = "file-path";
  pth.textContent = path;
  const state = document.createElement("span");
  state.className = "file-state";
  const save = document.createElement("button");
  save.type = "button";
  save.className = "file-save";
  save.textContent = "Save";
  save.disabled = true;
  head.append(pth, state, save);
  const wrap = document.createElement("div");
  wrap.className = "code-wrap";
  const gutter = document.createElement("div");
  gutter.className = "code-gutter";
  const ta = document.createElement("textarea");
  ta.className = "code-edit";
  ta.spellcheck = false;
  ta.wrap = "off";
  ta.value = content;
  const syncGutter = () => {
    const n = ta.value.split("\n").length;
    let s = "";
    for (let i = 1; i <= n; i++) s += i + (i < n ? "\n" : "");
    gutter.textContent = s;
  };
  ta.addEventListener("scroll", () => {
    gutter.scrollTop = ta.scrollTop;
  });
  ta.addEventListener("input", () => {
    fileEdit.dirty = ta.value !== fileEdit.saved;
    save.disabled = !fileEdit.dirty;
    state.textContent = fileEdit.dirty ? "Unsaved changes" : "";
    syncGutter();
  });
  save.onclick = async () => {
    save.disabled = true;
    state.textContent = "Saving…";
    const r = await post("/api/fsop", {
      op: "write",
      path,
      content: ta.value,
      root: projectRoot() || undefined,
    });
    if (r.ok) {
      fileEdit.saved = ta.value;
      fileEdit.dirty = false;
      state.textContent = "Saved";
      if (MAP) MAP.reloadPath(path.slice(0, path.lastIndexOf("/")) || "/");
    } else {
      state.textContent = r.data.error || "save failed";
      save.disabled = false;
    }
  };
  wrap.append(gutter, ta);
  container.append(head, wrap);
  syncGutter();
}
function renderFileError(container, path, err) {
  container.innerHTML = "";
  const msg = document.createElement("div");
  msg.className = "file-error";
  msg.textContent = err;
  container.append(msg);
  if (/\.(png|jpe?g|gif|webp|svg|bmp)$/i.test(path)) {
    const img = document.createElement("img");
    img.className = "file-thumb";
    img.alt = path;
    img.src = "/api/thumb?path=" + encodeURIComponent(path);
    container.append(img);
  }
}
async function openFileCode(path) {
  if (
    path === fileEdit.path &&
    !fileEdit.dirty &&
    document.querySelector(".code-edit")
  )
    return;
  const mobile = isMobileDock();
  const my = ++fileOpenSeq;
  dockFileName = path.split("/").filter(Boolean).pop() || path;
  backArmed = false;
  clearTimeout(backTimer);
  const backBtn = $("#dock-back");
  if (backBtn) backBtn.textContent = "Back";
  if (mobile) {
    openDock("file");
    const view = $("#file-view");
    if (view) view.innerHTML = `<div class="file-loading">Loading…</div>`;
  } else {
    showDrawer(
      iconSvg("explore", "k-explore"),
      path,
      `<div class="file-holder"><div class="file-loading">Loading…</div></div>`,
    );
  }
  let data = null,
    err = null;
  try {
    const root = projectRoot();
    const url =
      "/api/file?path=" +
      encodeURIComponent(path) +
      (root ? "&root=" + encodeURIComponent(root) : "");
    const r = await fetch(url);
    data = await r.json().catch(() => ({}));
    if (!r.ok) err = data.error || "could not open (" + r.status + ")";
  } catch (e) {
    err = String(e);
  }
  if (my !== fileOpenSeq) return;
  if (mobile) {
    const view = $("#file-view");
    if (!view) return;
    if (err) renderFileError(view, path, err);
    else buildEditorInto(view, path, data.content || "");
  } else {
    const holder = $("#drawer .file-holder");
    if (!holder) return;
    if (err) renderFileError(holder, path, err);
    else buildEditorInto(holder, path, data.content || "");
  }
}
function setupDockUi() {
  const sayForm = $("#sayform");
  if (!sayForm || !sayForm.parentNode) return;
  const homeParent = sayForm.parentNode,
    homeNext = sayForm.nextSibling;
  const place = () => {
    const slot = $("#chat-input-slot");
    if (isMobileDock() && slot && sayForm.parentNode !== slot)
      slot.appendChild(sayForm);
    else if (!isMobileDock() && sayForm.parentNode !== homeParent)
      homeParent.insertBefore(sayForm, homeNext);
    syncDock();
  };
  const mq = window.matchMedia("(max-width: 760px)");
  if (mq.addEventListener) mq.addEventListener("change", place);
  else if (mq.addListener) mq.addListener(place);
  place();
  const log = $("#chat-log");
  if (log)
    log.addEventListener("scroll", () => {
      chatStick = log.scrollHeight - log.scrollTop - log.clientHeight < 48;
    });
  const byId = (id) => document.getElementById(id);
  const close = byId("dock-close");
  if (close) close.onclick = () => closeDock();
  const reopen = byId("chat-reopen");
  if (reopen) reopen.onclick = () => openDock("chat");
  const back = byId("dock-back");
  if (back) back.onclick = () => backFromFile();
  const stop = byId("dock-stop");
  if (stop) stop.onclick = () => post("/api/stop", { session: sessionId });
  const act = byId("dock-activity");
  if (act) act.onclick = () => document.body.classList.toggle("tiles-open");
  const det = byId("dock-details");
  if (det)
    det.onclick = () => {
      document.body.classList.remove("agent-sheet-closed");
      renderAgentPanel(false);
    };
}

function renderControls() {
  const s = current();
  const busy = !!(s && (s.status === "working" || s.status === "waiting"));
  $("#sayform").hidden = !s || s.closed;
  $("#stop").hidden = !s || s.closed || !busy;
  const dockStop = $("#dock-stop");
  if (dockStop) dockStop.hidden = !busy || !s || s.closed;
  const say = $("#say"),
    astask = $("#astask");
  if (say) say.disabled = busy;
  if (astask) astask.disabled = busy;
  $("#say").placeholder = busy
    ? "agent is working — Stop to interrupt"
    : s && !s.grants.length
      ? "give it access on the map first, then tell it what to do…"
      : "tell the agent…";
  const hint = $("#map-start");
  const fresh = s && !s.closed && !s.grants.length && s.status !== "working";
  hint.hidden = !fresh;
  if (fresh)
    hint.innerHTML = `<b style="color:${colourOf(s)}">${esc(s.title)}</b> has no access yet. Click files and folders on the map and choose
    <em>Read</em> or <em>Read + write</em>. Then give it tasks on the right, or type to it in the box at the top.`;
}

function renderStatus() {
  const t = now();
  let icon = "start";
  let cls = "start";
  let text = "";
  const s = current();
  const held = !s || s.status === "waiting";
  const waitModels = openOf("wait-model");
  const paused = waitModels.find((e) => e.data && e.data.until);
  const gates = held ? openOf("gate") : [];
  const asks = held && !gates.length ? openOf("ask") : [];
  let tool = null;
  for (let i = S.events.length - 1; i >= 0; i--) {
    const e = S.events[i];
    if (
      e.phase === "start" &&
      !e.end &&
      e.kind !== "gate" &&
      e.kind !== "ask" &&
      e.kind !== "wait-model" &&
      e.kind !== "review" &&
      e.kind !== "delegate"
    ) {
      tool = e;
      break;
    }
  }
  if (held && gates.length) {
    icon = "gate";
    cls = "gate";
    text = "waiting for you";
  } else if (held && asks.length) {
    icon = "wait-user";
    cls = "wait-user";
    text = "waiting for you";
  } else if (paused) {
    icon = "wait-host";
    cls = "wait-model";
    text = paused.detail;
  } else if (waitModels.length) {
    icon = "wait-model";
    cls = "wait-model";
  } else if (tool) {
    const secs = Math.round(t - tool.ts);
    if (secs >= 3 && !BOOT) {
      icon = "wait-command";
      cls = "wait-command";
      text = secs + "s";
    } else {
      icon = tool.icon;
      cls = tool.kind;
    }
  } else if (S.done) {
    icon = "done";
    cls = "done";
  } else if (S.events.length) {
    const e = S.events[S.events.length - 1];
    icon = e.icon;
    cls = kindOf(e);
  }
  const st = $("#status");
  st.className = "k-" + cls;
  st.title = NAMES[icon] || icon;
  st.innerHTML = iconSvg(icon) + `<span>${esc(text)}</span>`;
  const m = S.meta;
  $("#who").textContent = [m.title, modelIdent(m)]
    .filter(Boolean)
    .join("  ·  ");
}

function renderAttention() {
  const box = $("#attention");
  const gates = openOf("gate");
  const asks = openOf("ask");
  const gate = gates[0];
  const ask = asks[0];
  const err = S.error && !S.dismissed.has(S.error.seq) ? S.error : null;
  const loop = S.loop && !S.dismissed.has(S.loop.seq) ? S.loop : null;
  const a = gate || ask || loop || err;
  document.body.classList.remove(
    "att-gate",
    "att-ask",
    "att-error",
    "att-loop",
  );
  if (!a) {
    box.hidden = true;
    box._key = null;
    return;
  }
  document.body.classList.add("att-" + a.kind);
  if (
    (a === gate || a === ask) &&
    isMobileDock() &&
    dockOpen &&
    dockView === "chat" &&
    sessionId
  ) {
    box.hidden = true;
    box._key = null;
    return;
  }
  const asked = a === gate || a === ask;
  const more = asked ? gates.length + asks.length - 1 : 0;
  const key = sessionId + "/" + a.seq + "/" + more;
  box.hidden = false;
  if (box._key === key) return;
  box._key = key;
  box.className = "k-" + kindOf(a);
  const typed = asked && box._id === a.id && box.querySelector(".btns input"); // only the count changed: keep a half-typed answer
  const draft = typed ? typed.value : "",
    focused = typed && document.activeElement === typed;
  box._id = a.id;
  const { what, btns } = asked
    ? requestHtml(a)
    : {
        what: `<b>${esc(a.detail || NAMES[a.kind])}</b>`,
        btns: `<button data-show>show</button><button data-dismiss>dismiss</button>`,
      };
  box.innerHTML =
    iconSvg(a.icon) +
    `<div class="what">${what}${more ? `<span class="why">and ${more} more after this</span>` : ""}</div><div class="btns">${btns}</div>`;
  if (asked) wireRequest(box, sessionId, a);
  if (draft) box.querySelector(".btns input").value = draft;
  if (focused) box.querySelector(".btns input").focus();
  const show = box.querySelector("[data-show]");
  if (show)
    show.onclick = () => {
      const ref = a.data && a.data.ref && S.byId.get(a.data.ref);
      openEvent(ref || a);
    };
  const dis = box.querySelector("[data-dismiss]");
  if (dis)
    dis.onclick = () => {
      S.dismissed.add(a.seq);
      schedule();
    };
}

async function post(path, body, timeout = 60000) {
  const signal = AbortSignal.timeout(timeout);
  try {
    const r = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Glance": "1" },
      body: JSON.stringify(body),
      signal,
    });
    let data = {};
    try {
      data = await r.json();
    } catch (e) {
      if (signal.aborted) throw e;
    }
    return { ok: r.ok, status: r.status, data };
  } catch (e) {
    return {
      ok: false,
      status: 0,
      data: {
        error:
          e && e.name === "TimeoutError"
            ? "glance did not answer, try again"
            : "no connection to glance, try again",
      },
    };
  }
}

// ---------- starting and steering sessions ----------
let PROVIDERS = [];
let modelSaves = Promise.resolve(); // the agent panel's model changes, saved one after another
function modelEditor(box, models, providers, onChange) {
  const OTHER = "__other__";
  let rows = models.map((m) => ({
    provider: m.provider,
    model: m.model || "",
  }));
  const provByName = new Map(providers.map((p) => [p.name, p]));
  const optHtml = (list) =>
    list.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join("");
  const provHtml = (sel) =>
    (provByName.has(sel)
      ? ""
      : `<option value="${esc(sel)}" selected>${esc(sel)} (not available here)</option>`) +
    providers
      .map(
        (p) =>
          `<option value="${esc(p.name)}"${p.name === sel ? " selected" : ""}>${esc(p.label)}${p.has_key ? "" : " (no key)"}</option>`,
      )
      .join("");
  const commit = () => {
    onChange(rows.map((r) => ({ provider: r.provider, model: r.model })));
  };
  const render = () => {
    const rowHtml = (r, i) => {
      const p = provByName.get(r.provider);
      const list = (p && Array.isArray(p.models)) ? p.models : [];
      return `<div class="mrow" data-i="${i}">
        <div class="mfield"><span class="mlab">Provider</span><select class="mprov">${provHtml(r.provider)}</select></div>
        <div class="mfield"><span class="mlab">Model</span><select class="mmodel">${optHtml(list, r.model)}</select></div>
        <div class="macts">
          <button type="button" class="mini mrefresh" data-refresh title="Reload model list">Reload models</button>
          ${rows.length > 1 ? `<button type="button" class="mini" data-mv="up" title="Higher priority">↑</button>
          <button type="button" class="mini" data-mv="down" title="Lower priority">↓</button>
          <button type="button" class="mini" data-mv="del" title="Remove fallback">Remove</button>` : ""}
        </div>
      </div>`;
    };
    box.innerHTML =
      rows.map((r, i) => rowHtml(r, i)).join("") +
      `<button type="button" class="mini" data-add>+ fallback model</button>
      <div class="hint">Tried top to bottom: when one fails, the next one is used.</div>`;
    rows.forEach((_, i) => {
      const row = box.querySelector(`.mrow[data-i="${i}"]`);
      if (!row) return;
      const p = provByName.get(rows[i].provider);
      const ms = row.querySelector(".mmodel");
      if (ms)
        ms.value =
          rows[i].model && (p ? p.models : []).includes(rows[i].model)
            ? rows[i].model
            : OTHER;
      const inp = row.querySelector(".mother");
      if (inp) inp.value = rows[i].model || "";
    });
    const rowIndex = (node) => +node.closest(".mrow").dataset.i;
    box.querySelectorAll(".mprov").forEach((sel) => {
      sel.onchange = () => {
        const i = rowIndex(sel);
        rows[i].provider = sel.value;
        const p = provByName.get(rows[i].provider);
        rows[i].model = p && p.models.length ? p.models[0] : "";
        render();
        commit();
      };
    });
    box.querySelectorAll(".mmodel").forEach((sel) => {
      sel.onchange = () => {
        const i = rowIndex(sel);
        rows[i].model =
          sel.value === OTHER
            ? sel.closest(".mrow").querySelector(".mother")?.value || ""
            : sel.value;
        render();
        commit();
      };
    });
    box.querySelectorAll(".mother").forEach((inp) => {
      inp.onchange = () => {
        rows[rowIndex(inp)].model = inp.value;
        render();
        commit();
      };
    });
    box.querySelectorAll("[data-mv]").forEach(
      (b) =>
        (b.onclick = () => {
          const i = rowIndex(b);
          if (b.dataset.mv === "up" && i > 0) {
            [rows[i - 1], rows[i]] = [rows[i], rows[i - 1]];
          } else if (b.dataset.mv === "down" && i < rows.length - 1) {
            [rows[i], rows[i + 1]] = [rows[i + 1], rows[i]];
          } else if (b.dataset.mv === "del") rows.splice(i, 1);
          render();
          commit();
        }),
    );
    const add = box.querySelector("[data-add]");
    if (add)
      add.onclick = () => {
        if (!providers.length) return;
        const p = provByName.get(providers[0].name);
        rows.push({
          provider: providers[0].name,
          model: p && p.models.length ? p.models[0] : "",
        });
        render();
        commit();
      };
  };
  render();
  return {
    get: () => rows.map((r) => ({ provider: r.provider, model: r.model })),
  };
}

const PROJECT_KEY = "glance-project";
const ARCHIVED_KEY = "glance-show-archived";

function normRoot(p) {
  return p ? String(p).replace(/\/+$/, "") : "";
}
function projectList() {
  return Object.values((org && org.projects) || {});
}
function currentProject() {
  const p = projectList().find((x) => x.id === currentProjectId) || null;
  if (p && p.root) projectRootCache = normRoot(p.root);
  return p;
}
function projectRoot() {
  const p = currentProject();
  if (p && p.root) return normRoot(p.root);
  return projectRootCache || "";
}
function archivedCount() {
  return OV.filter((s) => !s.closed && !normRoot(s.root)).length;
}
function visibleSessions() {
  const root = projectRoot();
  return OV.filter((s) => {
    if (s.closed) return false;
    const sr = normRoot(s.root);
    if (!sr) return archivedShown;
    if (!root) return true;
    return sr === root;
  });
}
function initProjectState() {
  currentProjectId = localStorage.getItem(PROJECT_KEY) || null;
  archivedShown = localStorage.getItem(ARCHIVED_KEY) === "1";
  const known = projectList().some((x) => x.id === currentProjectId);
  if (currentProjectId && !known) {
    currentProjectId = null;
    try {
      localStorage.removeItem(PROJECT_KEY);
    } catch (e) {}
  }
  const p = currentProject();
  if (p && p.root) projectRootCache = normRoot(p.root);
}
function selectProject(id) {
  currentProjectId = id || null;
  if (id) localStorage.setItem(PROJECT_KEY, id);
  else localStorage.removeItem(PROJECT_KEY);
  projectRootCache = "";
  const p = currentProject();
  if (p && p.root) projectRootCache = normRoot(p.root);
  renderSwitcher();
  renderSidebar();
  if (id && sessionId) {
    const s = current();
    const root = projectRoot();
    if (!s || normRoot(s.root) !== root) switchSession(null);
  }
  if (typeof window.__glanceProjectChanged === "function") {
    try {
      window.__glanceProjectChanged(p);
    } catch (e) {}
  }
  if (typeof MAP !== "undefined" && MAP) {
    if (id && projectRoot()) setMapView("project");
    else if (!id) setMapView("everything");
  }
}
function markMapView() {
  const p = $("#map-project"),
    a = $("#map-all");
  if (p) p.classList.toggle("on", mapView === "project");
  if (a) a.classList.toggle("on", mapView === "everything");
}
async function setMapView(view) {
  if (typeof MAP === "undefined" || !MAP) return;
  if (view === "project") {
    const root = projectRoot();
    if (!root) {
      openProjectPicker();
      return;
    }
    mapView = "project";
    markMapView();
    await MAP.setScope(root);
    if (MAP.scopeRoot() !== root) {
      mapView = "everything";
      markMapView();
      flash("could not open the project folder on the map");
      return;
    }
    MAP.zoomTo(root, 0);
    return;
  }
  mapView = "everything";
  markMapView();
  await MAP.setScope(null);
  MAP.fit();
}
function renderSwitcher() {
  const name = $("#project-switch-name");
  const btn = $("#project-switch");
  const p = currentProject();
  if (name) name.textContent = p ? p.name : "Everything";
  if (btn)
    btn.title = p
      ? p.name + " — " + (p.root || "")
      : "Everything — no project selected";
  const rootBox = $("#pm-root");
  if (rootBox) {
    rootBox.textContent =
      p && p.root ? normRoot(p.root) : "Everything · no project folder";
    rootBox.classList.toggle("is-empty", !(p && p.root));
  }
  const box = $("#pm-projects");
  if (box) {
    box.innerHTML = projectList()
      .map((pr) => {
        const active = pr.id === currentProjectId;
        return `<button type="button" class="pm-item pm-proj${active ? " cur" : ""}" data-pid="${esc(pr.id)}" role="menuitemradio" aria-checked="${active ? "true" : "false"}">
        <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><use href="#i-folder"></use></svg>
        <span class="pm-proj-txt"><b>${esc(pr.name || pr.id)}</b><small>${esc(normRoot(pr.root) || "no folder")}</small></span>
        <span class="pm-tick" aria-hidden="true">${active ? "✓" : ""}</span>
      </button>`;
      })
      .join("");
  }
  const cnt = $("#pm-arch-count");
  if (cnt) cnt.textContent = String(archivedCount());
  const archBtn = $("#pm-archived");
  if (archBtn) {
    archBtn.classList.toggle("on", archivedShown);
    archBtn.setAttribute("aria-checked", archivedShown ? "true" : "false");
  }
}
function setProjectMenu(open) {
  const menu = $("#project-menu");
  const btn = $("#project-switch");
  if (!menu) return;
  if (open) {
    renderSwitcher();
    menu.hidden = false;
    if (btn) btn.setAttribute("aria-expanded", "true");
  } else {
    menu.hidden = true;
    if (btn) btn.setAttribute("aria-expanded", "false");
  }
}
function updateNewProjectRow() {
  const row = $("#new-project-row");
  const txt = $("#new-project-text");
  const p = currentProject();
  if (!row || !txt) return;
  if (!p) {
    row.hidden = true;
    txt.textContent = "";
    return;
  }
  row.hidden = false;
  txt.textContent = p.name + " — " + normRoot(p.root);
}

let pickCwd = "";
let pickSelected = "";
let pickNameTouched = false;
let pickReq = 0;

function pickBasename(p) {
  return normRoot(p).split("/").filter(Boolean).pop() || p || "";
}
function joinPick(dir, name) {
  return normRoot(dir) + "/" + name;
}
function showPickError(msg) {
  const e = $("#proj-err");
  if (!e) return;
  e.textContent = msg || "";
  e.hidden = !msg;
}
function renderPickSelected() {
  const code = $("#pick-selected-path");
  if (code) code.textContent = pickSelected || "none yet";
  const name = $("#proj-name");
  if (name && !pickNameTouched && pickSelected)
    name.value = pickBasename(pickSelected);
}
async function loadPickDir(path, selectIt) {
  const list = $("#pick-list");
  const pathInput = $("#pick-path");
  const seq = ++pickReq;
  showPickError("");
  if (list) list.innerHTML = `<div class="pick-empty">Loading…</div>`;
  const hidden = $("#pick-hidden");
  let url = "/api/dirs?hidden=" + (hidden && hidden.checked ? "1" : "0");
  if (path) url += "&path=" + encodeURIComponent(path);
  let d;
  try {
    const r = await fetch(url);
    d = await r.json();
    if (!r.ok) throw new Error((d && d.error) || "could not list that folder");
  } catch (e) {
    if (seq !== pickReq) return;
    if (list) list.innerHTML = "";
    showPickError(e.message || "could not list that folder");
    return;
  }
  if (seq !== pickReq) return;
  pickCwd = d.path;
  if (pathInput) pathInput.value = d.path;
  const up = $("#pick-up");
  if (up) {
    up.disabled = !d.parent;
    up.dataset.parent = d.parent || "";
  }
  const chips = $("#pick-shortcuts");
  if (chips)
    chips.innerHTML = (d.shortcuts || [])
      .map(
        (s) =>
          `<button type="button" class="pick-chip" data-path="${esc(s.path)}">${esc(s.label)}</button>`,
      )
      .join("");
  if (list) {
    const entries = d.entries || [];
    list.innerHTML = entries.length
      ? entries
          .map((en) => {
            const full = joinPick(d.path, en.name);
            return `<div class="pick-row" data-path="${esc(full)}">
        <button type="button" class="pick-open" data-path="${esc(full)}">
          <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><use href="#i-folder"></use></svg>
          <span class="pick-name">${esc(en.name)}</span>
          ${en.git ? `<span class="pick-git" title="git repository">git</span>` : ""}
        </button>
        <button type="button" class="pick-choose" data-path="${esc(full)}">Choose</button>
      </div>`;
          })
          .join("")
      : `<div class="pick-empty">No subfolders here</div>`;
  }
  if (selectIt) {
    pickSelected = d.path;
    renderPickSelected();
  }
}
function onPickListClick(e) {
  const choose = e.target.closest(".pick-choose");
  if (choose) {
    e.stopPropagation();
    pickSelected = choose.dataset.path || "";
    renderPickSelected();
    return;
  }
  const open = e.target.closest(".pick-open") || e.target.closest(".pick-row");
  if (open && open.dataset.path) loadPickDir(open.dataset.path, false);
}
function chooseCurrentPick() {
  if (pickCwd) {
    pickSelected = pickCwd;
    renderPickSelected();
  }
}
function openProjectPicker() {
  const dlg = $("#projectdlg");
  if (!dlg) return;
  pickSelected = "";
  pickNameTouched = false;
  const name = $("#proj-name");
  if (name) name.value = "";
  showPickError("");
  if (!dlg.open) dlg.showModal();
  loadPickDir(pickCwd || "", false);
  renderPickSelected();
  setTimeout(() => {
    const n = $("#proj-name");
    if (n && !n.value) n.focus();
  }, 0);
}
async function submitProjectPicker() {
  const root = normRoot(pickSelected);
  if (!root) {
    showPickError(
      "Open a folder and press Choose, or type its path and press Enter.",
    );
    return;
  }
  let name = ($("#proj-name").value || "").trim();
  if (!name) name = pickBasename(root);
  const createBtn = $("#proj-create");
  if (createBtn) createBtn.disabled = true;
  try {
    let cr = null;
    try {
      cr = await fetch("/api/checkroot?path=" + encodeURIComponent(root)).then(
        (r) => r.json(),
      );
    } catch (e) {
      cr = null;
    }
    if (!cr || cr.ok === false) {
      showPickError(
        (cr && cr.error) || "That folder cannot be a project root.",
      );
      return;
    }
    const r = await orgAct("create_project", {
      name,
      root,
      description: "",
      tests: [],
    });
    if (!r.ok) {
      showPickError(
        (r.data && r.data.error) || "Could not create the project.",
      );
      return;
    }
    let pid = r.data.result && r.data.result.id;
    if (!pid) {
      const same = projectList().filter((p) => normRoot(p.root) === root);
      pid = (same.find((p) => p.name === name) || same[0] || {}).id;
    }
    $("#projectdlg").close();
    if (pid) selectProject(pid);
    else {
      await refreshOrg();
      renderSwitcher();
      renderSidebar();
    }
  } finally {
    if (createBtn) createBtn.disabled = false;
  }
}
let projectUiBound = false;
function setupProjectUi() {
  if (projectUiBound) return;
  projectUiBound = true;
  $("#project-switch").addEventListener("click", (e) => {
    e.stopPropagation();
    const menu = $("#project-menu");
    setProjectMenu(menu.hidden);
  });
  $("#pm-new").addEventListener("click", () => {
    setProjectMenu(false);
    openProjectPicker();
  });
  $("#pm-archived").addEventListener("click", () => {
    archivedShown = !archivedShown;
    localStorage.setItem(ARCHIVED_KEY, archivedShown ? "1" : "0");
    renderSwitcher();
    renderSidebar();
  });
  $("#pm-projects").addEventListener("click", (e) => {
    const item = e.target.closest(".pm-proj");
    if (!item) return;
    setProjectMenu(false);
    selectProject(item.dataset.pid);
  });
  document.addEventListener("click", (e) => {
    const menu = $("#project-menu");
    if (menu && !menu.hidden && !e.target.closest("#project-switch-wrap"))
      setProjectMenu(false);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    const menu = $("#project-menu");
    if (menu && !menu.hidden) setProjectMenu(false);
  });
  $("#pick-go").addEventListener("click", () =>
    loadPickDir($("#pick-path").value, true),
  );
  $("#pick-path").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      loadPickDir($("#pick-path").value, true);
    }
  });
  $("#pick-up").addEventListener("click", () => {
    const p = $("#pick-up").dataset.parent;
    if (p) loadPickDir(p, false);
  });
  $("#pick-hidden").addEventListener("change", () =>
    loadPickDir(pickCwd || $("#pick-path").value, false),
  );
  $("#pick-shortcuts").addEventListener("click", (e) => {
    const c = e.target.closest(".pick-chip");
    if (c) loadPickDir(c.dataset.path, false);
  });
  $("#pick-list").addEventListener("click", onPickListClick);
  $("#pick-choose-current").addEventListener("click", chooseCurrentPick);
  $("#proj-name").addEventListener("input", () => {
    pickNameTouched = true;
  });
  $("#proj-create").addEventListener("click", (e) => {
    e.preventDefault();
    submitProjectPicker();
  });
  $("#proj-cancel").addEventListener("click", () => {
    $("#projectdlg").close();
  });
  $("#projectform").addEventListener("submit", (e) => {
    e.preventDefault();
    submitProjectPicker();
  });
  $("#proj-browse").addEventListener("click", () => {
    $("#projectdlg").close();
  });
}
function maybeAutoOpenProjectPicker() {
  if (currentProjectId || projectList().length > 0) return;
  setTimeout(() => {
    const dlg = $("#projectdlg");
    if (dlg && !dlg.open && !currentProjectId && projectList().length === 0)
      openProjectPicker();
  }, 500);
}

async function setupControls() {
  const providers = await (await fetch("/api/providers")).json();
  PROVIDERS = providers;
  const f = $("#newform"),
    dlg = $("#newdlg");
  const last = JSON.parse(localStorage.getItem("glance-new") || "{}");
  let start = Array.isArray(last.models)
    ? last.models
    : last.provider
      ? [{ provider: last.provider, model: last.model }]
      : [{ provider: providers[0].name, model: providers[0].models[0] }];
  start = start.filter(
    (m) => m && providers.some((p) => p.name === m.provider),
  );
  if (!start.length)
    start = [{ provider: providers[0].name, model: providers[0].models[0] }];
  const ed = modelEditor($("#new-models"), start, providers, () => {});
  const errBox = f.querySelector(".err");
  $("#new").onclick = () => {
    errBox.hidden = true;
    if (!currentProject()) {
      openProjectPicker();
      return;
    }
    updateNewProjectRow();
    dlg.showModal();
    f.title.focus();
  };
  $("#go").onclick = async (e) => {
    e.preventDefault();
    const models = ed.get();
    if (models.some((m) => !m.model)) {
      errBox.textContent = "type a model id under Other…";
      errBox.hidden = false;
      return;
    }
    const body = {
      provider: models[0].provider,
      model: models[0].model,
      models,
      title: f.title.value.trim(),
      identity: f.identity.value.trim(),
      root: projectRoot() || undefined,
    };
    const r = await post("/api/run", body);
    if (!r.ok) {
      errBox.textContent = r.data.error || "failed (" + r.status + ")";
      errBox.hidden = false;
      return;
    }
    localStorage.setItem("glance-new", JSON.stringify({ models }));
    dlg.close();
    f.title.value = "";
    f.identity.value = "";
    await refreshOverview();
    switchSession(r.data.session);
  };
  $("#sayform").onsubmit = async (e) => {
    e.preventDefault();
    const inp = $("#say"),
      text = inp.value.trim();
    if (!text) return;
    const r = await post("/api/say", {
      session: sessionId,
      text,
      free: !$("#astask").checked,
    });
    if (r.ok) inp.value = "";
    else {
      inp.value = "";
      inp.placeholder = r.data.error || "failed";
    }
  };
  $("#stop").onclick = () => post("/api/stop", { session: sessionId });
}

// ---------- text on demand ----------
function absPath(t) {
  if (!t || /\s/.test(t) || /^[a-z]+:\/\//.test(t)) return null;
  const root = S.meta.root || "/";
  return t.startsWith("/")
    ? t
    : root.replace(/\/$/, "") + "/" + t.replace(/^\.\//, "");
}
async function loadEditorFile(path) {
  const st = document.getElementById('editor-status');
  const ta = document.getElementById('editor-text');
  const inp = document.getElementById('editor-path');
  if (!path) return;
  if (inp) inp.value = path;
  if (st) st.textContent = 'Loading…';
  try {
    const r = await fetch('/api/file?path=' + encodeURIComponent(path));
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'failed to load');
    if (ta) ta.value = d.text || '';
    if (st) st.textContent = `Opened ${d.path}`;
  } catch (e) {
    if (st) st.textContent = `Error: ${e.message || e}`;
  }
}

async function saveEditorFile() {
  const st = document.getElementById('editor-status');
  const ta = document.getElementById('editor-text');
  const inp = document.getElementById('editor-path');
  const path = inp ? inp.value.trim() : '';
  if (!path) { if (st) st.textContent = 'Missing file path.'; return; }
  if (st) st.textContent = 'Saving…';
  try {
    const r = await post('/api/file', {path, text: ta ? ta.value : ''});
    if (!r.ok) throw new Error((r.data && r.data.error) || 'failed to save');
    if (st) st.textContent = `Saved ${r.data.path || path}`;
  } catch (e) {
    if (st) st.textContent = `Error: ${e.message || e}`;
  }
}

function setupEditor() {
  const openBtn = document.getElementById('editor-open');
  const saveBtn = document.getElementById('editor-save');
  const inp = document.getElementById('editor-path');
  if (openBtn) openBtn.onclick = () => loadEditorFile(inp ? inp.value.trim() : '');
  if (saveBtn) saveBtn.onclick = () => saveEditorFile();
  if (inp) inp.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); loadEditorFile(inp.value.trim()); } };
}

function openFile(path) {
  const evs = S.events.filter(
    (e) =>
      e.phase === "start" &&
      absPath(e.target) &&
      inside(absPath(e.target), path),
  );
  showDrawer(
    iconSvg("explore", "k-explore"),
    path,
    evs.length
      ? `<p>${evs.map((e) => `<span class="ev k-${kindOf(e)}" style="display:inline-grid" data-seq="${e.seq}" title="${esc(e.target)}">${iconSvg(e.icon)}</span>`).join("")}</p>`
      : `<p class="hint">This agent has not touched it.</p>`,
  );
  $("#drawer")
    .querySelectorAll("[data-seq]")
    .forEach(
      (n) =>
        (n.onclick = () =>
          openEvent(S.events.find((e) => e.seq === +n.dataset.seq))),
    );
}

function openEvent(ev) {
  S.sel = ev;
  const end = ev.end || {};
  const data = Object.assign({}, ev.data || {}, end.data || {});
  const rows = [
    ["agent", ev.agent],
    ["target", ev.target],
    ["exit", end.exit ?? ev.exit],
    [
      "took",
      end.ts
        ? (end.ts - ev.ts).toFixed(1) + " s"
        : ev.phase === "start"
          ? "running"
          : null,
    ],
    ["time", new Date(ev.ts * 1000).toLocaleTimeString()],
  ];
  for (const k of [
    "passed",
    "failed",
    "adds",
    "dels",
    "verdict",
    "decision",
    "answer",
  ])
    if (data[k] != null) rows.push([k, data[k]]);
  let body = `<dl>${rows
    .filter((r) => r[1] != null && r[1] !== "")
    .map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`)
    .join("")}</dl>`;
  if (ev.detail) body += `<pre>${esc(ev.detail)}</pre>`;
  if (ev.kind === "plan")
    body += `<pre>${(data.steps || []).map((s) => `[${s.state}] ${esc(s.text)}`).join("\n")}</pre>`;
  if (data.diff)
    body += `<pre>${String(data.diff)
      .split("\n")
      .map(
        (l) =>
          `<span class="${l[0] === "+" ? "add" : l[0] === "-" ? "del" : ""}">${esc(l)}</span>`,
      )
      .join("\n")}</pre>`;
  if (data.output) body += `<pre>${esc(data.output)}</pre>`;
  showDrawer(
    iconSvg(ev.icon, "k-" + kindOf(ev)),
    NAMES[ev.icon] || NAMES[ev.kind] || ev.kind,
    body,
  );
  schedule();
}

function showDrawer(icon, title, body) {
  const d = $("#drawer");
  d.hidden = false;
  document.body.classList.add("drawer-open");
  d.innerHTML = `<h2>${icon}<span>${esc(title)}</span><button class="x">✕</button></h2>${body}`;
  d.querySelector(".x").onclick = () => {
    d.hidden = true;
    document.body.classList.remove("drawer-open");
    S.sel = null;
    schedule();
  };
}

// ---------- loop ----------
let pending = false;
function schedule() {
  if (pending) return;
  pending = true;
  requestAnimationFrame(() => {
    pending = false;
    render();
  });
}
function render() {
  renderPlan();
  renderTiles();
  renderStatus();
  renderAttention();
  renderControls();
  renderChat(false);
  syncDock();
}

function applyTheme(c) {
  for (const [k, v] of Object.entries(c || {}))
    document.documentElement.style.setProperty("--" + k, "#" + v);
  const bg = (c && c.bg) || "161110";
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", "#" + bg);
}

function legend() {
  $("#legend").innerHTML = LEGEND.map(
    (k) => `<span class="k-${k}" title="${esc(NAMES[k])}">${iconSvg(k)}</span>`,
  ).join("");
}

async function boot() {
  S = fresh();
  legend();
  fetch("/api/theme")
    .then((r) => r.json())
    .then((c) => {
      applyTheme(c);
      if (MAP) MAP.redraw();
    });
  await refreshOrg();
  initProjectState();
  setupProjectUi();
  renderSwitcher();
  maybeAutoOpenProjectPicker();
  await refreshOverview(); // before the map's first listing, so agents' folders get room on it
  const info = await (await fetch("/api/info")).json();
  MAP = createMap($("#map"), {
    overlay,
    onSelect: (n) => {
      SEL = n;
      if (n && !n.dir && !n.info.more && n.path[0] === "/") {
        openFileCode(n.path);
        if (!isMobileDock()) renderSelPanel();
      } else {
        if (isMobileDock() && dockView === "file") setDockView("chat");
        renderSelPanel();
      }
    },
    colourOfSession: (id) => colourOf(OV.find((x) => x.id === id)),
    // paths the map always lists and gives room: home, and every agent's folder and grants
    interesting: () =>
      [info.home]
        .concat(
          ...OV.filter((s) => s.active || s.id === sessionId).map((s) =>
            [s.root].concat(s.grants.map((g) => g.path)),
          ),
        )
        .filter(Boolean),
  });
  window.glanceMap = MAP; // for the end-to-end tests
  markMapView();
  if (currentProject()) setMapView("project");
  $("#map-project").onclick = () => setMapView("project");
  $("#map-all").onclick = () => setMapView("everything");
  $("#map-fit").onclick = async () => {
    await setMapView("everything");
    MAP.fitPC();
  };
  setupDock();
  setupDockUi();
  const dockBtn = $("#dock-toggle");
  if (dockBtn)
    dockBtn.addEventListener(
      "click",
      () => {
        if (mapView === "project") setMapView("everything");
      },
      true,
    );
  $("#map-agent").onclick = () => {
    document.body.classList.remove("agent-sheet-closed");
    const s = current();
    if (s && s.root) MAP.zoomTo(s.root);
  };
  $("#map-in").onclick = () => MAP.zoomBy(1.6);
  $("#map-out").onclick = () => MAP.zoomBy(1 / 1.6);
  setupControls();
  // phones: the agents list is a drawer behind the menu button; tapping beside it closes it
  $("#menu").onclick = () => document.body.classList.toggle("agents-open");
  document.addEventListener("click", (e) => {
    if (
      document.body.classList.contains("agents-open") &&
      !e.target.closest("#agents, #menu")
    )
      document.body.classList.remove("agents-open");
  });
  $("#new").addEventListener("click", () =>
    document.body.classList.remove("agents-open"),
  );
  const agentSheetClose = $("#agent-sheet-close");
  if (agentSheetClose)
    agentSheetClose.onclick = () =>
      document.body.classList.add("agent-sheet-closed");
  setInterval(refreshOverview, 4000);
  setInterval(() => {
    if (S && S.events.some((e) => e.phase === "start" && !e.end)) schedule();
    if (
      MAP &&
      OV.some((s) => !s.closed && (s.status === "running" || s.active))
    )
      MAP.redraw();
  }, 1000);
  const want =
    Q.get("session") ||
    (
      OV.find(
        (s) => s.active && visibleSessions().some((v) => v.id === s.id),
      ) || {}
    ).id ||
    null;
  switchSession(want);
}

// ---- Organisation view ----
const orgOpenKey = "glance-org-open";
let org = {
  projects: {},
  roles: {},
  desks: {},
  seats: {},
  tasks: {},
  agents: {},
  messages: [],
};
let orgAgents = {};
let orgPollInterval = null;

function orgOpen() {
  return document.body.classList.contains("org-open");
}

async function refreshOrg() {
  try {
    const r = await fetch("/api/org");
    if (!r.ok) return;
    const d = await r.json();
    org = d.org || org;
    orgAgents = d.agents || {};
  } catch (e) {
    /* ignore */
  }
}

async function orgAct(op, args) {
  const r = await post("/api/org", { op, args });
  if (!r.ok) {
    flash((r.data && r.data.error) || "error");
    return r;
  }
  if (r.data && r.data.org) {
    org = r.data.org;
    if (r.data.agents) orgAgents = r.data.agents;
  }
  // also refresh agents map from GET when POST didn't include it
  if (!(r.data && r.data.agents)) {
    try {
      const g = await (await fetch("/api/org")).json();
      orgAgents = g.agents || orgAgents;
      org = g.org || org;
    } catch (e) {}
  }
  renderOrg();
  return r;
}

function startOrgPoll() {
  if (orgPollInterval) return;
  orgPollInterval = setInterval(async () => {
    if (!orgOpen()) return;
    if (document.activeElement && document.activeElement.closest("#org"))
      return;
    await refreshOrg();
    renderOrg();
  }, 2000);
}
function stopOrgPoll() {
  if (orgPollInterval) {
    clearInterval(orgPollInterval);
    orgPollInterval = null;
  }
}

function escAttr(s) {
  return esc(s).replace(/"/g, "&quot;");
}

function renderSidebarOrg() {
  const box = document.getElementById('sidebar-org-body');
  if (!box) return;
  const projects = (org && org.projects) ? org.projects : {};
  const desks = (org && org.desks) ? org.desks : {};
  const seats = (org && org.seats) ? org.seats : {};
  const roles = (org && org.roles) ? org.roles : {};
  const agents = (org && org.agents) ? org.agents : {};
  const pids = Object.keys(projects);
  if (!pids.length) { box.innerHTML = '<p class="muted">No projects yet.</p>'; return; }
  box.innerHTML = pids.map(pid => {
    const p = projects[pid];
    const pdesks = (p.desks || []).map(id => desks[id]).filter(Boolean);
    const desksHtml = pdesks.length ? pdesks.map(d => {
      const dseats = Object.values(seats).filter(s => s.desk === d.id);
      const seatsHtml = dseats.length ? dseats.map(s => {
        const role = roles[s.role];
        const agent = s.agent ? (agents[s.agent] || (window.orgAgents||{})[s.agent] || {}) : null;
        const aname = agent ? (agent.title || agent.name || s.agent) : 'empty';
        return `<div class="sorg-seat"><span class="role">${esc(role ? role.name : 'seat')}</span><span class="agent">${esc(aname)}</span></div>`;
      }).join('') : '<div class="sorg-empty">No seats</div>';
      return `<div class="sorg-desk"><div class="name">${esc(d.name || 'Desk')}</div>${seatsHtml}</div>`;
    }).join('') : '<div class="sorg-desk"><div class="sorg-empty">No desks</div></div>';
    return `<div class="sorg-project"><div class="name">${esc(p.name || 'Project')}</div>${desksHtml}</div>`;
  }).join('');
}

function renderOrg() {
  renderSidebarOrg();
  renderOrgProjects();
  renderOrgRoles();
  renderOrgAgents();
}

function renderOrgProjects() {
  const el = $("#org-projects");
  const projects = org.projects || {};
  const desks = org.desks || {};
  const seats = org.seats || {};
  const roles = org.roles || {};
  const tasks = org.tasks || {};
  const agents = org.agents || {};
  let html = "";
  for (const [pid, proj] of Object.entries(projects)) {
    const projDesks = (proj.desks || []).map((id) => desks[id]).filter(Boolean);
    let desksHtml = "";
    for (const desk of projDesks) {
      const deskSeats = Object.values(seats).filter((s) => s.desk === desk.id);
      let seatsHtml = "";
      for (const seat of deskSeats) {
        const role = roles[seat.role];
        const occupant = seat.agent ? agents[seat.agent] || {} : null;
        const who = occupant
          ? esc(occupant.title || seat.agent)
          : '<span class="dim">empty</span>';
        seatsHtml += `<div class="seat-row"><span class="role">${esc(role ? role.name : "?")}</span><span class="who">${who}</span><button class="del-seat" data-sid="${seat.id}" data-pid="${pid}">×</button></div>`;
      }
      const roleOpts = Object.values(roles)
        .map((r) => `<option value="${r.id}">${esc(r.name)}</option>`)
        .join("");
      desksHtml += `<div class="desk" data-did="${desk.id}"><div class="desk-hd"><input class="inline-edit desk-name" data-did="${desk.id}" value="${escAttr(desk.name || "")}" placeholder="desk name"><button class="del-desk" data-did="${desk.id}" data-pid="${pid}">×</button></div><div class="seats">${seatsHtml || '<div class="dim">no seats</div>'}</div><div class="add-seat-row"><select class="new-seat-role" data-did="${desk.id}">${roleOpts}</select><button class="add-seat-btn" data-did="${desk.id}">Add seat</button></div></div>`;
    }
    // tasks
    let taskHtml = "";
    for (const [tid, task] of Object.entries(tasks)) {
      if (task.project !== pid) continue;
      const state = task.state || "open";
      const role = roles[task.role] || {};
      const ag = agents[task.agent] || {};
      taskHtml += `<div class="task-row" data-tid="${tid}"><span class="task-title">${esc(task.title || "")}</span><span class="badge ${esc(state)}">${esc(state)}</span><span class="dim">${esc(role.name || "")}</span>${task.agent ? `<span class="dim">${esc(ag.title || task.agent)}</span>` : ""}<button class="task-del" data-tid="${tid}" data-pid="${pid}">×</button></div>`;
    }
    // tests
    const tests = proj.tests || [];
    const testsHtml = tests
      .map(
        (t, i) =>
          `<div class="test-row"><span class="test-name">${esc(t.name || "")}</span> <span class="test-command dim">${esc(t.command || "")}</span> <button class="del-test" data-pid="${pid}" data-tidx="${i}">×</button></div>`,
      )
      .join("");
    let lastHtml = "";
    if (proj.last_test) {
      const lt = proj.last_test;
      const res = (lt.results || [])
        .map(
          (r) =>
            `<div class="test-res ${r.ok ? "ok" : "bad"}">${r.ok ? "✓" : "✗"} ${esc(r.name || "")}${r.output ? ` <span class="dim">${esc((r.output || "").slice(0, 120))}</span>` : ""}</div>`,
        )
        .join("");
      lastHtml = `<div class="last-result">${lt.ok ? "✓" : "✗"} last run <div class="test-results">${res}</div></div>`;
    }
    const taskRoleOpts = Object.values(roles)
      .map((r) => `<option value="${r.id}">${esc(r.name)}</option>`)
      .join("");
    html += `<div class="proj-card card" data-pid="${pid}">
      <div class="hd"><input class="inline-edit proj-name" data-pid="${pid}" value="${escAttr(proj.name || "")}" placeholder="project name"></div>
      <input class="inline-edit proj-desc" data-pid="${pid}" value="${escAttr(proj.description || "")}" placeholder="description">
      <div class="dim">Root: <input class="inline-edit proj-root" data-pid="${pid}" value="${escAttr(proj.root || "")}" placeholder="/path/to/project" style="width:70%"></div>
      <div class="tests"><strong>Tests</strong><div class="tests-list">${testsHtml}</div>
        <div class="add-test-row"><input class="add-test-name" data-pid="${pid}" placeholder="test name"><input class="add-test-cmd" data-pid="${pid}" placeholder="command"><button class="add-test-btn" data-pid="${pid}">Add</button></div>
        <button class="run-tests" data-pid="${pid}">Run tests</button>${lastHtml}
      </div>
      <div class="desks"><strong>Desks</strong>${desksHtml || '<div class="dim">no desks</div>'}
        <div class="add-desk-row"><input class="new-desk-name" data-pid="${pid}" placeholder="new desk name"><button class="add-desk-btn" data-pid="${pid}">Add desk</button></div>
      </div>
      <div class="tasks"><strong>Tasks</strong>${taskHtml || '<div class="dim">no tasks</div>'}
        <div class="add-task-row"><input class="new-task-title" data-pid="${pid}" placeholder="task title"><input class="new-task-text" data-pid="${pid}" placeholder="task text"><select class="new-task-role" data-pid="${pid}">${taskRoleOpts}</select><button class="add-task-btn" data-pid="${pid}">Add task</button></div>
      </div>
      <button class="del-project" data-pid="${pid}">Delete project</button>
    </div>`;
  }
  html += `<div class="add-project card"><strong>New project</strong>
    <input id="new-proj-name" placeholder="name"><input id="new-proj-desc" placeholder="description"><input id="new-proj-root" placeholder="root folder">
    <button id="add-project-btn">Add project</button></div>`;
  el.innerHTML = html;
}

function renderOrgRoles() {
  const el = $("#org-roles");
  const roles = org.roles || {};
  const perms = ["read", "write", "run", "web", "spawn", "ask_user", "assign"];
  const permInfo = window.__orgPerms || {};
  let html = "";
  for (const [rid, role] of Object.entries(roles)) {
    const pset = new Set(role.permissions || []);
    const checks = perms
      .map(
        (p) =>
          `<label class="perm" title="${esc(permInfo[p] || p)}"><input type="checkbox" class="perm-toggle" data-rid="${rid}" data-perm="${p}" ${pset.has(p) ? "checked" : ""}>${esc(p)}</label>`,
      )
      .join("");
    const open =
      role.open != null ? `<span class="dim">${role.open} open</span>` : "";
    html += `<div class="role-card card" data-rid="${rid}">
      <div class="hd"><input class="inline-edit role-name" data-rid="${rid}" value="${escAttr(role.name || "")}" placeholder="role name"> ${open}</div>
      <input class="inline-edit role-desc" data-rid="${rid}" value="${escAttr(role.description || "")}" placeholder="description">
      <div class="permissions">${checks}</div>
      <button class="del-role" data-rid="${rid}">Delete role</button>
    </div>`;
  }
  html += `<div class="add-role card"><strong>New role</strong>
    <input id="new-role-name" placeholder="name"><input id="new-role-desc" placeholder="description">
    <div class="permissions">${perms.map((p) => `<label class="perm" title="${esc(permInfo[p] || p)}"><input type="checkbox" class="new-role-perm" data-perm="${p}">${esc(p)}</label>`).join("")}</div>
    <button id="add-role-btn">Add role</button></div>`;
  el.innerHTML = html;
}

function renderOrgAgents() {
  const el = $("#org-agents");
  const agents = org.agents || {};
  const roles = org.roles || {};
  const seats = org.seats || {};
  const desks = org.desks || {};
  // union: all live agents plus any org-only agents
  const ids = new Set([
    ...Object.keys(orgAgents || {}),
    ...Object.keys(agents),
  ]);
  let html = "";
  for (const sid of ids) {
    const agent = agents[sid] || {
      id: sid,
      roles: [],
      seat: null,
      duty: false,
      keep_memory: false,
    };
    const live = orgAgents[sid] || {};
    const title = live.title || agent.title || sid;
    const provider = live.provider || "";
    const model = live.model || "";
    const busy = live.busy;
    const inOrg = !!agents[sid];
    // role chips
    const chips = (agent.roles || [])
      .map((rid) => {
        const r = roles[rid] || {};
        const seat = Object.values(seats).find(
          (s) => s.agent === sid && s.role === rid,
        );
        const d = seat ? desks[seat.desk] || {} : null;
        const where = seat ? ` @ ${d.name || "?"}` : " (free)";
        return `<span class="seat-chip" data-rid="${rid}" data-sid="${sid}"><span class="role">${esc(r.name || rid)}</span><span class="dim">${esc(where)}</span> <span class="chip-x revoke-role" data-rid="${rid}" data-sid="${sid}" title="revoke">×</span></span>`;
      })
      .join("");
    // seat info / select
    let seatHtml = "";
    if (agent.seat) {
      const s = seats[agent.seat] || {};
      const r = roles[s.role] || {};
      const d = desks[s.desk] || {};
      seatHtml = `<div class="seat-current">Seat: <strong>${esc(r.name || "?")}</strong> @ ${esc(d.name || "?")} <button class="stand-btn" data-sid="${sid}">Stand up</button></div>`;
    } else {
      const held = new Set(agent.roles || []);
      const empty = Object.values(seats).filter(
        (s) => !s.agent && held.has(s.role),
      );
      if (held.size) {
        const opts = empty
          .map((s) => {
            const r = roles[s.role] || {};
            const d = desks[s.desk] || {};
            return `<option value="${s.id}">${esc(r.name || "?")} @ ${esc(d.name || "?")}</option>`;
          })
          .join("");
        seatHtml = `<div class="seat-pick"><select class="seat-select" data-sid="${sid}"><option value="">-- pick a seat --</option>${opts}</select><button class="sit-btn" data-sid="${sid}">Sit</button></div>`;
      } else {
        seatHtml = `<div class="dim">No seat (grant a role first)</div>`;
      }
    }
    // grant role select
    const heldSet = new Set(agent.roles || []);
    const grantable = Object.values(roles).filter((r) => !heldSet.has(r.id));
    const grantHtml = grantable.length
      ? `<div class="grant-role"><select class="grant-select" data-sid="${sid}"><option value="">grant role…</option>${grantable.map((r) => `<option value="${r.id}">${esc(r.name)}</option>`).join("")}</select></div>`
      : "";
    const addBtn = !inOrg
      ? `<button class="add-to-org" data-sid="${sid}">Add to org</button>`
      : "";
    const duty = agent.duty ? "checked" : "";
    const keep = agent.keep_memory ? "checked" : "";
    html += `<div class="agent-card card" data-sid="${sid}">
      <div class="hd"><span class="agent-title">${esc(title)}</span> <span class="dim">${esc(provider)}${model ? "/" + esc(model) : ""}</span> <span class="badge ${busy ? "busy" : "idle"}">${busy ? "busy" : "idle"}</span></div>
      <div class="role-chips">${chips || '<span class="dim">no roles</span>'}</div>
      ${grantHtml}
      ${seatHtml}
      <label class="toggle"><input type="checkbox" class="duty-toggle" data-sid="${sid}" ${duty}> On duty</label>
      <label class="toggle"><input type="checkbox" class="keep-toggle" data-sid="${sid}" ${keep}> Keep memory when switching seats</label>
      <div class="agent-actions">${addBtn}<button class="dup-btn" data-sid="${sid}">Duplicate</button>${inOrg ? `<button class="remove-org-btn" data-sid="${sid}">Remove from org</button>` : ""}</div>
    </div>`;
  }
  if (!ids.size) html = '<p class="no-org">no agents</p>';
  el.innerHTML = html;
}

function bindOrgEvents() {
  const root = $("#org");
  if (!root || root.__bound) return;
  root.__bound = true;
  window.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || root.hidden) return;
    if (document.querySelector("dialog[open]")) return;
    closeOrg();
  });

  root.addEventListener("click", async (e) => {
    const t = e.target;
    if (t.closest(".org-close")) {
      closeOrg();
      return;
    }
    const addProj = t.closest("#add-project-btn");
    if (addProj) {
      const name = ($("#new-proj-name").value || "").trim();
      const description = ($("#new-proj-desc").value || "").trim();
      const rootp = ($("#new-proj-root").value || "").trim();
      if (!name) {
        flash("project name is required");
        return;
      }
      await orgAct("create_project", {
        name,
        description,
        root: rootp,
        tests: [],
      });
      return;
    }
    const delProj = t.closest(".del-project");
    if (delProj) {
      await orgAct("delete_project", { project_id: delProj.dataset.pid });
      return;
    }

    const addDesk = t.closest(".add-desk-btn");
    if (addDesk) {
      const pid = addDesk.dataset.pid;
      const inp = root.querySelector(
        `.new-desk-name[data-pid="${CSS.escape(pid)}"]`,
      );
      const name = (inp ? inp.value : "").trim();
      if (!name) {
        flash("desk name is required");
        return;
      }
      await orgAct("create_desk", { project_id: pid, name });
      return;
    }
    const delDesk = t.closest(".del-desk");
    if (delDesk) {
      await orgAct("delete_desk", { desk_id: delDesk.dataset.did });
      return;
    }

    const addSeat = t.closest(".add-seat-btn");
    if (addSeat) {
      const did = addSeat.dataset.did;
      const sel = root.querySelector(
        `.new-seat-role[data-did="${CSS.escape(did)}"]`,
      );
      const role_id = sel ? sel.value : "";
      if (!role_id) {
        flash("pick a role");
        return;
      }
      await orgAct("create_seat", { desk_id: did, role_id });
      return;
    }
    const delSeat = t.closest(".del-seat");
    if (delSeat) {
      await orgAct("delete_seat", { seat_id: delSeat.dataset.sid });
      return;
    }

    const addRole = t.closest("#add-role-btn");
    if (addRole) {
      const name = ($("#new-role-name").value || "").trim();
      const description = ($("#new-role-desc").value || "").trim();
      if (!name) {
        flash("role name is required");
        return;
      }
      const perms = Array.from(
        root.querySelectorAll(".new-role-perm:checked"),
      ).map((x) => x.dataset.perm);
      await orgAct("create_role", { name, description, permissions: perms });
      return;
    }
    const delRole = t.closest(".del-role");
    if (delRole) {
      await orgAct("delete_role", { role_id: delRole.dataset.rid });
      return;
    }

    const addTask = t.closest(".add-task-btn");
    if (addTask) {
      const pid = addTask.dataset.pid;
      const title = (
        root.querySelector(`.new-task-title[data-pid="${CSS.escape(pid)}"]`)
          ?.value || ""
      ).trim();
      const text = (
        root.querySelector(`.new-task-text[data-pid="${CSS.escape(pid)}"]`)
          ?.value || ""
      ).trim();
      const role_id =
        root.querySelector(`.new-task-role[data-pid="${CSS.escape(pid)}"]`)
          ?.value || "";
      if (!title) {
        flash("task title is required");
        return;
      }
      if (!role_id) {
        flash("pick a role for the task");
        return;
      }
      await orgAct("create_task", { project_id: pid, role_id, title, text });
      return;
    }
    const delTask = t.closest(".task-del");
    if (delTask) {
      await orgAct("delete_task", { task_id: delTask.dataset.tid });
      return;
    }

    const addTest = t.closest(".add-test-btn");
    if (addTest) {
      const pid = addTest.dataset.pid;
      const name = (
        root.querySelector(`.add-test-name[data-pid="${CSS.escape(pid)}"]`)
          ?.value || ""
      ).trim();
      const command = (
        root.querySelector(`.add-test-cmd[data-pid="${CSS.escape(pid)}"]`)
          ?.value || ""
      ).trim();
      if (!name || !command) {
        flash("test name and command are required");
        return;
      }
      const proj = (org.projects || {})[pid];
      if (!proj) return;
      const tests = (proj.tests || []).slice();
      tests.push({ name, command });
      await orgAct("update_project", { project_id: pid, tests });
      return;
    }
    const delTest = t.closest(".del-test");
    if (delTest) {
      const pid = delTest.dataset.pid;
      const idx = +delTest.dataset.tidx;
      const proj = (org.projects || {})[pid];
      if (!proj) return;
      const tests = (proj.tests || []).slice();
      tests.splice(idx, 1);
      await orgAct("update_project", { project_id: pid, tests });
      return;
    }
    const runTests = t.closest(".run-tests");
    if (runTests) {
      runTests.disabled = true;
      const old = runTests.textContent;
      runTests.textContent = "Running…";
      await orgAct("run_project_tests", { project_id: runTests.dataset.pid });
      runTests.textContent = old;
      runTests.disabled = false;
      return;
    }

    const addToOrg = t.closest(".add-to-org");
    if (addToOrg) {
      await orgAct("add_agent", { agent_id: addToOrg.dataset.sid });
      return;
    }
    const removeOrg = t.closest(".remove-org-btn");
    if (removeOrg) {
      await orgAct("remove_agent", { agent_id: removeOrg.dataset.sid });
      return;
    }
    const dupBtn = t.closest(".dup-btn");
    if (dupBtn) {
      await orgAct("duplicate", { agent_id: dupBtn.dataset.sid });
      return;
    }
    const standBtn = t.closest(".stand-btn");
    if (standBtn) {
      await orgAct("stand", { agent_id: standBtn.dataset.sid });
      return;
    }
    const sitBtn = t.closest(".sit-btn");
    if (sitBtn) {
      const sid = sitBtn.dataset.sid;
      const sel = root.querySelector(
        `.seat-select[data-sid="${CSS.escape(sid)}"]`,
      );
      const seat_id = sel ? sel.value : "";
      if (!seat_id) {
        flash("pick a seat");
        return;
      }
      await orgAct("sit", { agent_id: sid, seat_id });
      return;
    }
    const revoke = t.closest(".revoke-role");
    if (revoke) {
      await orgAct("revoke_role", {
        agent_id: revoke.dataset.sid,
        role_id: revoke.dataset.rid,
      });
      return;
    }
  });

  root.addEventListener("change", async (e) => {
    const t = e.target;
    if (t.classList.contains("grant-select")) {
      const role_id = t.value;
      const agent_id = t.dataset.sid;
      if (!role_id) return;
      await orgAct("grant_role", { agent_id, role_id });
      return;
    }
    if (t.classList.contains("duty-toggle")) {
      const sid = t.dataset.sid;
      if (!(org.agents || {})[sid])
        await orgAct("add_agent", { agent_id: sid });
      await orgAct("set_duty", { agent_id: sid, value: t.checked });
      return;
    }
    if (t.classList.contains("keep-toggle")) {
      const sid = t.dataset.sid;
      if (!(org.agents || {})[sid])
        await orgAct("add_agent", { agent_id: sid });
      await orgAct("set_keep_memory", { agent_id: sid, keep: t.checked });
      return;
    }
    if (t.classList.contains("perm-toggle")) {
      const rid = t.dataset.rid;
      const role = (org.roles || {})[rid];
      if (!role) return;
      const perms = Array.from(
        root.querySelectorAll(
          `.perm-toggle[data-rid="${CSS.escape(rid)}"]:checked`,
        ),
      ).map((x) => x.dataset.perm);
      await orgAct("update_role", { role_id: rid, permissions: perms });
      return;
    }
  });

  // commit inline edits on blur/change (Enter)
  root.addEventListener("focusout", async (e) => {
    const t = e.target;
    if (!(t instanceof HTMLInputElement)) return;
    if (
      t.classList.contains("proj-name") ||
      t.classList.contains("proj-desc") ||
      t.classList.contains("proj-root")
    ) {
      const pid = t.dataset.pid;
      const proj = (org.projects || {})[pid];
      if (!proj) return;
      const name = (
        root.querySelector(`.proj-name[data-pid="${CSS.escape(pid)}"]`)
          ?.value || ""
      ).trim();
      const description =
        root.querySelector(`.proj-desc[data-pid="${CSS.escape(pid)}"]`)
          ?.value || "";
      const rootp = (
        root.querySelector(`.proj-root[data-pid="${CSS.escape(pid)}"]`)
          ?.value || ""
      ).trim();
      if (!name) return;
      if (
        name === proj.name &&
        description === (proj.description || "") &&
        rootp === (proj.root || "")
      )
        return;
      await orgAct("update_project", {
        project_id: pid,
        name,
        description,
        root: rootp,
      });
      return;
    }
    if (
      t.classList.contains("role-name") ||
      t.classList.contains("role-desc")
    ) {
      const rid = t.dataset.rid;
      const role = (org.roles || {})[rid];
      if (!role) return;
      const name = (
        root.querySelector(`.role-name[data-rid="${CSS.escape(rid)}"]`)
          ?.value || ""
      ).trim();
      const description =
        root.querySelector(`.role-desc[data-rid="${CSS.escape(rid)}"]`)
          ?.value || "";
      if (!name) return;
      if (name === role.name && description === (role.description || ""))
        return;
      await orgAct("update_role", { role_id: rid, name, description });
      return;
    }
    if (t.classList.contains("desk-name")) {
      const did = t.dataset.did;
      const desk = (org.desks || {})[did];
      if (!desk) return;
      const name = t.value.trim();
      if (!name || name === desk.name) return;
      await orgAct("rename_desk", { desk_id: did, name });
      return;
    }
  });
}

let orgOpenSeq = 0;
async function openOrg() {
  const seq = ++orgOpenSeq;
  document.body.classList.add("org-open");
  const el = $("#org");
  if (el) el.hidden = false;
  localStorage.setItem(orgOpenKey, "true");
  await refreshOrg();
  if (seq !== orgOpenSeq || !orgOpen()) return;
  renderOrg();
  startOrgPoll();
}
function closeOrg() {
  orgOpenSeq++;
  document.body.classList.remove("org-open");
  const el = $("#org");
  if (el) el.hidden = true;
  localStorage.setItem(orgOpenKey, "false");
  stopOrgPoll();
}

function setupOrg() {
  bindOrgEvents();
  const btn = $("#map-org");
  if (btn)
    btn.onclick = async () => {
      if (orgOpen()) closeOrg();
      else await openOrg();
    };
  const top = $("#org-top");
  if (top)
    top.onclick = async () => {
      if (orgOpen()) closeOrg();
      else await openOrg();
    };
  // fetch permissions for tooltips
  fetch("/api/org")
    .then((r) => r.json())
    .then((d) => {
      window.__orgPerms = d.permissions || {};
      if (d.org) {
        org = d.org;
        orgAgents = d.agents || {};
      }
      if (orgOpen()) {
        renderOrg();
        startOrgPoll();
      }
    })
    .catch(() => {});
  if (localStorage.getItem(orgOpenKey) === "true") {
    openOrg().catch(() => {});
  }
}

function setupRightTabs() {
  const wrap = document.querySelector('#plan-wrap');
  if (!wrap) return;
  wrap.addEventListener('click', (e) => {
    const btn = e.target.closest('.rptab');
    if (!btn) return;
    const tab = btn.dataset.rtab;
    wrap.querySelectorAll('.rptab').forEach(b => b.classList.toggle('on', b === btn));
    wrap.querySelectorAll('.rtab-pane[id^="rtab-"]').forEach(p => { p.hidden = p.id !== `rtab-${tab}`; });
    if (tab === 'output') renderOutput();
  });
}

function renderOutput() {
  const box = document.getElementById('agent-output');
  if (!box) return;
  const evs = (typeof S !== 'undefined' && Array.isArray(S.events)) ? S.events : [];
  const items = [];
  for (const ev of evs) {
    if (!ev || ev.phase === 'end') continue;
    if (ev.kind === 'say') {
      const text = (ev.data && (ev.data.text || ev.data.message)) || ev.detail || '';
      if (text) items.push({cls:'say', label:'Agent', text:String(text)});
    } else if (ev.kind === 'user') {
      const text = (ev.data && (ev.data.text || ev.data.message)) || ev.detail || '';
      if (text) items.push({cls:'user', label:'You', text:String(text)});
    } else if (COMMAND_KINDS.has(ev.kind)) {
      const label = NAMES[ev.kind] || ev.kind;
      const detail = ev.detail || (ev.data && (ev.data.cmd || ev.data.command || ev.data.path || ev.data.title)) || '';
      items.push({cls:'tool', label, text: detail ? String(detail) : label});
    } else if (ev.kind === 'error') {
      const text = ev.detail || (ev.data && ev.data.message) || 'error';
      items.push({cls:'tool', label:'Error', text:String(text)});
    }
  }
  const last = items.slice(-120);
  if (!last.length) {
    box.innerHTML = '<p class="muted">No output yet for this agent.</p>';
    return;
  }
  box.innerHTML = last.map(m => `<div class="msg ${m.cls}"><span class="meta">${esc(m.label)}</span>${esc(m.text)}</div>`).join('');
  const pane = document.getElementById('rtab-output');
  if (pane && !pane.hidden) pane.scrollTop = pane.scrollHeight;
}

const _renderOutputHooked = true;
function render() { _renderInner(); try { renderOutput(); } catch (e) { console.error(e); } }
setupRightTabs();
setupEditor();
setupOrg();
boot();
