"""Phone permissions: folder access waiting/errors and Approve/Deny reachability (390x664, touch). Starts no model.

python3 tests/e2e_phone_permissions.py URL OUT STATE_DIR
"""

import json
import os
import shutil
import sys
import tempfile
import time
import urllib.request
import uuid

BASE, OUT, STATE_DIR = sys.argv[1:4]
os.environ["GLANCE_STATE"] = STATE_DIR

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cdp import launch  # noqa: E402
from glance import events  # noqa: E402

fails = []
all_errs = []


def check(name, ok, info=""):
    print(
        ("PASS " if ok else "FAIL ")
        + name
        + (" -- " + str(info) if info and not ok else ""),
        flush=True,
    )
    if not ok:
        fails.append(name)


def touch(p, kind, points):
    p.call(
        "Input.dispatchTouchEvent",
        type=kind,
        touchPoints=[{"x": x, "y": y, "id": i} for i, (x, y) in enumerate(points)],
    )


def tap(p, selector):
    box = p.js(
        """(() => { const e = document.querySelector(%s); if (!e) return null;
        const r = e.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; })()"""
        % json.dumps(selector)
    )
    if not box:
        return False
    touch(p, "touchStart", [box])
    time.sleep(0.04)
    touch(p, "touchEnd", [])
    time.sleep(0.12)
    return True


def post_json(url, body):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-Glance": "1"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def overview_item(sid):
    with urllib.request.urlopen(BASE + "/api/overview", timeout=15) as r:
        return next((x for x in json.loads(r.read()) if x["id"] == sid), None)


def collect_errs(p):
    all_errs.extend(p.js("window.__errs || []") or [])


def no_hscroll(p):
    return p.js("document.documentElement.scrollWidth <= window.innerWidth")


WAIT_RO = """(() => {
    const b = document.querySelector('#selpanel [data-m="ro"]');
    const all = Array.from(document.querySelectorAll('#selpanel [data-m]'));
    const small = Array.from(document.querySelectorAll('#selpanel small'))
        .some(e => e.textContent.indexOf('checking the folder') !== -1 && e.getClientRects().length > 0);
    return !!(b && b.classList.contains('wait') && all.length === 3 && all.every(x => x.disabled) && small);
})()"""

RO_ON = """(() => {
    const b = document.querySelector('#selpanel [data-m="ro"]');
    return !!(b && !b.disabled && !b.classList.contains('wait') && b.classList.contains('on')
        && document.querySelectorAll('#selpanel [data-m]:disabled').length === 0);
})()"""

RW_ON = """(() => {
    const b = document.querySelector('#selpanel [data-m="rw"]');
    return !!(b && !b.disabled && !b.classList.contains('wait') && b.classList.contains('on')
        && document.querySelectorAll('#selpanel [data-m]:disabled').length === 0);
})()"""

TIMEOUT_MSG = """(() => {
    const e = document.querySelector('#selpanel .err');
    return !!(e && e.getClientRects().length > 0
        && e.textContent.indexOf('glance did not answer, try again') !== -1);
})()"""

WAIT_STILL = """(() => {
    const all = Array.from(document.querySelectorAll('#selpanel [data-m]'));
    const small = Array.from(document.querySelectorAll('#selpanel .waitmsg'))
        .some(e => e.textContent.indexOf('still checking ' + %s + '…') !== -1 && e.getClientRects().length > 0);
    return all.length === 3 && all.every(x => x.disabled) && small;
})()"""


