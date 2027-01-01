// ---- Organisation map: a pan/zoom org chart of projects, desks and seats ----
const ORG_NODE = {
  root: { w: 208, h: 58 },
  project: { w: 236, h: 72 },
  desk: { w: 196, h: 58 },
  seat: { w: 196, h: 52 },
};
const ORG_GAP = { x: 20, y: 56, leaf: 14 };
const ORG_PAD = 32;
const ORG_GROUPS = ["planning", "alignment", "spec", "code", "docs"];
const ORG_TONE = {
  planning: "#8addef",
  alignment: "#e9c2b8",
  spec: "#e0cc8f",
  code: "#98e6d8",
  docs: "#aee6a8",
};
let orgSel = null;
let orgCam = { x: 0, y: 0, k: 1 };

function orgTone(group) {
  return ORG_TONE[group] || "var(--accent)";
}

function orgSeatsOnDesk(deskId) {
  const seats = org.seats || {};
  return Object.values(seats)
    .filter((seat) => seat.desk === deskId)
    .sort((a, b) => a.id.localeCompare(b.id));
}

function orgAgentLabel(agentId) {
  if (!agentId) return "vacant";
  const inOrg = (org.agents || {})[agentId] || {};
  const live = (typeof orgAgents !== "undefined" && orgAgents[agentId]) || {};
  return live.title || inOrg.title || agentId;
}

function orgDeskOrder(desks) {
  const rank = (desk) => {
    const at = ORG_GROUPS.indexOf(desk.group);
    return at < 0 ? ORG_GROUPS.length : at;
  };
  return desks.slice().sort((a, b) => rank(a) - rank(b) || a.id.localeCompare(b.id));
}

// a project's desk row: desks side by side, each with its seats stacked underneath
function orgProjectColumns(project) {
  const desks = (project.desks || [])
    .map((deskId) => (org.desks || {})[deskId])
    .filter(Boolean);
  const cols = orgDeskOrder(desks).map((desk) => ({
    desk,
    seats: orgSeatsOnDesk(desk.id),
  }));
  const inner =
    cols.length * ORG_NODE.desk.w + Math.max(0, cols.length - 1) * ORG_GAP.x;
  return { cols, width: Math.max(ORG_NODE.project.w, inner) };
}

function orgSeatNode(seat, x, y) {
  const role = (org.roles || {})[seat.role] || {};
  return {
    key: `s:${seat.id}`,
    kind: "seat",
    id: seat.id,
    group: role.group,
    x,
    y,
    ...ORG_NODE.seat,
    label: role.name || "seat",
    sub: orgAgentLabel(seat.agent),
    vacant: !seat.agent,
  };
}

// a desk box with its seats stacked underneath; returns the bottom edge
function orgPlaceDesk({ col, x, y, projectKey, nodes, links }) {
  const desk = col.desk;
  const seats = col.seats.length;
  nodes.push({
    key: `d:${desk.id}`,
    kind: "desk",
    id: desk.id,
    group: desk.group,
    x,
    y,
    ...ORG_NODE.desk,
    label: desk.name || "Desk",
    sub: `${desk.group || "general"} · ${seats} seat${seats === 1 ? "" : "s"}`,
  });
  links.push({ from: projectKey, to: `d:${desk.id}` });
  let seatY = y + ORG_NODE.desk.h + ORG_GAP.y;
  for (const seat of col.seats) {
    nodes.push(orgSeatNode(seat, x, seatY));
    links.push({ from: `d:${desk.id}`, to: `s:${seat.id}` });
    seatY += ORG_NODE.seat.h + ORG_GAP.leaf;
  }
  return Math.max(y + ORG_NODE.desk.h, seatY - ORG_GAP.leaf);
}

// a project box with its row of desks below; returns the block's bottom edge
function orgPlaceProject({ id, project, x, y, nodes, links }) {
  const { cols, width } = orgProjectColumns(project);
  const inner =
    cols.length * ORG_NODE.desk.w + Math.max(0, cols.length - 1) * ORG_GAP.x;
  nodes.push({
    key: `p:${id}`,
    kind: "project",
    id,
    x: x + (width - ORG_NODE.project.w) / 2,
    y,
    ...ORG_NODE.project,
    label: project.name || "Project",
    sub: project.root || "no root set",
  });
  const deskY = y + ORG_NODE.project.h + ORG_GAP.y;
  let cursor = x + (width - inner) / 2;
  let lowest = deskY;
  for (const col of cols) {
    const bottom = orgPlaceDesk({
      col,
      x: cursor,
      y: deskY,
      projectKey: `p:${id}`,
      nodes,
      links,
    });
    lowest = Math.max(lowest, bottom);
    cursor += ORG_NODE.desk.w + ORG_GAP.x;
  }
  return lowest - y;
}

