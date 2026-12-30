// What agents need from you, and how they work without you: the request card (shared by the big card and the
// "Needs you" list of all agents), the "never ask me" setting and the schedule editor. Uses app.js's helpers.

// ---------- one request: a question, a one-way command, or access ----------
function requestHtml(n) {
  const d = n.data || {};
  if (n.kind === "ask") {
    return {what: `<b>${esc(n.detail)}</b>`,
      btns: (d.options || []).map(o => `<button data-a="${esc(o)}">${esc(o)}</button>`).join("") + `<input placeholder="answer…"><button data-send>send</button>`};
  }
  if (d.request === "access") {
    const want = m => (d.mode === m ? "yes" : "");
    return {what: `<b>wants to ${d.mode === "rw" ? "read and change" : "read"} this</b><code>${esc(n.target)}</code><span class="why">${esc(n.detail)}</span>`,
      btns: `<button class="${want("ro")}" data-d="approve" data-mode="ro">Read</button><button class="${want("rw")}" data-d="approve" data-mode="rw">Read + write</button>
        <button class="no" data-d="deny">Deny</button>`};
  }
  return {what: `<b>${esc(n.detail || "one-way door")}</b><code>${esc(n.target)}</code>${d.request === "command" ? `<span class="why">runs once, with your full rights</span>` : ""}`,
    btns: `<button class="yes" data-d="approve">${iconSvg("done")}Approve</button><button class="no" data-d="deny">${iconSvg("error")}Deny</button>`};
}

// the buttons of one request in `box`; while an answer is sent they are off, a failure is shown above them
function wireRequest(box, sid, n) {
  const ctl = () => box.querySelectorAll(".btns button, .btns input");
  const send = async payload => {
    ctl().forEach(b => { b.disabled = true; });
    box.querySelectorAll(".err").forEach(e => e.remove());
    const r = await post("/api/answer", Object.assign({session: sid, id: n.id}, payload));
    if (r.ok) { refreshSoon(); return; }
    ctl().forEach(b => { b.disabled = false; });
    const err = document.createElement("p");
    err.className = "err";
    err.textContent = r.data.error || "could not send the answer (" + r.status + ")";
    box.querySelector(".btns").before(err);
  };
  box.querySelectorAll("[data-d]").forEach(b => b.onclick = () => send(Object.assign({decision: b.dataset.d}, b.dataset.mode ? {mode: b.dataset.mode} : {})));
  box.querySelectorAll("[data-a]").forEach(b => b.onclick = () => send({answer: b.dataset.a}));
  const inp = box.querySelector(".btns input");
  if (inp) {
    const go = () => inp.value.trim() && send({answer: inp.value.trim()});
    box.querySelector("[data-send]").onclick = go;
    inp.onkeydown = e => { if (e.key === "Enter" && !e.isComposing) go(); };
  }
}

// ---------- "Needs you": the requests of every agent, oldest first ----------
function renderNeeds() {
  const all = [].concat(...OV.map(s => (s.needs || []).map(n => ({s, n})))).sort((a, b) => a.n.ts - b.n.ts);
  const badge = $("#menu-badge");
  badge.hidden = !all.length;
  badge.textContent = all.length;
  document.title = (all.length ? `(${all.length}) ` : "") + "glance";
  const box = $("#needs");
  box.hidden = !all.length;
  box.querySelector(".ph").textContent = `Needs you (${all.length})`;
  const list = box.querySelector("ul"), have = new Map([...list.children].map(li => [li.dataset.key, li]));
  for (const {s, n} of all) {   // cards stay as they are, so a half-typed answer survives the redraws
    const key = s.id + "/" + n.id;
    if (have.delete(key)) continue;
    const li = document.createElement("li"), h = requestHtml(n);
    li.dataset.key = key;
    li.style.setProperty("--c", colourOf(s));
    li.innerHTML = `<button class="who" title="show this agent"><span class="sw"></span>${esc(s.title || s.id)}</button><div class="what">${h.what}</div><div class="btns">${h.btns}</div>`;
    li.querySelector(".who").onclick = () => { document.body.classList.remove("agents-open"); switchSession(s.id); };
    wireRequest(li, s.id, n);
    list.append(li);
  }
  if (have.size) {
    have.forEach(li => li.remove());
    list.classList.add("moved");
    clearTimeout(renderNeeds.t);
    renderNeeds.t = setTimeout(() => list.classList.remove("moved"), 500);
  }
}

// ---------- settings: never ask me, schedule ----------
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
let schedEdit = null;   // the schedule being edited: {session, id?, text, kind, …}; the agent panel is not redrawn meanwhile