def test_access(p):
    FOLDER = tempfile.mkdtemp(prefix="glance-perm-folder-")
    with open(os.path.join(FOLDER, "a.txt"), "w") as f:
        f.write("hello\n")
    sid = post_json(
        BASE + "/api/run",
        {"provider": "claude-code", "model": "haiku", "title": "phone-access"},
    )["session"]
    p.call("Page.navigate", url=BASE + "/?session=" + sid)
    ready = p.wait(
        "!!(window.glanceMap && window.glanceMap.nodeOf('/') && window.glanceMap.nodeOf('/').children)",
        30,
    )
    check("map loads for an idle agent session", ready)
    if not ready:
        return
    sel = p.js("window.glanceMap.select(%s).then(() => true)" % json.dumps(FOLDER))
    check(
        "selecting the temp folder opens its access panel",
        bool(sel)
        and p.js(
            "!document.getElementById('selpanel').hidden && !!document.querySelector('#selpanel [data-m=\"ro\"]')"
        ),
    )

    # 1. slow server: one request, visible waiting state across redraws
    p.js("""(() => {
        window.__grantCalls = 0;
        window.__origFetch = window.fetch;
        window.fetch = function(url, opts) {
            const u = typeof url === 'string' ? url : (url && url.url) || '';
            if (u.indexOf('/api/grants') !== -1) {
                window.__grantCalls++;
                return new Promise(resolve => setTimeout(() => resolve(window.__origFetch.call(window, url, opts)), 3000));
            }
            return window.__origFetch.apply(window, arguments);
        };
        return true;
    })()""")
    t0 = time.time()
    check("tap Read on the panel", tap(p, '#selpanel [data-m="ro"]'))
    quick = p.wait(WAIT_RO, 0.5)
    dt = round(time.time() - t0, 3)
    check(
        "waiting state shows within 0.5 s of tapping Read", quick, "elapsed %.3fs" % dt
    )
    tap(p, '#selpanel [data-m="ro"]')
    tap(p, '#selpanel [data-m="ro"]')
    time.sleep(max(0, t0 + 2.5 - time.time()))
    check(
        "waiting state is still there after 2.5 s (past the 2 s redraw)",
        p.js(WAIT_RO),
        p.js("document.getElementById('selpanel').innerText"),
    )
    done = p.wait(RO_ON, 20)
    calls = p.js("window.__grantCalls")
    check("only one /api/grants request was sent", calls == 1, calls)
    check(
        "afterwards Read is on and buttons are enabled again",
        done,
        p.js("document.getElementById('selpanel').innerText"),
    )
    item = overview_item(sid)
    grants = (item or {}).get("grants") or []
    check(
        "/api/overview shows the Read grant",
        any(
            g.get("path") == os.path.realpath(FOLDER) and g.get("mode") == "ro"
            for g in grants
        ),
        grants,
    )
    check("no horizontal scroll after granting Read", no_hscroll(p))
    collect_errs(p)

    # 2. lost connection: error is shown and survives the redraws
    p.js("""(() => {
        window.fetch = function(url, opts) {
            const u = typeof url === 'string' ? url : (url && url.url) || '';
            if (u.indexOf('/api/grants') !== -1) return Promise.reject(new TypeError('Failed to fetch'));
            return window.__origFetch.apply(window, arguments);
        };
        return true;
    })()""")
    check("tap Read + write with no connection", tap(p, '#selpanel [data-m="rw"]'))
    ERR_MSG = """(() => {
        const e = document.querySelector('#selpanel .err');
        return !!(e && e.getClientRects().length > 0 && e.textContent.indexOf('no connection to glance, try again') !== -1);
    })()"""
    check(
        "lost connection message appears on the panel",
        p.wait(ERR_MSG, 2),
        p.js("document.getElementById('selpanel').innerText"),
    )
    time.sleep(3)
    check(
        "lost connection message is still there after 3 s",
        p.js(ERR_MSG),
        p.js("document.getElementById('selpanel').innerText"),
    )
    check(
        "buttons are enabled again after the failed request",
        p.js(
            "document.querySelectorAll('#selpanel [data-m]:disabled').length === 0 && !document.querySelector('#selpanel .wait')"
        ),
    )
    check("no horizontal scroll after connection error", no_hscroll(p))
    collect_errs(p)

    # 3. a request that never answers: timeout message and buttons work again;
    #    while it runs, another folder shows disabled buttons + "still checking"
    OTHER = tempfile.mkdtemp(prefix="glance-perm-other-")
    p.js("""(() => {
        window.__origTimeout = window.AbortSignal.timeout;
        window.AbortSignal.timeout = ms => window.__origTimeout(Math.min(ms, 2000));
        window.fetch = function(url, opts) {
            const u = typeof url === 'string' ? url : (url && url.url) || '';
            if (u.indexOf('/api/grants') !== -1) {
                return new Promise((resolve, reject) => {
                    const sig = opts && opts.signal;
                    if (sig && sig.aborted) { reject(sig.reason); return; }
                    if (sig) sig.addEventListener('abort', () => reject(sig.reason), {once: true});
                });
            }
            return window.__origFetch.apply(window, arguments);
        };
        return true;
    })()""")
    check(
        "tap Read + write with an unanswered request", tap(p, '#selpanel [data-m="rw"]')
    )
    check(
        "waiting state for the unanswered request",
        p.wait(
            """(() => {
            const b = document.querySelector('#selpanel [data-m="rw"]');
            return !!(b && b.classList.contains('wait') && b.disabled
                && document.querySelectorAll('#selpanel [data-m]:disabled').length === 3);
        })()""",
            0.5,
        ),
    )
    p.js("window.glanceMap.select(%s).then(() => true)" % json.dumps(OTHER))
    still = p.wait(WAIT_STILL % json.dumps(os.path.basename(FOLDER)), 1)
    check(
        "selecting another folder while checking shows disabled buttons and 'still checking NAME…'",
        still,
        p.js("document.getElementById('selpanel').innerText"),
    )
    check("no horizontal scroll while still checking", no_hscroll(p))
    p.js("window.glanceMap.select(%s).then(() => true)" % json.dumps(FOLDER))
    check(
        "timed-out request shows the timeout message",
        p.wait(TIMEOUT_MSG, 4),
        p.js("document.getElementById('selpanel').innerText"),
    )
    check(
        "buttons are enabled again after the timeout",
        p.js("document.querySelectorAll('#selpanel [data-m]:disabled').length === 0"),
    )
    check("no horizontal scroll after timeout", no_hscroll(p))
    collect_errs(p)

    # 4. server saved the grant but the answer failed: refreshSoon shows the truth
    p.js("""(() => {
        window.AbortSignal.timeout = window.__origTimeout;
        window.fetch = function(url, opts) {
            const u = typeof url === 'string' ? url : (url && url.url) || '';
            if (u.indexOf('/api/grants') !== -1) {
                return window.__origFetch.apply(window, arguments).then(
                    () => { throw new TypeError('Failed to fetch'); });
            }
            return window.__origFetch.apply(window, arguments);
        };
        return true;
    })()""")
    check("tap Read + write on a lost answer", tap(p, '#selpanel [data-m="rw"]'))
    check(
        "refreshSoon shows the saved grant after the failed answer",
        p.wait(RW_ON, 4),
        p.js("document.getElementById('selpanel').innerText"),
    )
    collect_errs(p)
    p.js("window.fetch = window.__origFetch, true")
    shutil.rmtree(OTHER, ignore_errors=True)
    shutil.rmtree(FOLDER, ignore_errors=True)