// One top-down chart: organisation root, then a row of projects, desks under each, seats under each desk
function orgLayout() {
  const nodes = [];
  const links = [];
  const projects = Object.entries(org.projects || {});
  const blocks = projects.map(([id, project]) => ({
    id,
    project,
    width: orgProjectColumns(project).width,
  }));
  const rowWidth =
    blocks.reduce((sum, block) => sum + block.width, 0) +
    Math.max(0, blocks.length - 1) * ORG_GAP.x * 2;
  const width = Math.max(rowWidth, ORG_NODE.root.w) + ORG_PAD * 2;
  const rootY = ORG_PAD;
  nodes.push({
    key: "root",
    kind: "root",
    id: "root",
    x: (width - ORG_NODE.root.w) / 2,
    y: rootY,
    ...ORG_NODE.root,
    label: "Organisation",
    sub: `${projects.length} project${projects.length === 1 ? "" : "s"}`,
  });
  const projectY = rootY + ORG_NODE.root.h + ORG_GAP.y;
  let cursor = (width - rowWidth) / 2;
  let height = projectY;
  for (const block of blocks) {
    const placed = orgPlaceProject({ ...block, x: cursor, y: projectY, nodes, links });
    links.push({ from: "root", to: `p:${block.id}` });
    height = Math.max(height, projectY + placed.height);
    cursor += block.width + ORG_GAP.x * 2;
  }
  return { nodes, links, width, height: height + ORG_PAD };
}

function orgLinkPath(from, to) {
  const midY = (from.y + from.h + to.y) / 2;
  const ax = from.x + from.w / 2;
  const ay = from.y + from.h;
  const bx = to.x + to.w / 2;
  const by = to.y;
  return `M${ax} ${ay} C${ax} ${midY} ${bx} ${midY} ${bx} ${by}`;
}

const ORG_ICON = { root: "org", project: "delegate", desk: "folder" };

function orgNodeInner(node) {
  const icon = ORG_ICON[node.kind] || (node.vacant ? "wait-user" : "agent");
  const sub = node.sub || (node.kind === "desk" ? "no group" : "");
  return (
    `<span class="on-ic" style="--tone:${orgTone(node.group)}">${iconSvg(icon)}</span>` +
    `<span class="on-body"><b>${esc(node.label)}</b>` +
    (sub ? `<small>${esc(sub)}</small>` : "") +
    `</span>` +
    (node.group ? `<span class="on-tag">${esc(node.group)}</span>` : "")
  );
}

let orgChartSig = "";

function renderOrgChart() {
  const host = $("#org-projects");
  if (!host) return;
  const chart = orgLayout();
  const sig = JSON.stringify([chart, orgSel]);
  if (sig === orgChartSig) return;
  orgChartSig = sig;
  const index = new Map(chart.nodes.map((node) => [node.key, node]));
  const paths = chart.links
    .map((link) => {
      const from = index.get(link.from);
      const to = index.get(link.to);
      if (!from || !to) return "";
      const on =
        orgSel &&
        ((from.kind === orgSel.kind && from.id === orgSel.id) ||
          (to.kind === orgSel.kind && to.id === orgSel.id));
      return `<path class="org-link${on ? " on" : ""}" d="${orgLinkPath(from, to)}"/>`;
    })
    .join("");
  const tiles = chart.nodes
    .map((node) => {
      const on = orgSel && orgSel.kind === node.kind && orgSel.id === node.id;
      const style = `left:${node.x}px;top:${node.y}px;width:${node.w}px;height:${node.h}px;--tone:${orgTone(node.group)}`;
      return (
        `<button type="button" class="on-node on-${node.kind}${on ? " on" : ""}${node.vacant ? " free" : ""}"` +
        ` data-kind="${node.kind}" data-id="${esc(node.id)}" style="${style}">${orgNodeInner(node)}</button>`
      );
    })
    .join("");
  host.innerHTML =
    `<svg class="org-links" width="${chart.width}" height="${chart.height}" aria-hidden="true">${paths}</svg>` +
    tiles;
  host.style.width = chart.width + "px";
  host.style.height = chart.height + "px";
  applyOrgCam();
}