function scheduleText(c) {
  if (c.kind === "daily") return `every day at ${c.time}`;
  if (c.kind === "weekly") return `${c.days.map(d => DAYS[d]).join(", ")} at ${c.time}`;
  if (c.kind === "every") return c.hours === 1 ? "every hour" : `every ${c.hours} hours`;
  return "once, " + new Date(c.at).toLocaleString([], {dateStyle: "medium", timeStyle: "short"});
}
const nextText = c => !c.on ? "off" : c.due ? "waits until the agent is free" : c.next
  ? "next " + new Date(c.next * 1000).toLocaleString([], {weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"}) : "";

function settingsHtml(s) {
  const e = schedEdit && schedEdit.session === s.id ? schedEdit : null;
  const rows = (s.schedules || []).map((c, i) => `<li data-s="${i}" class="${c.on ? "" : "off"}"><input type="checkbox" class="on" ${c.on ? "checked" : ""} aria-label="on or off">
      <button class="edit" title="change it"><b>${esc(scheduleText(c))}</b><span>${esc(c.text)}</span><small>${esc(nextText(c))}</small></button><button class="rm" title="remove">✕</button></li>`).join("");
  const kinds = [["daily", "Every day"], ["weekly", "On some days"], ["every", "Every few hours"], ["once", "Once"]];
  const form = e ? `<form class="sched-form">
      <textarea rows="2" name="text" placeholder="What should it do?">${esc(e.text || "")}</textarea>
      <select name="kind" aria-label="how often">${kinds.map(([k, l]) => `<option value="${k}" ${e.kind === k ? "selected" : ""}>${l}</option>`).join("")}</select>
      ${e.kind === "weekly" ? `<div class="days">${DAYS.map((d, i) => `<button type="button" data-day="${i}" class="${(e.days || []).includes(i) ? "on" : ""}" aria-pressed="${(e.days || []).includes(i)}">${d}</button>`).join("")}</div>` : ""}
      ${e.kind === "daily" || e.kind === "weekly" ? `<label>Time <input type="time" name="time" value="${esc(e.time || "08:00")}"></label>` : ""}
      ${e.kind === "every" ? `<label>Hours between runs <input type="number" name="hours" min="1" max="168" value="${esc(e.hours || 6)}"></label>` : ""}
      ${e.kind === "once" ? `<label>When <input type="datetime-local" name="at" value="${esc(e.at || "")}"></label>` : ""}
      ${e.err ? `<p class="err">${esc(e.err)}</p>` : ""}
      <div class="btns"><button type="button" data-cancel>Cancel</button><button class="yes">Save</button></div></form>`
    : `<button class="sched-new">+ Schedule</button>`;
  return `<label class="alone"><input type="checkbox" ${s.no_questions ? "checked" : ""}><span>Never ask me<small>It decides itself. Commands that can't be undone and access it doesn't have are refused.</small></span></label>
    <div class="tasks-hd">Schedule</div>${rows ? `<ul class="scheds">${rows}</ul>` : ""}${form}`;
}

function wireSettings(box, s) {
  const redraw = () => renderAgentPanel(true);
  const alone = box.querySelector(".alone input");
  alone.onchange = async () => {
    const r = await post("/api/agent", {session: s.id, no_questions: alone.checked});
    if (!r.ok) { flash(r.data.error || "could not save"); alone.checked = !alone.checked; return; }
    s.no_questions = alone.checked;
    refreshSoon();
  };
  const store = async list => {
    const r = await post("/api/schedules", {session: s.id, schedules: list});
    if (r.ok) s.schedules = r.data.schedules;
    return r;
  };
  box.querySelectorAll(".scheds li").forEach(li => {
    const i = +li.dataset.s, all = s.schedules;
    li.querySelector(".on").onchange = async e => {
      const r = await store(all.map((c, j) => j === i ? Object.assign({}, c, {on: e.target.checked}) : c));
      if (!r.ok) flash(r.data.error || "could not save");
      redraw();
    };
    li.querySelector(".rm").onclick = async () => {
      const r = await store(all.filter((c, j) => j !== i));
      if (!r.ok) flash(r.data.error || "could not remove it");
      redraw();
    };
    li.querySelector(".edit").onclick = () => { schedEdit = Object.assign({}, all[i], {session: s.id}); redraw(); };
  });
  const add = box.querySelector(".sched-new");
  if (add) add.onclick = () => { schedEdit = {session: s.id, kind: "daily", time: "08:00", on: true}; redraw(); box.querySelector(".sched-form textarea").focus(); };
  const f = box.querySelector(".sched-form");
  if (!f) return;
  const read = () => {
    schedEdit.text = f.text.value;
    if (f.time) schedEdit.time = f.time.value;
    if (f.hours) schedEdit.hours = Number(f.hours.value);
    if (f.at) schedEdit.at = f.at.value;
  };
  f.kind.onchange = () => { read(); schedEdit.kind = f.kind.value; schedEdit.err = ""; redraw(); };
  f.querySelectorAll("[data-day]").forEach(b => b.onclick = () => {
    read();
    const d = +b.dataset.day, days = schedEdit.days || [];
    schedEdit.days = days.includes(d) ? days.filter(x => x !== d) : days.concat([d]);
    redraw();
  });
  f.querySelector("[data-cancel]").onclick = () => { schedEdit = null; redraw(); };
  f.onsubmit = async e => {
    e.preventDefault();
    read();
    const mine = Object.assign({}, schedEdit);
    delete mine.session; delete mine.err;
    if (mine.kind === "once") mine.on = true;   // choosing a new moment switches it on again
    const list = s.schedules || [], known = list.some(c => c.id === mine.id);
    const save = f.querySelector(".yes");
    save.disabled = true;
    const r = await store(known ? list.map(c => c.id === mine.id ? mine : c) : list.concat([mine]));
    if (r.ok) schedEdit = null; else schedEdit.err = r.data.error || "could not save";
    redraw();
  };
}