def make_gate_session(title, cmd):
    sid = "phone-gate-" + uuid.uuid4().hex[:8]
    staging = tempfile.mkdtemp(prefix="glance-stage-")
    try:
        os.environ["GLANCE_STATE"] = staging
        s = events.create(
            {"title": title, "provider": "claude-code", "model": "haiku", "grants": []},
            sid,
        )
        s.emit("start")
        s.emit("gate", "start", id="g1", target=cmd, detail="deletes files")
    finally:
        os.environ["GLANCE_STATE"] = STATE_DIR
    os.makedirs(os.path.join(STATE_DIR, "sessions"), exist_ok=True)
    os.rename(
        os.path.join(staging, "sessions", sid), os.path.join(STATE_DIR, "sessions", sid)
    )
    shutil.rmtree(staging, ignore_errors=True)
    return sid


def card_fits(p):
    return p.js("""(() => {
        const out = {vw: window.innerWidth, vh: window.innerHeight};
        const card = document.getElementById('attention').getBoundingClientRect();
        out.card = [card.left, card.top, card.right, card.bottom];
        for (const d of ['approve', 'deny']) {
            const b = document.querySelector('#attention [data-d="' + d + '"]');
            if (!b) { out[d] = {inside: false, hit: false, h: 0}; continue; }
            const r = b.getBoundingClientRect();
            const el = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
            out[d] = {inside: r.left >= 0 && r.top >= 0 && r.right <= window.innerWidth && r.bottom <= window.innerHeight,
                      hit: !!(el && (el === b || b.contains(el))), h: r.height, rect: [r.left, r.top, r.width, r.height]};
        }
        return out;
    })()""")


def err_fits(p):
    return p.js("""(() => {
        const e = document.querySelector('#attention .err');
        if (!e) return {exists: false};
        const r = e.getBoundingClientRect();
        const el = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        return {exists: true, text: e.textContent,
                rect: [r.left, r.top, r.right, r.bottom],
                inside: r.left >= 0 && r.top >= 0 && r.right <= window.innerWidth && r.bottom <= window.innerHeight,
                hit: !!(el && (el === e || e.contains(el)))};
    })()""")


def gate_end_decision(sid):
    path = os.path.join(STATE_DIR, "sessions", sid, "events.jsonl")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        for line in f:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if (
                ev.get("kind") == "gate"
                and ev.get("phase") == "end"
                and ev.get("id") == "g1"
            ):
                return (ev.get("data") or {}).get("decision")
    return None


QUESTION = (
    "Which of these fixes should I apply to the failing permissions test? "
    "Please pick the option that keeps the phone layout usable on small screens, "
    "and note that the answer is recorded in the session log so you can change your mind "
    "later if the harness behaves differently than expected."
)
ASK_OPTIONS = [
    ("yes/no", ["yes", "no"]),
    (
        "6 long labels",
        [
            (
                "Apply fix %d to the attention card layout and verify every viewport and the drawer"
                % i
            )[:70]
            for i in range(1, 7)
        ],
    ),
    (
        "12 medium labels",
        [
            ("Choice %02d: keep the question readable on small screens" % i)[:30]
            for i in range(1, 13)
        ],
    ),
]
GATE_COMMANDS = [
    ("short command", "rm -rf /tmp/one"),
    (
        "40-path rm -rf",
        "rm -rf "
        + " ".join(
            "/home/user/projects/work/folder-%02d/subfolder-%02d/file.txt" % (i, i)
            for i in range(40)
        ),
    ),
    ("400-letter word without spaces", "rm -rf /tmp/" + "a" * 400),
]


