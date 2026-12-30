import json
import os
import pathlib
import stat
import subprocess
import tempfile
import time
import unittest

from glance import events, remote, tools


def run_program(program, env=None):
    e = os.environ.copy()
    if env:
        e.update(env)
    r = subprocess.run(["python3", "-I", "-"], input=program, text=True,
                       capture_output=True, env=e)
    return r


def build_program(args, limit=None):
    src = remote._get_program()
    if limit is not None:
        src = src.replace("LIMIT = 3000", "LIMIT = %d" % limit, 1)
    return src + "\nARGS = " + json.dumps(args) + "\nmain(ARGS)\n"


class RemoteListTests(unittest.TestCase):
    def test_lists_files_dirs_symlinks_and_sizes(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "afile.txt").write_text("hello")
            sub = root / "subdir"
            sub.mkdir()
            (sub / "inside.txt").write_text("x")
            (root / "linkfile").symlink_to(root / "afile.txt")
            prog = build_program({"path": td, "want": []})
            r = run_program(prog, env={"HOME": td})
            self.assertEqual(r.returncode, 0, r.stderr)
            data = json.loads(r.stdout)
            self.assertIn("ok", data)
            listing = data["ok"]
            self.assertEqual(listing["path"], os.path.realpath(td))
            names = {e["name"]: e for e in listing["entries"]}
            self.assertTrue(names["afile.txt"].get("size") == 5)
            self.assertIn("used", names["afile.txt"])
            self.assertTrue(names["subdir"].get("dir"))
            self.assertIn("n", names["subdir"])
            self.assertIn("used", names["subdir"])
            self.assertTrue(names["linkfile"].get("link"))
            self.assertFalse(listing["measuring"])

    def test_want_bypasses_cap(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # create 5 entries; cap at 2, but want one beyond cap
            for i in range(5):
                (root / ("f%d.txt" % i)).write_text("x")
            prog = build_program({"path": td, "want": ["f4.txt"]}, limit=2)
            r = run_program(prog, env={"HOME": td})
            self.assertEqual(r.returncode, 0, r.stderr)
            data = json.loads(r.stdout)
            listing = data["ok"]
            names = [e["name"] for e in listing["entries"]]
            # first 2 by scan order/counting? total > LIMIT means only wanted beyond limit included
            # we asked for f4.txt specifically; should be present
            self.assertIn("f4.txt", names)
            # more should reflect omitted entries
            self.assertGreater(listing["more"], 0)

    def test_protected_paths(self):
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            sshdir = home / ".ssh"
            sshdir.mkdir()
            (sshdir / "id_rsa").write_text("secret")
            (home / "ok.txt").write_text("ok")
            # listing home shows .ssh as protected
            prog = build_program({"path": td, "want": []})
            r = run_program(prog, env={"HOME": td})
            self.assertEqual(r.returncode, 0, r.stderr)
            data = json.loads(r.stdout)
            names = {e["name"]: e for e in data["ok"]["entries"]}
            self.assertTrue(names[".ssh"].get("protected"))
            self.assertTrue(names[".ssh"].get("dir"))
            self.assertNotIn("n", names[".ssh"])  # never counted
            # listing .ssh itself gives err 403
            prog2 = build_program({"path": str(sshdir), "want": []})
            r2 = run_program(prog2, env={"HOME": td})
            self.assertEqual(r2.returncode, 0, r2.stderr)
            data2 = json.loads(r2.stdout)
            self.assertIn("err", data2)
            self.assertEqual(data2["err"][0], 403)

    def test_missing_folder(self):
        with tempfile.TemporaryDirectory() as td:
            missing = os.path.join(td, "nope")
            prog = build_program({"path": missing, "want": []})
            r = run_program(prog, env={"HOME": td})
            self.assertEqual(r.returncode, 0, r.stderr)
            data = json.loads(r.stdout)
            self.assertIn("err", data)
            self.assertEqual(data["err"][0], 404)


class FakeSshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bin = pathlib.Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        self.old_path = os.environ.get("PATH", "")
        self.old_state = os.environ.get("GLANCE_STATE")
        os.environ["PATH"] = str(self.bin) + ":" + self.old_path
        os.environ["GLANCE_STATE"] = os.path.join(self.tmp.name, "state")
        # reset caches
        remote._reach_cache.clear()
        remote._PROGRAM = None

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        if self.old_state is None:
            os.environ.pop("GLANCE_STATE", None)
        else:
            os.environ["GLANCE_STATE"] = self.old_state
        remote._reach_cache.clear()
        self.tmp.cleanup()

    def _write_ssh(self, body):
        p = self.bin / "ssh"
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IXUSR)

    def test_list_dir_end_to_end_via_fake_ssh(self):
        # fake ssh: skip options/host, exec remaining command locally
        self._write_ssh("""#!/bin/sh
# drop options and their args, drop host, exec rest
while [ $# -gt 0 ]; do
  case "$1" in
    -o) shift 2 ;;
    -o*) shift ;;
    -*) shift ;;
    *) host="$1"; shift; break ;;
  esac
done
exec "$@"
""")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "hello.txt").write_text("hi")
            (root / "dir").mkdir()
            listing = remote.list_dir("fakehost", td, want=[])
            self.assertEqual(listing["path"], os.path.realpath(td))
            names = {e["name"]: e for e in listing["entries"]}
            self.assertEqual(names["hello.txt"]["size"], 2)
            self.assertTrue(names["dir"]["dir"])

    def test_bad_host_rejected(self):
        with self.assertRaises(tools.ToolError):
            remote.ssh_base("-oProxyCommand=x")
        with self.assertRaises(tools.ToolError):
            remote.ssh_base("bad host")
        with self.assertRaises(tools.ToolError):
            remote.list_dir("-oProxyCommand=x", "/tmp")

    def test_reachable_caches(self):
        counter = pathlib.Path(self.tmp.name) / "count"
        counter.write_text("0")
        self._write_ssh("""#!/bin/sh
countfile="%s"
n=$(cat "$countfile")
echo $((n+1)) > "$countfile"
# drop args, if last is 'true' exit 0
for a in "$@"; do last="$a"; done
if [ "$last" = "true" ]; then exit 0; fi
exec "$@"
""" % counter)
        self.assertTrue(remote.reachable("fakehost"))
        self.assertTrue(remote.reachable("fakehost"))
        n = int(counter.read_text().strip())
        self.assertEqual(n, 1)

    def test_timeout_raises_toolerror(self):
        self._write_ssh("""#!/bin/sh
sleep 5
""")
        with self.assertRaises(tools.ToolError) as ctx:
            remote.run_python("fakehost", "print('hi')", timeout=0.2)
        self.assertIn("did not answer", str(ctx.exception))


class SplitPathTests(unittest.TestCase):
    def test_split_path_cases(self):
        self.assertEqual(remote.split_path("@/servers/myserver"), ("myserver", "/"))
        self.assertEqual(remote.split_path("@/servers/myserver/home/alice"), ("myserver", "/home/alice"))
        self.assertEqual(remote.split_path("@/servers/myserver/"), ("myserver", "/"))
        self.assertIsNone(remote.split_path("@/servers"))
        self.assertIsNone(remote.split_path("@/servers/"))
        self.assertIsNone(remote.split_path("/home/alice"))
        self.assertIsNone(remote.split_path(None))
        self.assertIsNone(remote.split_path("@/devices/usb"))


if __name__ == "__main__":
    unittest.main()
