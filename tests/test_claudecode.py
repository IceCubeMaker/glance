import json
import os
import pathlib
import stat
import tempfile
import time
import unittest

# Stands in for the claude CLI: speaks its stream-json host protocol, asks glance about each scripted tool
# call (PreToolUse hook / can_use_tool), carries out only the allowed ones and logs every answer it got.
FAKE = r'''#!/usr/bin/env python3
import json, os, sys
log = open(os.environ["FAKE_LOG"], "a")
log.write(json.dumps({"argv": sys.argv[1:], "api_key": "ANTHROPIC_API_KEY" in os.environ}) + "\n"); log.flush()
script = json.load(open(os.environ["FAKE_SCRIPT"]))
open(os.environ["FAKE_SCRIPT"], "w").write("[]")   # each script is played once
def out(o): sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
def ask(req):
    out({"type": "control_request", "request_id": "r", "request": req})
    while True:
        m = json.loads(sys.stdin.readline())
        if m.get("type") == "control_response":
            log.write(json.dumps({"asked": req, "answer": m["response"]}) + "\n"); log.flush()
            return m["response"].get("response") or {}
n = 0
for line in sys.stdin:
    m = json.loads(line)
    if m.get("type") == "control_request":
        out({"type": "control_response", "response": {"subtype": "success", "request_id": m["request_id"], "response": {}}})
        continue
    if m.get("type") != "user":
        continue
    out({"type": "system", "subtype": "init", "session_id": "cc-123"})
    for step in script:
        n += 1
        tid = "toolu_%d" % n
        if step["tool"] == "think":
            out({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": step["text"], "signature": "x"},
                                                              {"type": "redacted_thinking", "data": "zzz"}]}})
            continue
        if step["tool"] == "net":
            ask({"subtype": "can_use_tool", "tool_name": "SandboxNetworkAccess", "input": {"host": step["host"]}})
            continue
        out({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": step["tool"], "input": step["input"]}]}})
        if step["tool"].startswith("mcp__glance__"):
            r = ask({"subtype": "mcp_message", "message": {"jsonrpc": "2.0", "id": n, "method": "tools/call",
                     "params": {"name": step["tool"][len("mcp__glance__"):], "arguments": step["input"]}}})
            continue
        r = ask({"subtype": "hook_callback", "callback_id": "pre", "input": {"tool_name": step["tool"], "tool_input": step["input"], "tool_use_id": tid}})
        h = r.get("hookSpecificOutput") or {}
        if h.get("permissionDecision") == "allow" and "updatedInput" in h:   # leaving the sandbox: asked a second time
            ask({"subtype": "can_use_tool", "tool_name": step["tool"], "input": h["updatedInput"], "tool_use_id": tid})
        if h.get("permissionDecision") == "allow":
            if step["tool"] == "Write":
                open(step["input"]["file_path"], "w").write(step["input"]["content"])
            res = {"type": "tool_result", "tool_use_id": tid, "content": "ok"}
        else:
            res = {"type": "tool_result", "tool_use_id": tid, "content": h.get("permissionDecisionReason", ""), "is_error": True}
        out({"type": "user", "message": {"content": [res]}})
    script = []
    out({"type": "assistant", "message": {"content": [{"type": "text", "text": "finished"}]}})
    out({"type": "result", "subtype": "success", "is_error": False, "result": "finished"})
'''


class ClaudeCodeEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = pathlib.Path(self.tmp.name)
        os.environ["GLANCE_STATE"] = str(t / "state")
        self.root = t / "proj"
        self.root.mkdir()
        self.outside = t / "outside"
        self.outside.mkdir()
        bindir = t / "bin"
        bindir.mkdir()
        fake = bindir / "claude"
        fake.write_text(FAKE)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.log, self.script = t / "log.jsonl", t / "script.json"
        os.environ.update(FAKE_LOG=str(self.log), FAKE_SCRIPT=str(self.script))
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = "%s:%s" % (bindir, self.old_path)
        from glance import agent, events
        events._sessions.clear()
        agent.runners.clear()
        self.agent = agent

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        self.agent.runners.clear()
        self.tmp.cleanup()

    def run_agent(self, script, prompt="go"):
        self.script.write_text(json.dumps(script))
        s = self.agent.start(str(self.root), "claude-code", "haiku", prompt)
        for _ in range(100):
            if s.events and s.events[-1]["kind"] == "done":
                return s
            time.sleep(0.1)
        self.fail("the agent never finished: %s" % s.events)

    def answers(self):
        return [json.loads(x) for x in self.log.read_text().splitlines() if '"asked"' in x]

    def test_thinking_becomes_think_events(self):
        """Claude Code's thinking blocks are kept (the map's thought bubble); blank and redacted ones are not."""
        s = self.run_agent([{"tool": "think", "text": "I should read the map code first."},
                            {"tool": "think", "text": "   "}])
        thinks = [e for e in s.events if e["kind"] == "think"]
        self.assertEqual([e["detail"] for e in thinks], ["I should read the map code first."])

    def test_grants_decide_file_tools_and_events_show_them(self):
        inside, outside = self.root / "a.txt", self.outside / "b.txt"
        s = self.run_agent([{"tool": "Write", "input": {"file_path": str(inside), "content": "hi"}},
                            {"tool": "Write", "input": {"file_path": str(outside), "content": "no"}},
                            {"tool": "Read", "input": {"file_path": str(self.outside / "x")}}])
        self.assertEqual(inside.read_text(), "hi")
        self.assertFalse(outside.exists())
        a = self.answers()
        self.assertEqual(a[0]["answer"]["response"]["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertEqual(a[1]["answer"]["response"]["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("no write access", a[1]["answer"]["response"]["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(a[2]["answer"]["response"]["hookSpecificOutput"]["permissionDecision"], "deny")
        writes = [e for e in s.events if e["kind"] == "write"]
        self.assertEqual([(e["phase"], e.get("target"), e.get("exit")) for e in writes],
                         [("start", "a.txt", None), ("end", None, 0), ("start", str(outside), None), ("end", None, 1)])
        self.assertEqual(writes[1]["data"]["diff"], "@@ -0,0 +1 @@\n+hi")
        self.assertEqual((writes[1]["data"]["adds"], writes[1]["data"]["new"]), (1, True))
        self.assertNotIn("diff", writes[3].get("data") or {})
        self.assertEqual(s.events[-1]["kind"], "done")
        self.assertEqual(s.events[-1]["detail"], "finished")
        self.assertEqual(s.meta["cc_session"], "cc-123")
        self.assertIn(str(inside), s.meta["claims"])

    def test_access_changed_in_the_page_applies_to_the_next_call(self):
        s = self.run_agent([])
        self.agent.set_grants(s.id, [{"path": str(self.root), "mode": "ro"}])
        self.script.write_text(json.dumps([{"tool": "Write", "input": {"file_path": str(self.root / "c.txt"), "content": "x"}}]))
        self.agent.runners[s.id].say("again")
        for _ in range(100):
            if s.events[-1]["kind"] == "done" and len(self.answers()) == 1:
                break
            time.sleep(0.1)
        self.assertEqual(self.answers()[0]["answer"]["response"]["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertFalse((self.root / "c.txt").exists())
        # the process was restarted for the new access, resuming the same Claude Code conversation
        starts = [json.loads(x)["argv"] for x in self.log.read_text().splitlines() if '"argv"' in x]
        self.assertEqual(len(starts), 2)
        self.assertIn("cc-123", starts[1][starts[1].index("--resume") + 1])
        sandbox = json.loads(starts[1][starts[1].index("--settings") + 1])["sandbox"]["filesystem"]
        self.assertEqual(sandbox["allowWrite"], [])
        self.assertIn(str(self.root), sandbox["allowRead"])

    def hook(self, r, command, tid, **extra):
        out = r._pre_tool({"tool_name": "Bash", "tool_input": dict(extra, command=command), "tool_use_id": tid})["hookSpecificOutput"]
        return out["permissionDecision"], out.get("updatedInput"), out.get("permissionDecisionReason", "")

    def test_approve_in_the_page_really_approves(self):
        """The page's own answer ("approve", through the server's handler): the command runs once, outside the sandbox."""
        s, r = self.runner()
        r.turn_key = "t"
        cmd = "git push origin main"
        d, _, why = self.hook(r, cmd, "a")
        self.assertEqual(d, "deny")
        self.assertIn("Request 1 is waiting", why)
        ev = [e for e in s.events if e["kind"] == "gate"][0]
        self.assertTrue(self.agent._answer_handler(s, ev, {"decision": "approve"}))
        self.assertEqual(self.hook(r, cmd, "b")[:2], ("allow", {"command": cmd, "dangerouslyDisableSandbox": True}))
        second = {"tool_name": "Bash", "input": {"command": cmd, "dangerouslyDisableSandbox": True}, "tool_use_id": "b"}
        self.assertEqual(r._can_use(second)["behavior"], "allow")                       # the same call, asked again
        self.assertEqual(r._can_use(dict(second, tool_use_id="c"))["behavior"], "deny")   # another call is not covered
        self.assertEqual(r._can_use({"tool_name": "Bash", "input": {"command": "id", "dangerouslyDisableSandbox": True},
                                     "tool_use_id": "b"})["behavior"], "deny")            # nor another command
        self.assertEqual(self.hook(r, "echo hi", "b")[:2], ("allow", None))               # same id, other command: stays inside
        d, _, why = self.hook(r, cmd, "d")                                                # used up
        self.assertEqual(d, "deny")
        self.assertIn("Request 2 is waiting", why)

    def test_an_answer_from_the_page_reaches_the_agent_in_the_real_server(self):
        """glance started as a program (python -m glance.server), answered over HTTP like the page does."""
        import socket
        import subprocess
        import sys
        import urllib.request
        with socket.socket() as so:
            so.bind(("127.0.0.1", 0))
            port = so.getsockname()[1]
        repo = pathlib.Path(__file__).resolve().parent.parent
        ask = {"tool": "mcp__glance__ask_user", "input": {"question": "Colour?"}}
        self.script.write_text(json.dumps([ask, {"tool": "mcp__glance__wait_for_user", "input": {}}]))
        proc = subprocess.Popen([sys.executable, "-m", "glance.server", "--port", str(port)], cwd=repo, stdout=subprocess.PIPE, text=True)

        def api(path, body=None):
            req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=json.dumps(body).encode() if body else None,
                                         headers={"X-Glance": "1", "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.load(r)

        def until(ready, what):
            end = time.time() + 15
            while time.time() < end:
                got = ready()
                if got:
                    return got
                time.sleep(0.05)
            self.fail("%s never happened: %s" % (what, api("/api/events?session=" + sid)))
        try:
            self.assertIn("glance on", proc.stdout.readline())
            sid = api("/api/run", {"provider": "claude-code", "model": "haiku", "root": str(self.root), "prompt": "go"})["session"]
            need = until(lambda: next((s["needs"] for s in api("/api/overview") if s["status"] == "waiting"), None), "the question")[0]
            api("/api/answer", {"session": sid, "id": need["id"], "answer": "blue"})
            until(lambda: any(e["kind"] == "continue" for e in api("/api/events?session=" + sid)), "going on")
        finally:
            proc.terminate()
            proc.wait(5)
            proc.stdout.close()

    def test_the_model_cannot_leave_the_sandbox_itself(self):
        s, r = self.runner()
        for value in (True, "true", 1):
            self.assertEqual(self.hook(r, "ls", "a", dangerouslyDisableSandbox=value)[0], "deny")
            self.assertEqual(r._can_use({"tool_name": "Bash", "input": {"command": "ls", "dangerouslyDisableSandbox": value}})["behavior"], "deny")
        self.assertEqual(self.hook(r, "ls", "b")[:2], ("allow", None))
        self.assertFalse(any(e["kind"] == "gate" for e in s.events))

    def test_goes_on_until_its_tasks_are_done(self):
        s, r = self.runner()
        self.agent.set_brief(s.id, tasks=[{"text": "one"}])
        self.script.write_text(json.dumps([{"tool": "Write", "input": {"file_path": str(self.root / "a"), "content": "x"}}]))
        r.say("work")
        for _ in range(100):   # the first message ends with the task open; the next process marks it done
            if any(e["kind"] == "continue" for e in s.events):
                break
            time.sleep(0.02)
        r.set_task(1, "done")
        done = []
        for _ in range(100):
            done = [e["exit"] for e in s.events if e["kind"] == "done"]
            if done:
                break
            time.sleep(0.05)
        self.assertEqual(done, [0])

    def test_usage_limit_with_its_end_time(self):
        s, r = self.runner()
        r._handle({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 5000, "rateLimitType": "five_hour"}})
        self.assertEqual(r.limit, 5000)
        r._handle({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning", "resetsAt": 9000}})
        self.assertEqual(r.limit, 5000)

    def test_network_hosts_on_this_pc_or_lan_are_refused(self):
        self.run_agent([{"tool": "net", "host": "example.com"}, {"tool": "net", "host": "100.100.1.18"},
                        {"tool": "net", "host": "localhost"}, {"tool": "net", "host": "192.168.1.1"}])
        self.assertEqual([a["answer"]["response"]["behavior"] for a in self.answers()], ["allow", "deny", "deny", "deny"])

    def test_sandbox_hides_home_and_secrets(self):
        from glance import claudecode
        f = claudecode.sandbox_settings([{"path": str(self.root), "mode": "rw"}, {"path": str(self.root / "priv"), "mode": "none"}])["sandbox"]["filesystem"]
        self.assertIn(os.path.expanduser("~"), f["denyRead"])
        self.assertIn(os.path.expanduser("~/.ssh"), f["denyRead"])
        self.assertIn(str(self.root / "priv"), f["denyRead"])
        self.assertIn(str(self.root / ".git" / "hooks"), f["denyWrite"])
        self.assertIn(str(self.root / "priv"), f["denyWrite"])
        self.assertTrue(all(isinstance(x, str) and x.startswith("/") for x in f["denyRead"] + f["allowRead"]))

    def test_never_runs_without_a_sandbox(self):
        """Without bubblewrap or socat Claude Code runs commands unconfined after a mere warning, unless told to fail."""
        from glance import claudecode
        sb = claudecode.sandbox_settings([])["sandbox"]
        self.assertTrue(sb["enabled"] and sb["failIfUnavailable"])
        flake = (pathlib.Path(__file__).resolve().parent.parent / "flake.nix").read_text()
        for dep in ("pkgs.bubblewrap", "pkgs.socat"):
            self.assertIn(dep, flake)

    def test_temp_files_of_other_claude_sessions_are_read_only(self):
        from glance import claudecode
        shared = pathlib.Path(self.tmp.name) / ("claude-%d" % os.getuid())
        (shared / "-home-x").mkdir(parents=True)
        (shared / "mine" / "proj").mkdir(parents=True)
        old, claudecode.SHARED_TMP = claudecode.SHARED_TMP, self.tmp.name
        try:
            f = claudecode.sandbox_settings([{"path": str(shared / "mine" / "proj"), "mode": "rw"}])["sandbox"]["filesystem"]
        finally:
            claudecode.SHARED_TMP = old
        self.assertIn(str(shared / "-home-x"), f["denyWrite"])
        self.assertNotIn(str(shared / "mine"), f["denyWrite"])   # the user gave access inside it
        self.assertNotIn(str(shared), f["denyWrite"])            # commands keep their temp folder

    def test_no_api_key_reaches_claude(self):
        os.environ["ANTHROPIC_API_KEY"] = "sk-should-not-pass"
        try:
            self.run_agent([])
        finally:
            del os.environ["ANTHROPIC_API_KEY"]
        starts = [json.loads(x) for x in self.log.read_text().splitlines() if '"argv"' in x]
        self.assertEqual([x["api_key"] for x in starts], [False])

    def runner(self):
        s = self.agent.start(str(self.root), "claude-code", "haiku", None)
        r = self.agent.runners[s.id]
        r.proc_grants = r.grants()
        return s, r

    def test_webfetch_to_this_pc_or_lan_is_refused(self):
        _, r = self.runner()
        for url in ("http://127.0.0.1:47740/api/sessions", "http://localhost/", "http://100.100.1.18:18081/v1/models",
                    "http://192.168.1.1/", "http://[::1]/", "http://127.0.0.1.nip.io/", "notaurl"):
            self.assertIsNotNone(r.decision("WebFetch", {"url": url}), url)
        for url in ("http://127.0.0.1\\@evil.com/", "http://user@127.0.0.1/", "file:///etc/passwd", "ftp://example.com/"):
            self.assertIsNotNone(r.decision("WebFetch", {"url": url}), url)
        self.assertIsNone(r.decision("WebFetch", {"url": "https://example.com/a?mail=x@y.z"}))
        self.assertIsNone(r.decision("WebFetch", {"url": "https://example.com/"}))

    def test_glob_patterns_cannot_leave_the_grants(self):
        _, r = self.runner()
        self.assertIsNotNone(r.decision("Glob", {"pattern": os.path.expanduser("~/.ssh/*")}))
        self.assertIsNotNone(r.decision("Glob", {"pattern": str(self.outside) + "/*"}))
        self.assertIsNotNone(r.decision("Glob", {"pattern": "../outside/*", "path": str(self.root)}))
        self.assertIsNotNone(r.decision("Glob", {"pattern": "~/*"}))
        for pat in ("{%s,a}/*" % os.path.expanduser("~/.ssh"), "{..,a}/outside/*", "[.][.]/x", "{..,a}/{..,a}/x"):
            self.assertIsNotNone(r.decision("Glob", {"pattern": pat, "path": str(self.root)}), pat)
        self.assertIsNone(r.decision("Glob", {"pattern": "src/*.{py,js}", "path": str(self.root)}))
        self.assertIsNone(r.decision("Glob", {"pattern": "**/*.py", "path": str(self.root)}))
        self.assertIsNone(r.decision("Glob", {"pattern": str(self.root) + "/**/*.py"}))

    def test_bash_waits_for_a_new_sandbox_when_access_shrinks(self):
        (self.root / "sec").mkdir()
        (self.root / "sub").mkdir()
        s, r = self.runner()
        self.assertIsNone(r.decision("Bash", {"command": "ls"}))
        for grants in ([{"path": str(self.root), "mode": "rw"}, {"path": str(self.root / "sec"), "mode": "none"}],
                       [{"path": str(self.root), "mode": "ro"}],
                       [{"path": str(self.root), "mode": "rw"}, {"path": str(self.root / "sub"), "mode": "ro"}],
                       []):
            self.agent.set_grants(s.id, grants)
            self.assertIsNotNone(r.decision("Bash", {"command": "cat sec/x"}), grants)
        # access only added elsewhere: the running sandbox is still narrow enough
        self.agent.set_grants(s.id, [{"path": str(self.root), "mode": "rw"}, {"path": str(self.outside), "mode": "ro"}])
        self.assertIsNone(r.decision("Bash", {"command": "ls"}))

    def test_paths_with_glob_characters_stay_out_of_the_sandbox(self):
        from glance import claudecode
        f = claudecode.sandbox_settings([{"path": "/tmp/x*", "mode": "rw"}, {"path": str(self.root), "mode": "rw"}])["sandbox"]["filesystem"]
        self.assertNotIn("/tmp/x*", f["allowRead"] + f["allowWrite"])
        self.assertIn(str(self.root), f["allowWrite"])


if __name__ == "__main__":
    unittest.main()