def make_ask_session(title, question, options):
    sid = "phone-ask-" + uuid.uuid4().hex[:8]
    staging = tempfile.mkdtemp(prefix="glance-stage-")
    try:
        os.environ["GLANCE_STATE"] = staging
        s = events.create(
            {"title": title, "provider": "claude-code", "model": "haiku", "grants": []},
            sid,
        )
        s.emit("start")
        s.emit(
            "ask",
            "start",
            id="a1",
            icon="wait-user",
            detail=question,
            data={"options": options},
        )
    finally:
        os.environ["GLANCE_STATE"] = STATE_DIR
    os.makedirs(os.path.join(STATE_DIR, "sessions"), exist_ok=True)
    os.rename(
        os.path.join(staging, "sessions", sid), os.path.join(STATE_DIR, "sessions", sid)
    )
    shutil.rmtree(staging, ignore_errors=True)
    return sid


def ask_end_answer(sid):
    path = os.path.join(STATE_DIR, "sessions", sid, "events.jsonl")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        for line in f:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if (
                ev.get("kind") == "ask"
                and ev.get("phase") == "end"
                and ev.get("id") == "a1"
            ):
                return (ev.get("data") or {}).get("answer")
    return None


def ask_what(p):
    return p.js("""(() => {
        const box = document.getElementById('attention');
        const w = box.querySelector('.what');
        const b = w.querySelector('b');
        const r = w.getBoundingClientRect();
        const cs = getComputedStyle(b);
        const lh = parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.35;
        return {w: r.width, h: r.height, lh: lh, lines: Math.floor((w.clientHeight + 2) / lh),
                fully: w.scrollHeight <= w.clientHeight + 2,
                scrollX: w.scrollWidth - w.clientWidth, text: b.textContent};
    })()""")


def ask_reach(p):
    return p.js("""(() => {
        const box = document.getElementById('attention');
        const btns = box.querySelector('.btns');
        const br = btns.getBoundingClientRect();
        const cr = box.getBoundingClientRect();
        const out = {controls: [], btnsW: br.width, card: [cr.left, cr.top, cr.right, cr.bottom],
                     noHScroll: document.documentElement.scrollWidth <= window.innerWidth,
                     cardNoHScroll: box.scrollWidth <= box.clientWidth + 2};
        for (const c of Array.from(btns.querySelectorAll('button, input'))) {
            c.scrollIntoView({block: 'nearest'});
            const r = c.getBoundingClientRect();
            const b = btns.getBoundingClientRect();
            const el = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
            out.controls.push({
                text: c.textContent || c.placeholder,
                inside: r.left >= -1 && r.top >= -1 && r.right <= window.innerWidth + 1
                        && r.bottom <= window.innerHeight + 1,
                inBtns: r.top >= b.top - 1 && r.bottom <= b.bottom + 1,
                hit: !!(el && (el === c || c.contains(el))),
                w: r.width, h: r.height, noWrapOverflow: c.scrollWidth <= c.clientWidth + 2,
            });
        }
        return out;
    })()""")


def set_view(p, width, height, mobile):
    p.call(
        "Emulation.setDeviceMetricsOverride",
        width=width,
        height=height,
        deviceScaleFactor=2 if mobile else 1,
        mobile=mobile,
    )
    p.call(
        "Emulation.setTouchEmulationEnabled",
        enabled=mobile,
        **({"maxTouchPoints": 5} if mobile else {}),
    )


def test_ask_view(p, label, width, height, mobile, drawer_open):
    set_view(p, width, height, mobile)
    for opt_label, options in ASK_OPTIONS:
        sid = make_ask_session("ask " + label + " " + opt_label, QUESTION, options)
        p.call("Page.navigate", url=BASE + "/?session=" + sid)
        shown = p.wait(
            "(() => { const b = document.getElementById('attention');"
            " return !!(b && !b.hidden && b.querySelector('.what b')); })()",
            15,
        )
        tag = label + " / " + opt_label
        check("ask card shown: " + tag, shown)
        if not shown:
            collect_errs(p)
            continue
        if drawer_open:
            p.js("document.body.classList.add('drawer-open'), true")
        time.sleep(0.2)
        q = ask_what(p)
        check(
            "question at least 200px wide and readable: " + tag,
            q["w"] >= 200
            and (q["fully"] or q["lines"] >= 3)
            and q["scrollX"] <= 2
            and q["text"] == QUESTION,
            q,
        )
        r = ask_reach(p)
        check(
            "every option, input and send reachable and hit: " + tag,
            len(r["controls"]) == len(options) + 2
            and all(
                c["inside"]
                and c["inBtns"]
                and c["hit"]
                and c["noWrapOverflow"]
                and c["w"] <= r["btnsW"] + 1
                for c in r["controls"]
            ),
            r,
        )
        check(
            "ask card inside viewport, no horizontal scroll: " + tag,
            r["card"][0] >= -1
            and r["card"][1] >= 0
            and r["card"][2] <= width + 1
            and r["card"][3] <= height
            and r["noHScroll"]
            and r["cardNoHScroll"],
            r,
        )
        if mobile and opt_label == "12 medium labels":
            answer = options[-1]
            p.js(
                "document.querySelector('#attention [data-a=%s]').scrollIntoView({block: 'nearest'}), true"
                % json.dumps(answer)
            )
            tap(p, "#attention [data-a=%s]" % json.dumps(answer))
            ended = None
            for _ in range(30):
                ended = ask_end_answer(sid)
                if ended is not None:
                    break
                time.sleep(0.2)
            check(
                "tapping an option at phone size writes ask end with that answer",
                ended == answer,
                ended,
            )
        collect_errs(p)