function applyOrgCam() {
  const canvas = $("#org-canvas");
  if (canvas)
    canvas.style.transform = `translate(${orgCam.x}px, ${orgCam.y}px) scale(${orgCam.k})`;
}

function orgFit() {
  const stage = $("#org-stage");
  const host = $("#org-projects");
  if (!stage || !host) return;
  const width = parseFloat(host.style.width) || 0;
  const height = parseFloat(host.style.height) || 0;
  if (!width || !height) return;
  const pad = 28;
  const k = Math.max(
    0.25,
    Math.min(
      (stage.clientWidth - pad * 2) / width,
      (stage.clientHeight - pad * 2) / height,
      1.15,
    ),
  );
  orgCam = {
    k,
    x: (stage.clientWidth - width * k) / 2,
    y: Math.max(pad, (stage.clientHeight - height * k) / 2),
  };
  applyOrgCam();
}

function orgZoomAt(clientX, clientY, factor) {
  const stage = $("#org-stage");
  if (!stage) return;
  const box = stage.getBoundingClientRect();
  const px = clientX - box.left;
  const py = clientY - box.top;
  const worldX = (px - orgCam.x) / orgCam.k;
  const worldY = (py - orgCam.y) / orgCam.k;
  const k = Math.max(0.25, Math.min(orgCam.k * factor, 3));
  orgCam = { k, x: px - worldX * k, y: py - worldY * k };
  applyOrgCam();
}

function orgZoomBy(mode) {
  const stage = $("#org-stage");
  if (!stage) return;
  if (mode === "fit") {
    orgFit();
    return;
  }
  const box = stage.getBoundingClientRect();
  orgZoomAt(
    box.left + box.width / 2,
    box.top + box.height / 2,
    mode === "in" ? 1.2 : 0.8,
  );
}

// drag anywhere on the stage to pan; the click that ends a drag selects nothing
function orgBindPan(stage, isPanned) {
  let drag = null;
  const stop = () => {
    drag = null;
    window.removeEventListener("pointermove", move);
  };
  const move = (event) => {
    if (!drag) return;
    const dx = event.clientX - drag.x;
    const dy = event.clientY - drag.y;
    if (!isPanned() && Math.abs(dx) + Math.abs(dy) <= 4) return;
    isPanned(true);
    orgCam = { k: drag.cam.k, x: drag.cam.x + dx, y: drag.cam.y + dy };
    applyOrgCam();
  };
  stage.addEventListener("pointerdown", (event) => {
    isPanned(false);
    if (event.pointerType === "mouse" && 0 !== event.button) return;
    drag = { x: event.clientX, y: event.clientY, cam: { ...orgCam } };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop, { once: true });
    window.addEventListener("pointercancel", stop, { once: true });
  });
}

function setupOrgMap() {
  const stage = $("#org-stage");
  const root = $("#org");
  if (!stage || !root || stage.__bound) return;
  stage.__bound = true;
  stage.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      orgZoomAt(event.clientX, event.clientY, Math.exp(-event.deltaY * 0.0016));
    },
    { passive: false },
  );
  let panned = false;
  orgBindPan(stage, (value) => {
    if (value !== undefined) panned = value;
  });
  root.addEventListener("click", (event) => {
    const zoom = event.target.closest(".org-zoom");
    if (zoom) {
      orgZoomBy(zoom.dataset.z);
      return;
    }
    if (!stage.contains(event.target) || panned) return;
    const node = event.target.closest(".on-node, .desk-jump");
    const kind = node && node.dataset.kind;
    const id = node && node.dataset.id;
    const same = orgSel && orgSel.kind === kind && orgSel.id === id;
    orgSel = !node || same || kind === "root" ? null : { kind, id };
    renderOrg();
  });
}

