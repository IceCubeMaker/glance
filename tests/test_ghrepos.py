import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from glance import ghrepos, tools


def tree_response(entries, truncated=False):
    return {"sha": "HEAD", "url": "x", "tree": entries, "truncated": truncated}


CANNED_TREE = tree_response(
    [
        {"path": "README.md", "type": "blob", "size": 100},
        {"path": "src", "type": "tree"},
        {"path": "src/main.py", "type": "blob", "size": 200},
        {"path": "src/util.py", "type": "blob", "size": 50},
        {"path": "src/pkg", "type": "tree"},
        {"path": "src/pkg/__init__.py", "type": "blob", "size": 10},
        {"path": "src/pkg/mod.py", "type": "blob", "size": 30},
        {"path": "docs", "type": "tree"},
        {"path": "docs/guide.md", "type": "blob", "size": 500},
    ],
    truncated=True,
)


class FakeCompleted:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class GhReposTest(unittest.TestCase):
    def setUp(self):
        # reset caches
        ghrepos._TREE_CACHE.clear()
        ghrepos.GH_USER = None
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name) / "state"
        self.state_dir.mkdir()

    def _patch_env(self):
        return mock.patch.object(
            ghrepos.events, "state_dir", return_value=self.state_dir
        )

    def test_split_path(self):
        self.assertEqual(
            ghrepos.split_path("@/github/dotfiles"), ("dotfiles", "")
        )
        self.assertEqual(
            ghrepos.split_path("@/github/dotfiles/src/pkg"),
            ("dotfiles", "src/pkg"),
        )
        self.assertIsNone(ghrepos.split_path("@/github"))
        self.assertIsNone(ghrepos.split_path("@/devices"))
        self.assertIsNone(ghrepos.split_path("/etc/nixos"))
        self.assertIsNone(ghrepos.split_path(None))

    def test_unsafe_names_raise(self):
        with self.assertRaises(tools.ToolError):
            ghrepos.list_repo("../x", "repo")
        with self.assertRaises(tools.ToolError):
            ghrepos.list_repo("owner", "repo/evil")
        with self.assertRaises(tools.ToolError):
            ghrepos.list_repo("owner", "repo", "a/../b")
        with self.assertRaises(tools.ToolError):
            ghrepos.list_repo("owner", "repo", "/abs")
        with self.assertRaises(tools.ToolError):
            ghrepos.list_repo("owner", "repo", "a\\b")

    def test_list_repo_root_and_sub(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return FakeCompleted(stdout=json.dumps(CANNED_TREE))

        with (
            self._patch_env(),
            mock.patch.object(ghrepos.subprocess, "run", side_effect=fake_run),
        ):
            root = ghrepos.list_repo("alice", "dotfiles", "")

        self.assertEqual(root["path"], "@/github/dotfiles")
        self.assertEqual(root["parent"], "@/github")
        self.assertFalse(root["more"])
        self.assertFalse(root["measuring"])
        self.assertTrue(root["truncated"])  # from API
        names = [e["name"] for e in root["entries"]]
        self.assertEqual(names, ["README.md", "docs", "src"])
        by = {e["name"]: e for e in root["entries"]}
        # blob
        self.assertEqual(by["README.md"]["size"], 100)
        self.assertEqual(by["README.md"]["used"], 4096)  # max(size, 4096)
        self.assertNotIn("dir", by["README.md"])
        # dir src: direct children are main.py, util.py, pkg -> n=3; size sum of blobs below = 200+50+10+30=290
        self.assertTrue(by["src"]["dir"])
        self.assertEqual(by["src"]["n"], 3)
        self.assertEqual(by["src"]["used"], 4096)  # 290 < 4096
        # docs: one child, 500 bytes
        self.assertTrue(by["docs"]["dir"])
        self.assertEqual(by["docs"]["n"], 1)
        self.assertEqual(by["docs"]["used"], 4096)

        # subfolder
        with (
            self._patch_env(),
            mock.patch.object(ghrepos.subprocess, "run", side_effect=fake_run),
        ):
            sub = ghrepos.list_repo("alice", "dotfiles", "src")
        self.assertEqual(sub["path"], "@/github/dotfiles/src")
        self.assertEqual(sub["parent"], "@/github/dotfiles")
        names = [e["name"] for e in sub["entries"]]
        self.assertEqual(names, ["main.py", "pkg", "util.py"])
        by = {e["name"]: e for e in sub["entries"]}
        self.assertEqual(by["main.py"]["size"], 200)
        self.assertTrue(by["pkg"]["dir"])
        self.assertEqual(by["pkg"]["n"], 2)  # __init__.py, mod.py
        self.assertEqual(by["pkg"]["used"], 4096)  # 40 bytes < 4096

    def test_cache_second_call_no_gh(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return FakeCompleted(stdout=json.dumps(CANNED_TREE))

        with (
            self._patch_env(),
            mock.patch.object(ghrepos.subprocess, "run", side_effect=fake_run),
        ):
            ghrepos.list_repo("alice", "dotfiles", "")
            ghrepos.list_repo("alice", "dotfiles", "src")
            ghrepos.list_repo("alice", "dotfiles", "")

        # only one actual gh api call (the tree fetch)
        self.assertEqual(len(calls), 1)
        self.assertIn(
            "repos/alice/dotfiles/git/trees/HEAD?recursive=1", calls[0][2]
        )

    def test_disk_cache_reuse(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return FakeCompleted(stdout=json.dumps(CANNED_TREE))

        # first call populates disk
        with (
            self._patch_env(),
            mock.patch.object(ghrepos.subprocess, "run", side_effect=fake_run),
        ):
            ghrepos.list_repo("alice", "dotfiles", "")
        self.assertEqual(len(calls), 1)

        # clear memory cache, keep disk
        ghrepos._TREE_CACHE.clear()

        def fail_run(cmd, **kw):
            raise AssertionError("gh should not be called when disk cache is fresh")

        with (
            self._patch_env(),
            mock.patch.object(ghrepos.subprocess, "run", side_effect=fail_run),
        ):
            root = ghrepos.list_repo("alice", "dotfiles", "")
        self.assertEqual(root["path"], "@/github/dotfiles")
        self.assertTrue(any(e["name"] == "src" for e in root["entries"]))

    def test_unknown_sub_raises(self):
        def fake_run(cmd, **kw):
            return FakeCompleted(stdout=json.dumps(CANNED_TREE))

        with (
            self._patch_env(),
            mock.patch.object(ghrepos.subprocess, "run", side_effect=fake_run),
        ):
            with self.assertRaises(tools.ToolError):
                ghrepos.list_repo("alice", "dotfiles", "nope/missing")


class IndexTest(unittest.TestCase):
    def setUp(self):
        ghrepos._TREE_CACHE.clear()
        ghrepos.GH_USER = None
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _write(self, rel, content):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return p

    def _mkdir(self, rel):
        p = self.root / rel
        p.mkdir(parents=True, exist_ok=True)
        return p

    def test_index_finds_clones_refs_worktree_and_skips(self):
        # normal clone with https remote
        clone1 = self._mkdir("repos/clone1/.git")
        self._write(
            "repos/clone1/.git/config",
            """
[core]
\trepositoryformatversion = 0
[remote "origin"]
\turl = https://github.com/Alice/dotfiles.git
\tfetch = +refs/heads/*:refs/remotes/origin/*
[branch "main"]
\tremote = origin
""",
        )

        # ssh remote clone
        clone2 = self._mkdir("repos/clone2/.git")
        self._write(
            "repos/clone2/.git/config",
            """
[remote "origin"]
\turl = git@github.com:octocat/foo.git
""",
        )

        # worktree: .git file -> gitdir with commondir
        wt_gitdir = self._mkdir("repos/main/.git/worktrees/wt1")
        self._write(
            "repos/main/.git/worktrees/wt1/gitdir",
            str(self.root / "repos/wt1/.git") + "\n",
        )
        self._write("repos/main/.git/worktrees/wt1/commondir", "../..")
        # common dir config
        self._write(
            "repos/main/.git/config",
            """
[remote "origin"]
\turl = https://github.com/Someone/WorktreeRepo.git
""",
        )
        # the worktree's .git file
        wt = self._mkdir("repos/wt1")
        (wt / ".git").write_text("gitdir: %s\n" % str(wt_gitdir))

        # flake.lock with github node
        flake_lock = {
            "nodes": {
                "nixpkgs": {
                    "locked": {
                        "type": "github",
                        "owner": "NixOS",
                        "repo": "nixpkgs",
                        "rev": "abc",
                    },
                    "original": {"type": "github", "owner": "NixOS", "repo": "nixpkgs"},
                }
            }
        }
        self._write("proj/flake.lock", json.dumps(flake_lock))

        # .gitmodules
        self._write(
            "proj/.gitmodules",
            """
[submodule "dep"]
\tpath = dep
\turl = https://github.com/Other/DepRepo.git
""",
        )

        # .nix file with fetchFromGitHub and github: url
        self._write(
            "proj/pkg.nix",
            r"""
{ fetchFromGitHub }:
fetchFromGitHub {
  owner = "octocat";
  repo = "foo";
  rev = "v1";
  sha256 = "xxx";
}
# also a flake ref
# github:octocat/bar
""",
        )

        # node_modules should be skipped (contains a fake clone that would be found otherwise)
        nm = self._mkdir("proj/node_modules/pkg/.git")
        self._write(
            "proj/node_modules/pkg/.git/config",
            """
[remote "origin"]
\turl = https://github.com/Hidden/ShouldNotAppear.git
""",
        )

        # a "network mount" folder that must not be entered
        net = self._mkdir("netmount/repo/.git")
        self._write(
            "netmount/repo/.git/config",
            """
[remote "origin"]
\turl = https://github.com/Hidden/NetRepo.git
""",
        )

        real_net = ghrepos._net_mounts

        def fake_mounts():
            # report netmount as a network mount
            return real_net() | {str(self.root / "netmount")}

        with mock.patch.object(ghrepos, "_net_mounts", side_effect=fake_mounts):
            result = ghrepos.index([str(self.root)], max_depth=10)

        # clones
        nixos = ghrepos.where("alice", "dotfiles", result)
        self.assertTrue(
            any(
                e["kind"] == "clone"
                and e["path"] == str(self.root / "repos/clone1")
                and e["remote"] == "origin"
                for e in nixos
            )
        )

        # ssh clone
        foo = ghrepos.where("octocat", "foo", result)
        self.assertTrue(
            any(e["kind"] == "clone" and e["remote"] == "origin" for e in foo)
        )
        # also referenced by nix file fetchFromGitHub
        self.assertTrue(
            any(e["kind"] == "reference" and e["how"] == "fetchFromGitHub" for e in foo)
        )

        # github:OWNER/REPO url reference
        bar = ghrepos.where("octocat", "bar", result)
        self.assertTrue(
            any(e["kind"] == "reference" and e["how"] == "url" for e in bar)
        )

        # worktree
        wt_repo = ghrepos.where("Someone", "WorktreeRepo", result)
        self.assertTrue(
            any(
                e["kind"] == "clone" and e["path"] == str(self.root / "repos/wt1")
                for e in wt_repo
            )
        )

        # flake.lock reference
        nixpkgs = ghrepos.where("NixOS", "nixpkgs", result)
        self.assertTrue(
            any(e["kind"] == "reference" and e["how"] == "flake.lock" for e in nixpkgs)
        )
        # case-insensitive
        self.assertEqual(ghrepos.where("nixos", "NIXPKGS", result), nixpkgs)

        # gitmodules
        dep = ghrepos.where("Other", "DepRepo", result)
        self.assertTrue(
            any(e["kind"] == "reference" and e["how"] == "submodule" for e in dep)
        )

        # node_modules skipped
        hidden = ghrepos.where("Hidden", "ShouldNotAppear", result)
        self.assertEqual(hidden, [])

        # network mount not entered
        netrepo = ghrepos.where("Hidden", "NetRepo", result)
        self.assertEqual(netrepo, [])

        # stats present
        self.assertIn("_stats", result)
        self.assertIsInstance(result["_stats"]["folders"], int)
        self.assertFalse(result["_stats"]["truncated"])


if __name__ == "__main__":
    unittest.main()