def trigger_error(p):
    p.js("""(() => {
        window.__origFetch = window.fetch;
        window.fetch = function(url, opts) {
            const u = typeof url === 'string' ? url : (url && url.url) || '';
            if (u.indexOf('/api/answer') !== -1) return Promise.resolve(new Response(
                JSON.stringify({error: 'simulated refusal from server'}),
                {status: 409, headers: {'Content-Type': 'application/json'}}));
            return window.__origFetch.apply(window, arguments);
        };
        document.querySelector('#attention [data-d="approve"]').click();
        return true;
    })()""")
    ok = p.wait("!!document.querySelector('#attention .err')", 3)
    p.js("window.fetch = window.__origFetch, true")
    return ok


def test_gate_view(p, label, width, height, mobile, drawer_open):
    set_view(p, width, height, mobile)
    for cmd_label, cmd in GATE_COMMANDS:
        sid = make_gate_session("gate " + label + " " + cmd_label, cmd)
        p.call("Page.navigate", url=BASE + "/?session=" + sid)
        shown = p.wait(
            "(() => { const b = document.getElementById('attention');"
            " return !!(b && !b.hidden && b.querySelector('[data-d=\"approve\"]')) })()",
            15,
        )
        tag = label + " / " + cmd_label
        check("gate card shown: " + tag, shown)
        if not shown:
            collect_errs(p)
            continue
        if drawer_open:
            p.js("document.body.classList.add('drawer-open'), true")
        time.sleep(0.2)
        cf = card_fits(p)
        check(
            "gate buttons visible without scrolling: " + tag,
            cf["approve"]["inside"]
            and cf["approve"]["hit"]
            and cf["deny"]["inside"]
            and cf["deny"]["hit"]
            and (not mobile or (cf["approve"]["h"] >= 44 and cf["deny"]["h"] >= 44)),
            cf,
        )
        check(
            "gate card without error inside viewport: " + tag,
            cf["card"][0] >= -1
            and cf["card"][1] >= 0
            and cf["card"][2] <= width + 1
            and cf["card"][3] <= height
            and no_hscroll(p),
            cf["card"],
        )
        check("gate error shown: " + tag, trigger_error(p))
        ef = err_fits(p)
        cf = card_fits(p)
        check(
            "gate error and buttons visible without scrolling: " + tag,
            ef["exists"]
            and ef["inside"]
            and ef["hit"]
            and cf["approve"]["inside"]
            and cf["approve"]["hit"]
            and cf["deny"]["inside"]
            and cf["deny"]["hit"],
            {"err": ef, "card": cf},
        )
        check(
            "gate card with error inside viewport: " + tag,
            cf["card"][0] >= -1
            and cf["card"][1] >= 0
            and cf["card"][2] <= width + 1
            and cf["card"][3] <= height
            and no_hscroll(p),
            cf["card"],
        )
        collect_errs(p)