function renderOrgDetail() {
  const box = $("#org-detail");
  const head = $("#org-detail-hd");
  if (!box || !head) return;
  const pick =
    orgSel && orgSel.kind === "project"
      ? (org.projects || {})[orgSel.id]
      : orgSel && orgSel.kind === "desk"
        ? (org.desks || {})[orgSel.id]
        : orgSel && orgSel.kind === "seat"
          ? (org.seats || {})[orgSel.id]
          : null;
  if (orgSel && !pick) orgSel = null;
  const headText = {
    project: "Project",
    desk: "Desk",
    seat: "Seat",
  };
  head.textContent = orgSel ? headText[orgSel.kind] : "New project";
  const body = !orgSel
    ? '<p class="dim">Pick a project, desk or seat on the chart.</p>'
    : orgSel.kind === "project"
      ? orgProjectDetail(pick)
      : orgSel.kind === "desk"
        ? orgDeskDetail(pick)
        : orgSeatDetail(pick);
  box.innerHTML = body + orgNewProjectForm();
}

function orgNewProjectForm() {
  return (
    `<h4>New project</h4><div class="dnew">` +
    `<input id="new-proj-name" placeholder="name">` +
    `<input id="new-proj-desc" placeholder="description">` +
    `<input id="new-proj-root" placeholder="root folder">` +
    `<button id="add-project-btn" type="button">Add project</button></div>`
  );
}

function orgSeatRows(seats) {
  const roles = org.roles || {};
  return seats
    .map((seat) => {
      const role = roles[seat.role] || {};
      return (
        `<div class="seat-row"><span class="role">${esc(role.name || "?")}</span>` +
        `<span class="who">${esc(orgAgentLabel(seat.agent))}</span>` +
        `<button class="del-seat" type="button" data-sid="${esc(seat.id)}" title="remove the seat">×</button></div>`
      );
    })
    .join("");
}

function orgRoleOptions() {
  return Object.values(org.roles || {})
    .map((role) => `<option value="${esc(role.id)}">${esc(role.name)}</option>`)
    .join("");
}

function orgDeskDetail(desk) {
  const seats = orgSeatsOnDesk(desk.id);
  const project = (org.projects || {})[desk.project] || {};
  return (
    `<div class="drow">` +
    `<input class="inline-edit desk-name" data-did="${esc(desk.id)}" ` +
    `value="${escAttr(desk.name || "")}" placeholder="desk name">` +
    `<button class="del-desk" type="button" data-did="${esc(desk.id)}" ` +
    `data-pid="${esc(desk.project || "")}" title="remove the desk">×</button></div>` +
    `<div class="dsub">` +
    `<span class="pill" style="--tone:${orgTone(desk.group)}">` +
    `${esc(desk.group || "no group")}</span>` +
    `<span class="dim">${esc(project.name || "")}</span></div>` +
    `<div class="dseats">` +
    `${orgSeatRows(seats) || '<span class="dim">no seats on this desk</span>'}</div>` +
    `<div class="add-seat-row">` +
    `<select class="new-seat-role" data-did="${esc(desk.id)}" aria-label="role">` +
    `${orgRoleOptions()}</select>` +
    `<button class="add-seat-btn" type="button" data-did="${esc(desk.id)}">` +
    `Add seat</button></div>`
  );
}

function orgSeatDetail(seat) {
  const role = (org.roles || {})[seat.role] || {};
  const desk = (org.desks || {})[seat.desk] || {};
  const perms = (role.permissions || []).join(", ") || "no permissions";
  return (
    `<div class="dsub"><span class="pill" style="--tone:${orgTone(role.group)}">${esc(role.name || "seat")}</span>` +
    `<span class="dim">${esc(desk.name || "")}</span></div>` +
    `<div class="dsub"><span class="dim">agent</span><b>${esc(orgAgentLabel(seat.agent))}</b></div>` +
    `<div class="dsub"><span class="dim">may</span><span>${esc(perms)}</span></div>` +
    `<div class="drow"><button class="del-seat" type="button" data-sid="${esc(seat.id)}">Remove seat</button></div>`
  );
}

function orgTestRows(project) {
  const pid = project.id;
  return (project.tests || [])
    .map(
      (test, index) =>
        `<div class="test-row">` +
        `<span class="test-name">${esc(test.name || "")}</span>` +
        `<span class="test-command dim">${esc(test.command || "")}</span>` +
        `<button class="del-test" type="button" data-pid="${esc(pid)}" ` +
        `data-tidx="${index}">×</button></div>`,
    )
    .join("");
}

