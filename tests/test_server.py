import http.client
import json
import os
import pathlib
import re
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = cls.tmp.name
        from glance import events, server

        if hasattr(events, "_session_state"):
            lock, sessions = events._session_state()
            with lock:
                sessions.clear()
        else:
            events._sessions.clear()
        cls.events, cls.server = events, server
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"X-Glance": "1", "Content-Type": "application/json"}
        h.update(headers or {})
        data = (
            raw
            if raw is not None
            else (json.dumps(body).encode() if body is not None else None)
        )
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.status, r.read()
        c.close()
        return out

    def session(self):
        s = self.events.create({"title": "t", "root": self.tmp.name})
        s.emit("start")
        return s

    def test_file_read_and_write_api(self):
        import urllib.parse

        q = urllib.parse.quote
        proj = pathlib.Path(self.tmp.name) / "proj"
        proj.mkdir(exist_ok=True)
        f = proj / "note.txt"
        f.write_text("one\ntwo\n")
        st, body = self.req("GET", "/api/file?path=" + q(str(f)) + "&root=" + q(str(proj)))
        self.assertEqual(st, 200, body[:200])
        self.assertEqual(json.loads(body)["content"], "one\ntwo\n")
        big = proj / "big.txt"
        big.write_text("x" * 100000)
        st, body = self.req("GET", "/api/file?path=" + q(str(big)))
        self.assertEqual(st, 200, body[:200])
        self.assertEqual(len(json.loads(body)["content"]), 100000)
        outside_root = pathlib.Path(self.tmp.name) / "sessions"
        st, _ = self.req("GET", "/api/file?path=" + q(str(f)) + "&root=" + q(str(outside_root)))
        self.assertEqual(st, 403)
        st, body = self.req(
            "POST", "/api/fsop",
            {"op": "write", "path": str(f), "root": str(proj), "content": "changed\n"},
        )
        self.assertEqual(st, 200, body[:200])
        self.assertEqual(f.read_text(), "changed\n")
        escape = pathlib.Path(self.tmp.name) / "escape.txt"
        st, _ = self.req(
            "POST", "/api/fsop",
            {"op": "write", "path": str(escape), "root": str(proj), "content": "x"},
        )
        self.assertEqual(st, 409)
        binf = proj / "b.dat"
        binf.write_bytes(b"\x00\x00")
        st, _ = self.req("GET", "/api/file?path=" + q(str(binf)))
        self.assertEqual(st, 409)

    def test_say_emits_user_event(self):
        from glance import agent

        sid = self.session().id

        class FakeRunner:
            busy = False

            def say(self, text, free=False):
                return True

            def stop(self):
                pass

        agent.runners[sid] = FakeRunner()
        try:
            st, body = self.req("POST", "/api/say", {"session": sid, "text": "do the thing"})
            self.assertEqual(st, 200, body[:200])
            users = [
                e for e in self.events.get(sid).events
                if e.get("kind") == "say" and e.get("agent") == "user"
            ]
            self.assertEqual(len(users), 1)
            self.assertEqual(users[0]["detail"], "do the thing")
        finally:
            agent.runners.pop(sid, None)

    def test_say_busy_rejected_without_user_event(self):
        from glance import agent

        sid = self.session().id

        class BusyRunner:
            busy = True

            def say(self, text, free=False):
                return "the agent is still working"

            def stop(self):
                pass

        agent.runners[sid] = BusyRunner()
        before = len(self.events.get(sid).events)
        try:
            st, _ = self.req("POST", "/api/say", {"session": sid, "text": "wait"})
            self.assertEqual(st, 409)
            self.assertEqual(len(self.events.get(sid).events), before)
        finally:
            agent.runners.pop(sid, None)

    def test_static_assets_served(self):
        """Core web assets referenced by index.html must be served (not 404)."""
        for path in ("/web/map.js", "/web/style.css", "/web/app.js", "/web/icons.js"):
            status, body = self.req("GET", path)
            self.assertEqual(status, 200, f"{path} returned {status}")
            self.assertTrue(len(body) > 100, f"{path} body too small")

    def test_overview_endpoint_returns_200(self):
        """Overview must not crash (regression: agent.runners refactor broke it)."""
        status, body = self.req("GET", "/api/overview")
        self.assertEqual(status, 200, f"/api/overview returned {status}: {body[:200]}")
        data = json.loads(body)
        self.assertIsInstance(data, list)

    def test_host_and_origin_checked(self):
        """DNS rebinding: a page on another name pointing at 127.0.0.1 must not reach the API."""
        ok = "127.0.0.1:%d" % self.port
        self.assertEqual(self.req("GET", "/api/sessions", headers={"Host": ok})[0], 200)
        self.assertEqual(
            self.req(
                "GET", "/api/sessions", headers={"Host": "localhost:%d" % self.port}
            )[0],
            200,
        )
        self.assertEqual(
            self.req("GET", "/api/sessions", headers={"Host": "evil.com"})[0], 403
        )
        self.assertEqual(
            self.req("GET", "/api/sessions", headers={"Host": "127.0.0.1:1"})[0], 403
        )
        self.assertEqual(
            self.req(
                "POST",
                "/api/run",
                {"root": "/tmp", "provider": "x", "prompt": "y"},
                headers={"Host": "evil.com:%d" % self.port},
            )[0],
            403,
        )
        self.assertEqual(
            self.req(
                "POST",
                "/api/answer",
                {},
                headers={"Host": ok, "Origin": "http://evil.com"},
            )[0],
            403,
        )
        self.assertEqual(
            self.req(
                "POST",
                "/api/answer",
                {},
                headers={"Host": ok, "Origin": "http://" + ok},
            )[0],
            404,
        )

    def test_preview_of_a_bad_path_answers(self):
        """The map's "+N more" tile has a NUL in its path: the preview must answer, not kill the handler."""
        import urllib.parse

        status, body = self.req(
            "GET",
            "/api/preview?path=" + urllib.parse.quote(self.tmp.name + "/\x00more"),
        )
        self.assertEqual(status, 400)
        self.assertIn(b"error", body)

    def test_folder_picker_api(self):
        base = pathlib.Path(self.tmp.name, "pick")
        (base / "alpha" / ".git").mkdir(parents=True)
        (base / "beta").mkdir()
        (base / ".dot").mkdir()
        (base / "file.txt").write_text("x")
        code, body = self.req("GET", "/api/dirs?path=" + str(base))
        d = json.loads(body)
        self.assertEqual(code, 200)
        self.assertEqual([e["name"] for e in d["entries"]], ["alpha", "beta"])
        self.assertEqual([e["git"] for e in d["entries"]], [True, False])
        self.assertEqual(d["parent"], str(base.parent))
        self.assertTrue(any(s["label"] == "Home" for s in d["shortcuts"]))
        d = json.loads(self.req("GET", "/api/dirs?hidden=1&path=" + str(base))[1])
        self.assertIn(".dot", [e["name"] for e in d["entries"]])
        self.assertEqual(self.req("GET", "/api/dirs?path=/nonexistent/x")[0], 404)
        # protected folders never list, and never show up as entries
        ssh = pathlib.Path(os.path.expanduser("~/.ssh"))
        if ssh.is_dir():
            self.assertEqual(self.req("GET", "/api/dirs?path=" + str(ssh))[0], 403)
            code, body = self.req(
                "GET", "/api/dirs?hidden=1"
            )  # the real home, incl. its network mounts
            self.assertEqual(code, 200, body)
            self.assertNotIn(".ssh", [e["name"] for e in json.loads(body)["entries"]])
        ok = json.loads(self.req("GET", "/api/checkroot?path=" + str(base / "beta"))[1])
        self.assertEqual(ok, {"ok": True, "path": str((base / "beta").resolve())})
        bad = json.loads(self.req("GET", "/api/checkroot?path=/etc")[1])
        self.assertFalse(bad["ok"])
        self.assertIn("system folder", bad["error"])
        self.assertEqual(
            self.req("GET", "/api/dirs", headers={"Host": "evil.com"})[0], 403
        )

    def test_folder_picker_never_hangs_on_network_mounts(self):
        """sshfs/autofs mounts in ~: listed without probing; a dead folder times out in 4 s."""
        from glance import tools

        base = pathlib.Path(self.tmp.name, "nm")
        (base / "net").mkdir(parents=True)
        (base / "local").mkdir()
        real = tools.net_mounts
        tools.net_mounts = lambda: {str(base / "net")}
        try:
            d = json.loads(self.req("GET", "/api/dirs?path=" + str(base))[1])
            self.assertEqual(
                {e["name"]: e.get("net", False) for e in d["entries"]},
                {"local": False, "net": True},
            )
            bad = json.loads(
                self.req("GET", "/api/checkroot?path=" + str(base / "net" / "x"))[1]
            )
            self.assertIn("network mount", bad["error"])
        finally:
            tools.net_mounts = real
        # a folder whose listing hangs answers 504 after the time limit instead of blocking
        import time as _t

        real_scandir = os.scandir
        os.scandir = lambda p: (_t.sleep(6), real_scandir(p))[1]
        try:
            t0 = _t.time()
            code, body = self.req("GET", "/api/dirs?path=" + str(base))
        finally:
            os.scandir = real_scandir
        self.assertEqual(code, 504)
        self.assertLess(_t.time() - t0, 5.5)

    def test_fs_and_overview(self):
        base = pathlib.Path(self.tmp.name, "fsv")
        (base / "d").mkdir(parents=True)
        (base / "f.txt").write_text("hello")
        d = json.loads(self.req("GET", "/api/fs?path=" + str(base))[1])
        names = {e["name"]: e for e in d["entries"]}
        self.assertTrue(names["d"]["dir"])
        self.assertEqual(names["d"]["n"], 0)
        self.assertEqual(names["f.txt"]["size"], 5)
        root = json.loads(self.req("GET", "/api/fs?path=/")[1])
        self.assertIn("nix", [e["name"] for e in root["entries"]])
        ssh = os.path.expanduser("~/.ssh")
        if os.path.isdir(ssh):
            self.assertEqual(self.req("GET", "/api/fs?path=" + ssh)[0], 403)
        s = self.session()
        s.meta["grants"] = [{"path": str(base), "mode": "rw"}]
        s.emit("write", "start", id="w1", target="f.txt")
        s.emit("write", "end", id="w1", exit=0, data={"new": True})
        ov = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}
        item = ov[s.id]
        self.assertEqual(item["grants"], [{"path": str(base), "mode": "rw"}])
        self.assertEqual(
            item["touched"][-1]["path"], os.path.join(self.tmp.name, "f.txt")
        )
        self.assertTrue(item["touched"][-1]["new"])
        self.assertEqual(
            self.req("POST", "/api/grants", {"session": s.id, "grants": []})[0], 409
        )  # not running here

    def test_overview_uses_recorded_paths(self):
        """An agent started from the map has no root: its footsteps come from the absolute path recorded at the time,
        not from its relative target resolved against / (that put its dot and footsteps nowhere)."""
        work = pathlib.Path(self.tmp.name, "work")
        work.mkdir(exist_ok=True)
        s = self.events.create({"title": "t", "root": None, "grants": []})
        s.emit("start")
        s.emit(
            "explore",
            "start",
            id="r1",
            target="src/a.py",
            path=str(work / "src" / "a.py"),
        )
        s.emit("explore", "end", id="r1", exit=0)
        item = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}[
            s.id
        ]
        self.assertEqual(item["touched"][-1]["path"], str(work / "src" / "a.py"))

    def test_overview_lists_running_subagents(self):
        """A subagent shows where it works and what it does, so the map can hang it on its parent."""
        work = pathlib.Path(self.tmp.name, "subs")
        s = self.events.create({"title": "t", "root": str(work)})
        s.emit("start")
        s.emit(
            "delegate",
            "start",
            id="d1",
            target="write the parser",
            data={"agent": "worker-d1", "role": "worker"},
        )
        s.emit(
            "write",
            "start",
            id="w1",
            agent="worker-d1",
            icon="write",
            target="p.py",
            path=str(work / "p.py"),
        )
        s.emit(
            "review",
            "start",
            id="d2",
            target="check it",
            data={"agent": "review-d2", "role": "review"},
        )
        s.emit("review", "end", id="d2", exit=0)
        s.emit(
            "delegate",
            "start",
            id="d3",
            target="old one",
            data={"agent": "worker-d3", "role": "worker"},
        )
        s.emit("delegate", "end", id="d3", exit=0)
        s.events[-1]["ts"] -= 60  # reported back a minute ago: gone from the map
        item = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}[
            s.id
        ]
        subs = {x["id"]: x for x in item["subagents"]}
        self.assertEqual(set(subs), {"worker-d1", "review-d2"})
        self.assertEqual(
            (
                subs["worker-d1"]["path"],
                subs["worker-d1"]["icon"],
                subs["worker-d1"]["active"],
            ),
            (str(work / "p.py"), "write", True),
        )
        self.assertEqual(
            (subs["review-d2"]["role"], subs["review-d2"]["active"]), ("review", False)
        )

    def test_overview_shows_commands_and_their_programs(self):
        """A running command (and one that just ended) with the programs it runs and where they are, for the map."""
        import shutil

        s = self.session()
        s.meta["commands"] = {"default": "ask", "programs": {"ls": "allow"}}
        s.emit("run", "start", id="c1", target="ls -la && python3 x.py")
        s.emit(
            "explore", "start", id="r1", target="a.py", path="/x/a.py"
        )  # a file read is not a command
        s.emit("run", "start", id="c0", target="git status")
        s.emit("run", "end", id="c0", exit=0)
        item = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}[
            s.id
        ]
        cmds = {c["cmd"]: c for c in item["commands"]}
        self.assertEqual(set(cmds), {"ls -la && python3 x.py", "git status"})
        self.assertEqual(
            [p["name"] for p in cmds["ls -la && python3 x.py"]["programs"]],
            ["ls", "python3"],
        )
        self.assertEqual(
            cmds["ls -la && python3 x.py"]["programs"][0]["path"], shutil.which("ls")
        )
        self.assertEqual(
            (cmds["git status"]["exit"], cmds["ls -la && python3 x.py"]["end"]),
            (0, None),
        )
        self.assertEqual(
            item["command_rules"], {"default": "ask", "programs": {"ls": "allow"}}
        )

    def test_overview_shows_what_the_agent_sees(self):
        s = self.session()
        s.emit("explore", "start", id="l1", target="shots/a.png", path="/x/shots/a.png")
        item = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}[
            s.id
        ]
        self.assertEqual(
            (item["seeing"]["kind"], item["seeing"]["url"]),
            ("image", "/api/raw?path=/x/shots/a.png"),
        )
        (s.dir / "seen").mkdir()
        (s.dir / "seen" / "ab12-3.png").write_bytes(b"\x89PNG fake")
        s.emit("explore", "start", id="l2", target="screen: this")
        s.emit("explore", "end", id="l2", exit=0, data={"seen": "ab12-3.png"})
        item = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}[
            s.id
        ]
        self.assertEqual(item["seeing"]["kind"], "screen")
        code, body = self.req("GET", item["seeing"]["url"])
        self.assertEqual((code, body), (200, b"\x89PNG fake"))
        for bad in ("../meta.json", "ab12-3.png/..", "x.png"):
            self.assertEqual(
                self.req("GET", "/api/seen?session=%s&name=%s" % (s.id, bad))[0], 404
            )

    def test_groups_and_asleep(self):
        s = self.session()
        self.assertEqual(
            json.loads(
                self.req(
                    "POST", "/api/group", {"session": s.id, "group": "  ops   team "}
                )[1]
            ),
            {"group": "ops team"},
        )
        s.emit("done", exit=0)
        item = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}[
            s.id
        ]
        self.assertEqual(
            (item["group"], item["asleep"], item["sleep_until"]),
            ("ops team", True, None),
        )
        s.emit("start")
        s.emit(
            "wait-model",
            "start",
            id="p1",
            icon="wait-host",
            data={"until": 1e10},
            detail="usage limit",
        )  # resting
        item = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}[
            s.id
        ]
        self.assertEqual((item["asleep"], item["sleep_until"]), (True, 1e10))
        self.assertEqual(
            json.loads(
                self.req("POST", "/api/group", {"session": s.id, "group": ""})[1]
            ),
            {"group": ""},
        )
        self.assertEqual(
            self.req("POST", "/api/group", {"session": s.id, "group": 3})[0], 400
        )

    def test_overview_file_ops(self):
        """Moves, copies and creations by commands (and created files) are listed for the map to animate."""
        root = pathlib.Path(self.tmp.name, "ops")
        (root / "lib").mkdir(parents=True)
        (root / "lib" / "a.py").write_text(
            "x"
        )  # after `mv a.py lib`: it is inside lib now
        s = self.events.create({"title": "t", "root": str(root)})
        s.emit("start")
        s.emit("run", "start", id="c1", target="mv a.py lib && mkdir -p docs")
        s.emit("run", "end", id="c1", exit=0)
        s.emit("run", "start", id="c2", target="cp b.py c.py")
        s.emit("run", "end", id="c2", exit=1)  # failed: nothing moved
        s.emit("run", "start", id="c3", target="mv x y")  # still running
        s.emit("write", "start", id="w1", target="new.md")
        s.emit("write", "end", id="w1", exit=0, data={"new": True})
        item = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}[
            s.id
        ]
        ops = [(o["op"], o["from"], o["to"]) for o in item["fileops"]]
        self.assertEqual(
            ops,
            [
                ("move", str(root / "a.py"), str(root / "lib" / "a.py")),
                ("create", None, str(root / "docs")),
                ("create", None, str(root / "new.md")),
            ],
        )
        self.assertIn(str(root / "lib" / "a.py"), [t["path"] for t in item["touched"]])

    def test_overview_file_op_outside_grants_keeps_agent_where_it_works(self):
        """A copy staged in the sandbox scratch outside its grants (`cp tests /tmp/base`) is flown there on
        the map, but the agent's cursor and footsteps stay on the file it works on: it never jumps to /tmp."""
        from glance import agent

        base = pathlib.Path(self.tmp.name, "scratchtest")
        base.mkdir(exist_ok=True)
        scratch = pathlib.Path(self.tmp.name, "elsewhere", "copy.py")
        s = self.events.create(
            {
                "title": "t",
                "root": str(base),
                "grants": [{"path": str(base), "mode": "rw"}],
            }
        )
        s.emit("start")

        class Runner:
            busy, waiting_user = True, False

        agent.runners[s.id] = Runner()
        try:
            s.emit("write", "start", id="w1", target="a.py")
            s.emit("run", "start", id="c1", target="cp a.py %s" % scratch)
            s.emit("run", "end", id="c1", exit=0)
            item = {
                x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])
            }[s.id]
            self.assertEqual([o["to"] for o in item["fileops"]], [str(scratch)])
            self.assertEqual([t["path"] for t in item["touched"]], [str(base / "a.py")])
            self.assertEqual(item["cursor"], str(base / "a.py"))
        finally:
            agent.runners.pop(s.id, None)

    def test_overview_relative_paths_of_grants_only_session(self):
        """A grants-only session (no root, like one started from New): its relative targets land in the folder the
        running agent works in, not under /, so its badge and footsteps sit on the files it really touches."""
        from glance import agent

        base = pathlib.Path(self.tmp.name, "gonly")
        (base / "web").mkdir(parents=True)
        s = self.events.create(
            {"title": "g", "grants": [{"path": str(base), "mode": "rw"}]}
        )
        s.emit("start")

        class Runner:
            busy, waiting_user = True, False

            def workdir(self):
                return str(base)

        agent.runners[s.id] = Runner()
        try:
            s.emit("explore", "start", id="r1", target="web/map.js")
            s.emit("write", "start", id="w1", target="web/app.js")
            s.emit("write", "end", id="w1", exit=0, data={"new": False})
            item = {
                x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])
            }[s.id]
            self.assertEqual(
                [t["path"] for t in item["touched"]],
                [str(base / "web/map.js"), str(base / "web/app.js")],
            )
            self.assertEqual(item["cursor"], str(base / "web/app.js"))
            self.assertIn(
                str(base),
                [
                    w["data"]["root"]
                    for w in self.server._write_events()
                    if w["session"] == s.id
                ],
            )
            self.assertIsNone(item["thought"])  # nothing said or thought yet
            s.emit("think", detail="first idea")
            s.emit("say", detail="Reading the map code now.")
            item = {
                x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])
            }[s.id]
            self.assertEqual(
                (item["thought"]["kind"], item["thought"]["text"]),
                ("say", "Reading the map code now."),
            )
            s.emit("think", detail="x" * 5000)
            item = {
                x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])
            }[s.id]
            self.assertEqual(
                (item["thought"]["kind"], len(item["thought"]["text"])), ("think", 1200)
            )
            self.assertNotEqual(
                item["action"], "think"
            )  # thinking is not an action on the map
        finally:
            agent.runners.pop(s.id, None)
        # glance restarted (no runner): the footsteps stay where they were
        item = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}[
            s.id
        ]
        self.assertEqual(
            [t["path"] for t in item["touched"]],
            [str(base / "web/map.js"), str(base / "web/app.js")],
        )
        s.emit("done")
        item = {x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])}[
            s.id
        ]
        self.assertIsNone(item["thought"])  # finished: no bubble

    def test_agent_icon_follows_what_it_does(self):
        """Tools take milliseconds and the model seconds: while the model works on an action the agent shows that
        action, not the waiting dots; a long wait, or one before anything was done this turn, shows it thinking."""
        from glance import agent

        s = self.events.create({"title": "icon", "root": self.tmp.name})
        s.emit("start")

        class Runner:
            busy, waiting_user = True, False

            def workdir(self):
                return self.tmp

        agent.runners[s.id] = Runner()
        act = lambda: {
            x["id"]: x for x in json.loads(self.req("GET", "/api/overview")[1])
        }[s.id]["action"]
        try:
            s.emit("wait-model", "start", id="m1", icon="wait-model")
            self.assertEqual(act(), "think")  # nothing done yet this turn
            s.emit("wait-model", "end", id="m1", exit=0)
            s.emit("test", "start", id="t1", target="python3 -m unittest", icon="test")
            self.assertEqual(act(), "test")  # running it
            s.emit("test", "end", id="t1", exit=0)
            s.emit("wait-model", "start", id="m2", icon="wait-model")
            self.assertEqual(act(), "test")  # the model reads the test result
            s.events[-1]["ts"] -= 9
            s.emit(
                "think", detail="hmm"
            )  # (also a new event, so the overview is recomputed)
            self.assertEqual(act(), "think")  # a long wait is thinking
            s.emit("wait-model", "end", id="m2", exit=0)
            s.emit("explore", "start", id="e1", target="a.py")
            s.emit("explore", "end", id="e1", exit=0)
            s.emit("wait-model", "start", id="m3", icon="wait-model")
            self.assertEqual(act(), "explore")
            s.emit("wait-model", "end", id="m3", exit=0)
            s.emit("done")
            s.emit("wait-model", "start", id="m4", icon="wait-model")  # the next turn
            self.assertEqual(act(), "think")
        finally:
            agent.runners.pop(s.id, None)

    def test_overview_survives_a_non_text_target(self):
        """A weak model once passed the schema itself ({"type": "string"}) as a path: the overview went 500 and the
        whole page stayed empty. Targets are stored as text, also when an old log has them otherwise."""
        s = self.session()
        s.emit("explore", "start", id="x1", target={"type": "string"})
        s.emit("explore", "end", id="x1", exit=1)
        self.assertIsInstance(s.events[-2]["target"], str)
        with open(s.dir / "events.jsonl", "a") as f:  # as written by an older glance
            f.write(
                json.dumps(
                    {
                        "seq": len(s.events) + 1,
                        "ts": 1.0,
                        "session": s.id,
                        "agent": "main",
                        "kind": "explore",
                        "phase": "start",
                        "id": "x2",
                        "icon": "explore",
                        "target": {"type": "string"},
                    }
                )
                + "\n"
            )
        self.events._sessions.clear()
        st, body = self.req("GET", "/api/overview")
        self.assertEqual(st, 200, body[:200])
        self.assertIn(s.id, [x["id"] for x in json.loads(body)])
        self.assertTrue(
            all(
                isinstance(e.get("target", ""), str)
                for e in self.events.get(s.id).events
            )
        )

    def test_sizes_match_du(self):
        """Tiles are sized by disk usage; a folder's measured total equals du's."""
        import subprocess, time as _t
        from glance import fsview

        fsview.CACHE = pathlib.Path(self.tmp.name, "sizes.json")
        base = pathlib.Path(self.tmp.name, "du")
        (base / "a" / "b").mkdir(parents=True)
        (base / "a" / "big.bin").write_bytes(b"x" * 300000)
        (base / "a" / "b" / "s.txt").write_text("hi")
        (base / "f.txt").write_bytes(b"y" * 5000)
        os.link(
            base / "a" / "big.bin", base / "a" / "hard.bin"
        )  # counted once, like du
        first = {e["name"]: e for e in fsview.list_dir(str(base))["entries"]}
        self.assertTrue(first["a"].get("measuring"))
        for _ in range(
            100
        ):  # measured before anything queued earlier (e.g. "/" from another test)
            d = fsview.list_dir(str(base))
            if not d["measuring"]:
                break
            _t.sleep(0.1)
        self.assertFalse(d["measuring"], "the folder in view was not measured first")
        got = {e["name"]: e["used"] for e in d["entries"]}
        du = int(
            subprocess.run(
                ["du", "-s", "-B1", str(base / "a")], capture_output=True, text=True
            ).stdout.split()[0]
        )
        self.assertEqual(got["a"], du)
        self.assertEqual(got["f.txt"], os.stat(base / "f.txt").st_blocks * 512)

    def test_static_traversal(self):
        self.assertEqual(self.req("GET", "/web/app.js")[0], 200)
        for p in (
            "/web/../glance/server.py",
            "/web/%2e%2e/glance/server.py",
            "/web/..%2fglance%2fserver.py",
            "/web/",
        ):
            self.assertEqual(self.req("GET", p)[0], 404, p)

    def test_bad_input_gets_an_answer(self):
        s = self.session()
        self.assertEqual(
            self.req("GET", "/api/events?session=%s&after=x" % s.id)[0], 400
        )
        self.assertEqual(
            self.req(
                "POST", "/api/answer", raw=b"{}", headers={"Content-Length": "abc"}
            )[0],
            400,
        )
        self.assertEqual(self.req("POST", "/api/answer", body=[])[0], 400)
        self.assertEqual(self.req("POST", "/api/answer", raw=b"{nope")[0], 400)
        self.assertEqual(
            self.req("POST", "/api/answer", body={}, headers={"X-Glance": "0"})[0], 403
        )

    def test_gate_accepts_only_approve_or_deny(self):
        s = self.session()
        s.emit("gate", "start", id="g1", target="git push")
        self.assertEqual(
            self.req(
                "POST",
                "/api/answer",
                {"session": s.id, "id": "g1", "decision": "banana"},
            )[0],
            400,
        )
        self.assertEqual(s.open_events()[0]["id"], "g1")
        self.assertEqual(
            self.req(
                "POST",
                "/api/answer",
                {"session": s.id, "id": "g1", "decision": "approve"},
            )[0],
            200,
        )
        self.assertEqual(s.events[-1]["data"], {"decision": "approve"})
        # already closed: a second answer cannot change it
        self.assertEqual(
            self.req(
                "POST", "/api/answer", {"session": s.id, "id": "g1", "decision": "deny"}
            )[0],
            409,
        )

    def test_malformed_bodies_are_refused_not_crashed_on(self):
        s = self.session()
        s.emit("gate", "start", id="g1", target="git push")
        for path, body in (
            ("/api/answer", {"session": s.id, "id": [], "decision": "approve"}),
            ("/api/answer", {"session": {}, "id": "g1"}),
            ("/api/schedules", {"session": [], "schedules": []}),
            ("/api/stop", {"session": 5}),
        ):
            self.assertEqual(self.req("POST", path, body)[0], 400, (path, body))
        from glance import schedule

        got = schedule.clean(
            [{"id": [], "text": "x", "kind": "daily", "time": "07:00"}]
        )
        self.assertIsInstance(got[0]["id"], str)

    def test_ask_needs_an_answer(self):
        s = self.session()
        s.emit("ask", "start", id="a1", detail="deploy?")
        self.assertEqual(
            self.req(
                "POST", "/api/answer", {"session": s.id, "id": "a1", "answer": "  "}
            )[0],
            400,
        )
        self.assertEqual(
            self.req(
                "POST",
                "/api/answer",
                {"session": s.id, "id": "a1", "answer": "Not now"},
            )[0],
            200,
        )
        self.assertEqual(s.events[-1]["data"], {"answer": "Not now"})

    def test_snap_boot_cannot_break_out_of_script(self):
        s = self.session()
        evil = "</script><script>alert(1)</script><!--<script>"
        s.emit("say", detail=evil)
        code, page = self.req("GET", "/?snap=1&session=%s" % s.id)
        self.assertEqual(code, 200)
        page = page.decode()
        boot = re.search(
            r"<script>window\.GLANCE_BOOT=(.*?)</script>", page, re.S
        ).group(1)
        self.assertNotIn("</", boot)
        self.assertNotIn("<!--", boot)
        self.assertEqual(json.loads(boot)["events"][-1]["detail"], evil)

    def test_web_app_manifest(self):
        """GET / links the manifest; it parses and every declared icon matches its real PNG size."""
        import struct

        code, page = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertTrue(
            b'<link rel="manifest" href="/web/manifest.webmanifest">' in page
            or b'<link rel="manifest" href="/web/manifest.webmanifest" />' in page
            or b'<link rel="manifest" href="/web/manifest.webmanifest"/>' in page,
            "manifest link missing",
        )
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/web/manifest.webmanifest", headers={"X-Glance": "1"})
        r = c.getresponse()
        ctype, code, body = r.getheader("Content-Type"), r.status, r.read()
        c.close()
        self.assertEqual(code, 200)
        self.assertEqual(ctype.split(";")[0], "application/manifest+json")
        m = json.loads(body)
        self.assertEqual(m["name"], "glance")
        self.assertEqual(m["short_name"], "glance")
        self.assertEqual(m["start_url"], "/")
        self.assertEqual(m["scope"], "/")
        self.assertEqual(m["display"], "standalone")
        self.assertEqual(m["background_color"], "#1a110f")
        self.assertEqual(m["theme_color"], "#1a110f")
        self.assertTrue(m["icons"])
        for icon in m["icons"]:
            code, png = self.req("GET", icon["src"])
            self.assertEqual(code, 200, icon["src"])
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"), icon["src"])
            w, h = struct.unpack(">II", png[16:24])
            self.assertEqual("%dx%d" % (w, h), icon["sizes"], icon["src"])


    def use_fake_providers(self, table):
        """Patch the provider config (`table` = {name: {"label":..., "models": [...]}}); no real model is called."""
        from glance import providers

        real = providers.load_config
        providers.load_config = lambda: table
        self.addCleanup(setattr, providers, "load_config", real)

    def test_run_models_are_stored_in_priority_order(self):
        """An agent created without a prompt and without a root stores its models in priority order."""
        self.use_fake_providers({"tb": {"label": "tb", "models": ["tb-1", "tb-2"]}})
        code, body = self.req("POST", "/api/run", {"models": [{"provider": "tb", "model": "tb-1"}, {"provider": "tb", "model": "tb-2"}]})
        self.assertEqual(code, 200, body)
        sid = json.loads(body)["session"]
        over = json.loads(self.req("GET", "/api/overview")[1])
        item = [x for x in over if x["id"] == sid][0]
        self.assertEqual(item["models"], [{"provider": "tb", "model": "tb-1"}, {"provider": "tb", "model": "tb-2"}])
        self.assertEqual(item["provider"], "tb")
        self.assertEqual(item["model"], "tb-1")

    def test_models_endpoint_reorders(self):
        self.use_fake_providers({"tb": {"label": "tb", "models": ["tb-1", "tb-2"]}})
        code, body = self.req("POST", "/api/run", {"models": [{"provider": "tb", "model": "tb-1"}]})
        self.assertEqual(code, 200, body)
        sid = json.loads(body)["session"]
        over = json.loads(self.req("GET", "/api/overview")[1])
        item = [x for x in over if x["id"] == sid][0]
        self.assertEqual(item["models"], [{"provider": "tb", "model": "tb-1"}])
        models = [{"provider": "tb", "model": "tb-2"}, {"provider": "tb", "model": "tb-1"}]
        code, body = self.req("POST", "/api/models", {"session": sid, "models": models})
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(body)["models"], models)
        from glance import server as srv

        srv._overview_cache.clear()   # the cache does not know about meta changes
        over = json.loads(self.req("GET", "/api/overview")[1])
        item = [x for x in over if x["id"] == sid][0]
        self.assertEqual(item["models"], models)
        self.assertEqual(self.req("POST", "/api/models", {"session": sid, "models": []})[0], 409)
        self.assertEqual(self.req("POST", "/api/models", {"session": sid, "models": [{"provider": "nope", "model": "x"}]})[0], 409)

if __name__ == "__main__":
    unittest.main()
