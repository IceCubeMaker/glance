// The map's file-operation animations without a browser: web/map.js runs under node against a canvas that records
// what is drawn and a fake /api/fs. A moved file must fly (filled disc on the arc), leave a dashed outline where it
// was, then land with rings and a glowing tile; its old folder is re-listed once, not on every refresh.
//
//     node tests/js_fileops.js
"use strict";
const fs = require("fs"), path = require("path"), vm = require("vm");
const web = path.join(__dirname, "..", "web");

let log = [];
const state = {};
const ctx = new Proxy(state, {
  get: (t, k) => k === "measureText" ? s => ({width: String(s).length * 6})
    : k in t ? t[k] : (...a) => { log.push({fn: k, a, fill: t.fillStyle, stroke: t.strokeStyle, alpha: t.globalAlpha, dash: t._dash}); },
  set: (t, k, v) => { t[k] = v; return true; },
});
state.setLineDash = d => { state._dash = d.length ? d.join(",") : ""; };
state.save = state.restore = state.translate = state.scale = state.rotate = state.setTransform = () => {};
const canvas = {getContext: () => ctx, clientWidth: 1600, clientHeight: 1000, width: 0, height: 0,
  addEventListener() {}, getBoundingClientRect: () => ({left: 0, top: 0}), setPointerCapture() {}};

// the fake disk: a project /p with lib/ and a.txt, which then moves into lib/
let disk = {"@": [{name: "This PC", path: "/", dir: true, used: 1e9}], "/": [{name: "p", dir: true, used: 1e8}],
  "/p": [{name: "lib", dir: true, used: 4e7}, {name: "a.txt", used: 3e7}, {name: "b.txt", used: 3e7}],
  "/p/lib": [{name: "x.py", used: 1e7}]};
const fetched = [];
const sb = {
  console, setTimeout, clearTimeout, setInterval: () => 0, performance, Date, Math, Map, Set, Promise, JSON, String,
  window: {addEventListener() {}, devicePixelRatio: 1},
  document: {documentElement: {}, createElement: () => ({set innerHTML(v) {}, firstChild: {}}), body: {prepend() {}}},
  getComputedStyle: () => ({getPropertyValue: () => "#336699"}),
  ResizeObserver: class { observe() {} },
  requestAnimationFrame: f => setTimeout(() => f(performance.now()), 5),
  Path2D: class { addPath() {} arc() {} rect() {} },
  createPreviews: () => ({draw() {}, want() {}, forget() {}, peek() {}}),
  fetch: async url => {
    const p = decodeURIComponent(url.split("path=")[1].split("&")[0]);
    fetched.push(p);
    return {ok: !!disk[p], json: async () => ({entries: disk[p] || [], error: "no"})};
  },
};
vm.createContext(sb);
vm.runInContext(fs.readFileSync(path.join(web, "icons.js"), "utf8") + "\nthis.ICONS = ICONS;", sb);
vm.runInContext(fs.readFileSync(path.join(web, "map.js"), "utf8") + "\nthis.createMap = createMap;", sb);

let ops = [];
const overlay = () => ({claims: new Map(), anc: new Map(), outlines: new Map(), cursors: [], trails: [], talks: [], fileops: ops});
const map = sb.createMap(canvas, {overlay});
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function frame() { log = []; map.redraw(); await sleep(30); return log; }

let failed = 0;
function check(name, ok) { console.log((ok ? "PASS " : "FAIL ") + name); if (!ok) failed++; }
const C = "#ff8fa3";

(async () => {
  await map.zoomTo("/p", 0);
  await sleep(300);
  check("project tiles drawn", !!map.rectOf("/p/a.txt") && !!map.rectOf("/p/lib"));

  // the agent ran `mv a.txt lib`: what app.js does when the overview brings the operation
  disk["/p"] = [{name: "lib", dir: true, used: 7e7}, {name: "b.txt", used: 3e7}];
  disk["/p/lib"] = [{name: "x.py", used: 1e7}, {name: "a.txt", used: 3e7}];
  ops = [{op: "move", from: "/p/a.txt", to: "/p/lib/a.txt", colour: C, ts: Date.now() / 1000}];
  map.refreshPaths(["/p/a.txt", "/p/lib/a.txt"], ["/p/lib/a.txt"]);
  setTimeout(() => map.reloadPath("/p"), 1800);

  await sleep(500);
  let f = await frame();
  check("in flight: a filled disc in the agent's colour", f.some(c => c.fn === "arc" && c.a[2] === 13) &&
    f.some(c => c.fn === "fill" && c.fill === C));
  check("in flight: the arc", f.some(c => c.fn === "quadraticCurveTo"));
  check("in flight: dashed outline where it was", f.some(c => c.fn === "strokeRect" && c.stroke === C && c.dash === "4,4"));

  await sleep(1300);
  f = await frame();
  check("landed: rings spread", f.some(c => c.fn === "arc" && c.a[2] > 13 && c.a[2] <= 50));
  check("landed: badge", f.some(c => c.fn === "arc" && c.a[2] === 11));
  await sleep(600);
  f = await frame();
  check("moved file has its tile in lib/", !!map.nodeOf("/p/lib/a.txt"));
  check("old tile gone after the re-listing", !map.nodeOf("/p/a.txt"));
  check("landed: the new tile glows", f.some(c => c.fn === "fillRect" && c.fill === C && c.alpha > 0 && c.alpha < 0.36));

  // later overview refreshes still name the vanished /p/a.txt: its folder is listed again once, not again and again
  const before = fetched.filter(p => p === "/p").length;
  for (let i = 0; i < 5; i++) { map.refreshPaths(["/p/a.txt", "/p/lib/a.txt"]); await sleep(100); }
  check("a vanished path is not chased on every refresh", fetched.filter(p => p === "/p").length <= before + 1);

  // a file created later at that same path is picked up again
  disk["/p"].push({name: "a.txt", used: 3e7});
  ops = [{op: "create", from: null, to: "/p/a.txt", colour: C, ts: Date.now() / 1000}];
  map.refreshPaths(["/p/a.txt"], ["/p/a.txt"]);
  await sleep(300);
  f = await frame();
  check("re-created file appears", !!map.nodeOf("/p/a.txt"));
  check("created: rings, no flight", f.some(c => c.fn === "arc" && c.a[2] > 13) && !f.some(c => c.fn === "quadraticCurveTo"));

  ops[0].ts -= 9;
  f = await frame();
  check("after 8 s nothing is drawn", !f.some(c => (/^fill/.test(c.fn) && c.fill === C) || (/^stroke/.test(c.fn) && c.stroke === C)));
  console.log(failed ? failed + " FAILED" : "ALL PASS");
  process.exit(failed ? 1 : 0);
})();