function orgLastTestHtml(project) {
  const last = project.last_test;
  if (!last) return "";
  const rows = (last.results || [])
    .map(
      (result) =>
        `<div class="test-res ${result.ok ? "ok" : "bad"}">` +
        `${result.ok ? "✓" : "✗"} ${esc(result.name || "")}</div>`,
    )
    .join("");
  return (
    `<div class="last-result">${last.ok ? "✓" : "✗"} last run` +
    `<div class="test-results">${rows}</div></div>`
  );
}

function orgTaskRows(project) {
  const pid = project.id;
  const roles = org.roles || {};
  return Object.entries(org.tasks || {})
    .filter(([, task]) => task.project === pid)
    .map(([taskId, task]) => {
      const state = task.state || "open";
      const role = roles[task.role] || {};
      const who = task.agent ? ` · ${esc(orgAgentLabel(task.agent))}` : "";
      return (
        `<div class="task-row" data-tid="${esc(taskId)}">` +
        `<span class="task-title">${esc(task.title || "")}</span>` +
        `<span class="badge ${esc(state)}">${esc(state)}</span>` +
        `<span class="dim">${esc(role.name || "")}${who}</span>` +
        `<button class="task-del" type="button" data-tid="${esc(taskId)}" ` +
        `data-pid="${esc(pid)}">×</button></div>`
      );
    })
    .join("");
}

function orgDeskJumps(project) {
  return (project.desks || [])
    .map((deskId) => (org.desks || {})[deskId])
    .filter(Boolean)
    .map((desk) => {
      const seats = orgSeatsOnDesk(desk.id).length;
      return (
        `<button class="desk-jump" type="button" data-kind="desk" ` +
        `data-id="${esc(desk.id)}">${esc(desk.name || "desk")}` +
        `<span class="dim">${seats} seats</span></button>`
      );
    })
    .join("");
}

// Project editor: label, tests and tasks, all under the class names bindOrgEvents handles
function orgProjectDetail(project) {
  const pid = project.id;
  const attr = `data-pid="${esc(pid)}"`;
  return (
    `<div class="drow">` +
    `<input class="inline-edit proj-name" ${attr} ` +
    `value="${escAttr(project.name || "")}" placeholder="project name">` +
    `<button class="del-project" type="button" ${attr} ` +
    `title="remove the project">×</button></div>` +
    `<input class="inline-edit proj-desc" ${attr} ` +
    `value="${escAttr(project.description || "")}" placeholder="description">` +
    `<label class="drow"><span class="dim">root</span>` +
    `<input class="inline-edit proj-root" ${attr} ` +
    `value="${escAttr(project.root || "")}" placeholder="/path/to/project"></label>` +
    `<h4>Checks</h4><div class="tests">` +
    `<div class="tests-list">${orgTestRows(project)}</div>` +
    `<div class="add-test-row">` +
    `<input class="add-test-name" ${attr} placeholder="check name">` +
    `<input class="add-test-cmd" ${attr} placeholder="command">` +
    `<button class="add-test-btn" type="button" ${attr}>Add</button></div>` +
    `<button class="run-tests" type="button" ${attr}>Run checks</button>` +
    `${orgLastTestHtml(project)}</div>` +
    `<h4>Desks</h4><div class="desks">${orgDeskJumps(project)}` +
    `<div class="add-desk-row">` +
    `<input class="new-desk-name" ${attr} placeholder="new desk name">` +
    `<button class="add-desk-btn" type="button" ${attr}>Add desk</button>` +
    `</div></div>` +
    `<h4>Tasks</h4><div class="tasks">` +
    `${orgTaskRows(project) || '<span class="dim">no tasks</span>'}` +
    `<div class="add-task-row">` +
    `<input class="new-task-title" ${attr} placeholder="task title">` +
    `<input class="new-task-text" ${attr} placeholder="task text">` +
    `<select class="new-task-role" ${attr} aria-label="role">` +
    `${orgRoleOptions()}</select>` +
    `<button class="add-task-btn" type="button" ${attr}>Add task</button></div></div>`
  );
}
