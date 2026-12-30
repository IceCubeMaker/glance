import unittest

from glance.classify import classify_command, classify_tool, one_way


class CommandKinds(unittest.TestCase):
    CASES = [
        ("nix build .#nixosConfigurations.myhost.config.system.build.toplevel", "rebuild"),
        ("sudo nixos-rebuild switch --flake /etc/nixos#myhost", "rebuild"),
        ("./scripts/quiet-rebuild.sh myhost", "rebuild"),
        ("cd tools/glance && make", "rebuild"),
        ("cargo build --release", "rebuild"),
        ("curl -sL https://example.org/x.tar.gz -o x.tar.gz", "download"),
        ("git clone https://github.com/foo/bar", "download"),
        ("nix-prefetch-url https://example.org/a.zip", "download"),
        ("pip install requests", "download"),
        ("python -m unittest discover -s tests", "test"),
        ("cd /tmp/x && pytest -q", "test"),
        ("make test", "test"),
        ("bash test/space-test.sh", "test"),
        ("./.checks/no-guikit", "test"),
        ("nix flake check", "test"),
        ("GLANCE_STATE=/tmp/s python3 -m pytest tests", "test"),
        ("timeout 60 cargo test", "test"),
        ("git commit -m 'x'", "commit"),
        ("git add -A && git commit -m wip", "commit"),
        ("ls -la", "explore"),
        ("grep -rn foo src | head", "explore"),
        ("git status --short", "explore"),
        ("sed -n 1,40p file.py", "explore"),
        ("python3 script.py --flag", "run"),
        ("systemctl --user restart glance", "run"),
        ("", "run"),
        # wrappers (verifier 2026-12-29)
        ("uv run pytest -q", "test"),
        ("nix-shell -p python3 --run 'pytest tests'", "test"),
        ("nix develop -c cargo test", "test"),
        ("tox -e py3", "test"),
        ("npx vitest run", "test"),
        ("npm test", "test"),
        ("npm ci", "download"),
        ("sudo apt install ripgrep", "download"),
        ("/usr/bin/git -C /etc/nixos commit -m x", "commit"),
        ("pytest 2>&1 | tail -20", "test"),
        ("nix build .#foo  # comment-like #", "rebuild"),
    ]

    def test_kinds(self):
        for cmd, kind in self.CASES:
            with self.subTest(cmd=cmd):
                self.assertEqual(classify_command(cmd), kind)


class OneWayDoors(unittest.TestCase):
    DOORS = [
        "rm -rf build/",
        "rm -r /tmp/x",
        "cd repo && git push origin main",
        "git push --force",
        "git reset --hard HEAD~1",
        "git clean -fdx",
        "git branch -D feature",
        "nix-collect-garbage -d",
        "sudo poweroff",
        "systemctl reboot",
        "dd if=x.img of=/dev/sda",
        "gh pr create --fill",
        "curl -X POST https://api.example.org/send -d @msg.json",
        "curl https://hooks.example.org --data 'hi'",
        # found by the verifier 2026-12-29
        "sudo rm -rf /x",
        "sudo -u root rm -r /x",
        "rm -f -r build",
        "git -C /x push",
        "git -c a=b push",
        "/usr/bin/git push",
        "bash -c 'git push'",
        "sh -c \"cd x && git push\"",
        "find . -name '*.o' | xargs rm -rf",
        "find . -delete",
        "find . -exec rm {} +",
        "rsync -a --delete src/ dst/",
        "shred secret.txt",
        "curl --request POST https://x",
        "curl -XDELETE https://x",
        "gh api -X DELETE repos/a/b",
        "gh api repos/a/b/issues -f title=x",
        "git checkout .",
        "git checkout -- file.py",
        "git restore .",
        "git stash drop",
        "docker rm -f box",
        "ssh h reboot",
        "ssh -p 2222 user@h 'sudo poweroff'",
        "timeout 30 git push",
        "nix-shell -p git --run 'git push'",
    ]
    SAFE = [
        "rm file.txt",
        "git status",
        "curl -sL https://example.org",
        "git commit -m x",
        "nix build .#x",
        "echo rm -rf /",
        "echo 'a; git push'",
        "git push-all-the-things",
        "git restore --staged file.py",
        "git checkout main",
        "rm -f file",
        "find . -name '*.py'",
        "rsync -a src/ dst/",
        "gh api repos/a/b",
        "curl -sS https://x -o out",
        "ssh h uptime",
        "git stash list",
    ]

    def test_doors(self):
        for cmd in self.DOORS:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(one_way(cmd))

    def test_safe(self):
        for cmd in self.SAFE:
            with self.subTest(cmd=cmd):
                self.assertIsNone(one_way(cmd))


class ToolKinds(unittest.TestCase):
    def test_write_vs_create(self):
        self.assertEqual(classify_tool("write", {"path": "a.py"}, exists=lambda p: False)[1], "write-new")
        self.assertEqual(classify_tool("write", {"path": "a.py"}, exists=lambda p: True)[1], "write")
        self.assertEqual(classify_tool("edit", {"path": "a.py"}, exists=lambda p: False)[1], "write")

    def test_misc(self):
        self.assertEqual(classify_tool("grep", {"pattern": "foo"})[0], "explore")
        self.assertEqual(classify_tool("fetch", {"url": "https://x"})[0], "download")
        self.assertEqual(classify_tool("bash", {"command": "pytest"})[:2], ("test", "test"))
        self.assertEqual(classify_tool("spawn_subagent", {"role": "review", "task": "t"})[0], "review")
        self.assertEqual(classify_tool("spawn_subagent", {"task": "t"})[0], "delegate")
        self.assertEqual(classify_tool("ask_user", {})[1], "wait-user")


if __name__ == "__main__":
    unittest.main()