def test_gate_card(p):
    long_paths = "rm -rf " + " ".join(
        "/home/user/projects/work/folder-%02d/subfolder-%02d/file.txt" % (i, i)
        for i in range(40)
    )
    long_word = "rm -rf /tmp/" + "a" * 400
    cases = [
        ("short command", "rm -rf /tmp/one", "approve"),
        ("40-path rm -rf", long_paths, "deny"),
        ("400-letter word without spaces", long_word, "approve"),
    ]
    for label, cmd, decision in cases:
        sid = make_gate_session("gate " + label, cmd)
        p.call("Page.navigate", url=BASE + "/?session=" + sid)
        shown = p.wait(
            "(() => { const b = document.getElementById('attention');"
            " return !!(b && !b.hidden && b.querySelector('[data-d=\"approve\"]')) })()",
            15,
        )
        check("card shown: " + label, shown)
        if not shown:
            collect_errs(p)
            continue
        time.sleep(0.3)
        info = card_fits(p)
        check(
            "both buttons inside the viewport and hit by elementFromPoint: " + label,
            info["approve"]["inside"]
            and info["approve"]["hit"]
            and info["deny"]["inside"]
            and info["deny"]["hit"],
            info,
        )
        check(
            "buttons at least 44px high: " + label,
            info["approve"]["h"] >= 44 and info["deny"]["h"] >= 44,
            info,
        )
        check(
            "card inside the viewport: " + label,
            info["card"][0] >= -1
            and info["card"][1] >= 0
            and info["card"][2] <= info["vw"] + 1
            and info["card"][3] <= info["vh"],
            info["card"],
        )

        if label == "40-path rm -rf":
            # failed requests (HTTP refusal and dropped connection), then a real retry
            p.js("""(() => {
                window.__origFetch = window.fetch;
                window.__answerMode = 'http';
                window.fetch = function(url, opts) {
                    const u = typeof url === 'string' ? url : (url && url.url) || '';
                    if (u.indexOf('/api/answer') !== -1) {
                        return new Promise((resolve, reject) => setTimeout(() => {
                            if (window.__answerMode === 'reject') reject(new TypeError('Failed to fetch'));
                            else resolve(new Response(JSON.stringify({error: 'simulated refusal from server'}),
                                {status: 409, headers: {'Content-Type': 'application/json'}}));
                        }, 400));
                    }
                    return window.__origFetch.apply(window, arguments);
                };
                return true;
            })()""")
            tap(p, '#attention [data-d="approve"]')
            check(
                "buttons disabled while the answer is being sent",
                p.js(
                    "Array.from(document.querySelectorAll('#attention button')).length === 2 &&"
                    " Array.from(document.querySelectorAll('#attention button')).every(b => b.disabled)"
                ),
            )
            ok_err = p.wait(
                """(() => {
                const e = document.querySelector('#attention .err');
                if (!e || !e.textContent.includes('simulated refusal from server')) return false;
                const cs = getComputedStyle(e).color;
                const probe = document.createElement('div');
                probe.style.color = 'var(--error)';
                document.body.appendChild(probe);
                const want = getComputedStyle(probe).color;
                probe.remove();
                return cs === want && e.getClientRects().length > 0;
            })()""",
                3,
            )
            check(
                "server refusal shows the reason in var(--error) colour",
                ok_err,
                p.js(
                    "(() => { const e = document.querySelector('#attention .err'); return e && [e.textContent, getComputedStyle(e).color]; })()"
                ),
            )
            check(
                "buttons enabled again after refusal",
                p.js(
                    "!document.querySelector('#attention [data-d=\"approve\"]').disabled &&"
                    " !document.querySelector('#attention [data-d=\"deny\"]').disabled"
                ),
            )
            check(
                "error sits between .what and .btns",
                p.js("""(() => { const e = document.querySelector('#attention .err');
                    return !!(e && e.previousElementSibling && e.previousElementSibling.classList.contains('what')
                        && e.nextElementSibling && e.nextElementSibling.classList.contains('btns')); })()"""),
            )
            ef = err_fits(p)
            cf = card_fits(p)
            check(
                "error fully inside the viewport and hit by elementFromPoint: 40-path refusal",
                ef["exists"] and ef["inside"] and ef["hit"],
                ef,
            )
            check(
                "both buttons inside the viewport and hit by elementFromPoint: 40-path refusal",
                cf["approve"]["inside"]
                and cf["approve"]["hit"]
                and cf["deny"]["inside"]
                and cf["deny"]["hit"],
                cf,
            )
            check(
                "no gate end written after refusal",
                gate_end_decision(sid) is None,
                gate_end_decision(sid),
            )

            p.js("window.__answerMode = 'reject', true")
            tap(p, '#attention [data-d="deny"]')
            check(
                "dropped connection on answer shows its reason too",
                p.wait(
                    """(() => {
                const e = document.querySelector('#attention .err');
                return !!(e && e.textContent.includes('no connection to glance, try again'));
            })()""",
                    3,
                ),
                p.js("document.getElementById('attention').innerText"),
            )
            check(
                "buttons enabled again after dropped connection",
                p.js(
                    "!document.querySelector('#attention [data-d=\"approve\"]').disabled &&"
                    " !document.querySelector('#attention [data-d=\"deny\"]').disabled"
                ),
            )
            ef = err_fits(p)
            cf = card_fits(p)
            check(
                "error fully inside the viewport and hit by elementFromPoint: 40-path dropped connection",
                ef["exists"] and ef["inside"] and ef["hit"],
                ef,
            )
            check(
                "both buttons inside the viewport and hit by elementFromPoint: 40-path dropped connection",
                cf["approve"]["inside"]
                and cf["approve"]["hit"]
                and cf["deny"]["inside"]
                and cf["deny"]["hit"],
                cf,
            )
            p.js("window.fetch = window.__origFetch, true")

        tap(p, '#attention [data-d="%s"]' % decision)
        ended = False
        for _ in range(30):
            if gate_end_decision(sid) == decision:
                ended = True
                break
            time.sleep(0.2)
        check(
            "tapping %s writes gate end with that decision (%s)" % (decision, label),
            ended,
            gate_end_decision(sid),
        )
        check(
            "card closes after %s (%s)" % (decision, label),
            p.wait("document.getElementById('attention').hidden", 5),
        )
        check("no horizontal scroll on gate card: " + label, no_hscroll(p))
        collect_errs(p)


def test_desktop_gate(p):
    p.call(
        "Emulation.setDeviceMetricsOverride",
        width=1600,
        height=1000,
        deviceScaleFactor=1,
        mobile=False,
    )
    p.call("Emulation.setTouchEmulationEnabled", enabled=False)
    long_paths = "rm -rf " + " ".join(
        "/home/user/projects/work/folder-%02d/subfolder-%02d/file.txt" % (i, i)
        for i in range(40)
    )
    sid = make_gate_session("desktop gate", long_paths)
    p.call("Page.navigate", url=BASE + "/?session=" + sid)
    shown = p.wait(
        "(() => { const b = document.getElementById('attention');"
        " return !!(b && !b.hidden && b.querySelector('[data-d=\"approve\"]')) })()",
        15,
    )
    check("desktop card shown at 1600x1000", shown)
    if not shown:
        collect_errs(p)
        return
    time.sleep(0.3)
    before = p.js("""(() => { const r = document.querySelector('#attention .what').getBoundingClientRect();
        return [r.left, r.top, r.width, r.height]; })()""")
    p.js("""(() => {
        window.__origFetch = window.fetch;
        window.fetch = function(url, opts) {
            const u = typeof url === 'string' ? url : (url && url.url) || '';
            if (u.indexOf('/api/answer') !== -1) return Promise.resolve(new Response(
                JSON.stringify({error: 'simulated refusal from server'}),
                {status: 409, headers: {'Content-Type': 'application/json'}}));
            return window.__origFetch.apply(window, arguments);
        };
        document.querySelector('#attention [data-d="approve"]').click();
        return true;
    })()""")
    ok_err = p.wait("!!document.querySelector('#attention .err')", 3)
    check("desktop failed answer shows the error", ok_err)
    after = p.js("""(() => { const r = document.querySelector('#attention .what').getBoundingClientRect();
        const b = document.querySelector('#attention .btns').getBoundingClientRect();
        return [r.left, r.top, r.width, r.height, b.top, b.bottom]; })()""")
    ef = err_fits(p)
    cf = card_fits(p)
    check(
        "desktop error fully inside the viewport and hit by elementFromPoint",
        ef["exists"] and ef["inside"] and ef["hit"],
        ef,
    )
    check(
        "desktop both buttons inside the viewport and hit by elementFromPoint",
        cf["approve"]["inside"]
        and cf["approve"]["hit"]
        and cf["deny"]["inside"]
        and cf["deny"]["hit"],
        cf,
    )
    check(
        "desktop error does not squeeze .what (card stays a row)",
        abs(after[0] - before[0]) <= 2
        and abs(after[2] - before[2]) <= 2
        and after[1] <= after[4]
        and after[3] > 0,
        {"before": before, "after": after},
    )
    check(
        "desktop card inside the viewport",
        cf["card"][0] >= -1
        and cf["card"][1] >= 0
        and cf["card"][2] <= cf["vw"] + 1
        and cf["card"][3] <= cf["vh"],
        cf["card"],
    )
    check("no horizontal scroll on desktop gate card", no_hscroll(p))
    collect_errs(p)


def drawer_rect(p):
    return p.js("""(() => {
        const d = document.getElementById('drawer');
        const r = d.getBoundingClientRect();
        return {hidden: d.hidden, left: r.left, right: r.right, width: r.width,
                open: document.body.classList.contains('drawer-open')};
    })()""")


def open_drawer(p):
    p.js(
        "document.body.classList.add('drawer-open'),"
        " document.getElementById('drawer').hidden = false, true"
    )
    time.sleep(0.2)


def test_desktop_drawer(p):
    for width, height in [(1600, 1000), (1100, 700), (800, 700)]:
        set_view(p, width, height, False)
        size_tag = "%dx%d with drawer open" % (width, height)
        for opt_label, options in ASK_OPTIONS:
            sid = make_ask_session(
                "drawer ask " + size_tag + " " + opt_label, QUESTION, options
            )
            p.call("Page.navigate", url=BASE + "/?session=" + sid)
            shown = p.wait(
                "(() => { const b = document.getElementById('attention');"
                " return !!(b && !b.hidden && b.querySelector('.what b')); })()",
                15,
            )
            tag = "ask (%s) at %s" % (opt_label, size_tag)
            check("drawer position: card shown: " + tag, shown)
            if not shown:
                collect_errs(p)
                continue
            open_drawer(p)
            dr = drawer_rect(p)
            r = ask_reach(p)
            if width == 1600:
                check(
                    "ask card right edge <= drawer left edge: " + tag,
                    dr["open"]
                    and not dr["hidden"]
                    and dr["width"] > 0
                    and r["card"][2] <= dr["left"] + 1,
                    {"card": r["card"], "drawer": dr},
                )
            else:
                check(
                    "ask card inside window and buttons reachable: " + tag,
                    r["card"][0] >= -1
                    and r["card"][1] >= 0
                    and r["card"][2] <= width + 1
                    and r["card"][3] <= height
                    and len(r["controls"]) == len(options) + 2
                    and all(
                        c["inside"] and c["inBtns"] and c["hit"] and c["noWrapOverflow"]
                        for c in r["controls"]
                    )
                    and r["noHScroll"]
                    and r["cardNoHScroll"],
                    {"card": r["card"], "controls": r["controls"], "drawer": dr},
                )
            collect_errs(p)
        for cmd_label, cmd in GATE_COMMANDS[:2]:
            sid = make_gate_session("drawer gate " + size_tag + " " + cmd_label, cmd)
            p.call("Page.navigate", url=BASE + "/?session=" + sid)
            shown = p.wait(
                "(() => { const b = document.getElementById('attention');"
                " return !!(b && !b.hidden && b.querySelector('[data-d=\"approve\"]')) })()",
                15,
            )
            tag = "Approve (%s) at %s" % (cmd_label, size_tag)
            check("drawer position: card shown: " + tag, shown)
            if not shown:
                collect_errs(p)
                continue
            open_drawer(p)
            dr = drawer_rect(p)
            cf = card_fits(p)
            if width == 1600:
                check(
                    "Approve card right edge <= drawer left edge: " + tag,
                    dr["open"]
                    and not dr["hidden"]
                    and dr["width"] > 0
                    and cf["card"][2] <= dr["left"] + 1,
                    {"card": cf["card"], "drawer": dr},
                )
            else:
                check(
                    "Approve card inside window and buttons reachable: " + tag,
                    cf["card"][0] >= -1
                    and cf["card"][1] >= 0
                    and cf["card"][2] <= width + 1
                    and cf["card"][3] <= height
                    and cf["approve"]["inside"]
                    and cf["approve"]["hit"]
                    and cf["deny"]["inside"]
                    and cf["deny"]["hit"]
                    and no_hscroll(p),
                    {"card": cf, "drawer": dr},
                )
            collect_errs(p)


def main():
    chrome, p = launch(OUT)
    try:
        p.call(
            "Emulation.setDeviceMetricsOverride",
            width=390,
            height=664,
            deviceScaleFactor=2,
            mobile=True,
        )
        p.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
        p.call(
            "Page.addScriptToEvaluateOnNewDocument",
            source="window.__errs = []; window.addEventListener('error', e => window.__errs.push(String(e.message)));"
            " window.addEventListener('unhandledrejection', e => window.__errs.push('unhandled: ' + String(e.reason)));",
        )
        try:
            test_access(p)
        except Exception as e:
            check("folder access checks ran without an exception", False, repr(e))
        try:
            test_gate_card(p)
        except Exception as e:
            check("gate card checks ran without an exception", False, repr(e))
        try:
            test_desktop_gate(p)
        except Exception as e:
            check("desktop gate checks ran without an exception", False, repr(e))
        try:
            test_desktop_drawer(p)
        except Exception as e:
            check(
                "desktop drawer position checks ran without an exception",
                False,
                repr(e),
            )
        try:
            test_ask_view(p, "phone 390x664", 390, 664, True, False)
            test_ask_view(p, "desktop 1100x700", 1100, 700, False, False)
            test_ask_view(p, "desktop 1600x1000", 1600, 1000, False, False)
            test_ask_view(p, "desktop 1100x700 drawer-open", 1100, 700, False, True)
            test_ask_view(p, "desktop 1600x1000 drawer-open", 1600, 1000, False, True)
            test_gate_view(p, "phone 390x664", 390, 664, True, False)
            test_gate_view(p, "desktop 1100x700", 1100, 700, False, False)
            test_gate_view(p, "desktop 1600x1000", 1600, 1000, False, False)
            test_gate_view(p, "desktop 1100x700 drawer-open", 1100, 700, False, True)
            test_gate_view(p, "desktop 1600x1000 drawer-open", 1600, 1000, False, True)
        except Exception as e:
            check("new layout checks ran without an exception", False, repr(e))
        check("no page errors across all pages", all_errs == [], all_errs)
    finally:
        chrome.kill()
    print("ALL PASS" if not fails else "%d check(s) failed" % len(fails))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
