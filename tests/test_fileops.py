"""File operations from the map. Every mutating call here works only inside a temporary folder and a
temporary trash; the refusal rules for real system paths are checked through _refuse, which moves nothing."""
import os
import pathlib
import tempfile
import unittest
import urllib.parse

from glance import fileops


class FileOps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name, "p")
        self.root.mkdir()
        self.old = fileops.TRASH
        fileops.TRASH = pathlib.Path(self.tmp.name, "Trash")   # never the user's real trash

    def tearDown(self):
        fileops.TRASH = self.old
        self.tmp.cleanup()

    def test_create(self):
        f = fileops.create(self.root, "a.txt", folder=False)
        d = fileops.create(self.root, "sub", folder=True)
        self.assertTrue(pathlib.Path(f).is_file())
        self.assertTrue(pathlib.Path(d).is_dir())
        for bad in ("", "x/y", "..", "."):
            with self.assertRaises(fileops.OpError, msg=bad):
                fileops.create(self.root, bad, folder=False)
        with self.assertRaises(fileops.OpError):
            fileops.create(self.root, "a.txt", folder=False)   # already exists

    def test_refusal_rules(self):
        """Checked without touching anything: _refuse only decides."""
        home = pathlib.Path(os.path.expanduser("~")).resolve()
        for p in ("/", str(home), "/home", "/etc/hostname", "/nix/store", "/proc/self", "/run/user",
                  str(home / ".ssh"), str(home / ".ssh" / "id"), str(home / ".netrc")):
            with self.assertRaises(fileops.OpError, msg=p):
                fileops._refuse(pathlib.Path(p), "delete")
        fileops._refuse(self.root / "fine.txt", "delete")   # an ordinary path passes

    def test_trash_is_restorable(self):
        d = self.root / "old"
        d.mkdir()
        (d / "f.txt").write_text("keep me")
        dest = pathlib.Path(fileops.trash(d))
        self.assertFalse(d.exists())
        self.assertEqual((dest / "f.txt").read_text(), "keep me")
        info = (fileops.TRASH / "info" / (dest.name + ".trashinfo")).read_text()
        self.assertIn("Path=" + urllib.parse.quote(str(d.resolve())), info)
        self.assertIn("DeletionDate=", info)
        d.mkdir()
        self.assertNotEqual(dest, pathlib.Path(fileops.trash(d)))   # same name again: its own slot
        with self.assertRaises(fileops.OpError):
            fileops.trash(self.root / "missing")

    def test_trash_symlink_not_target(self):
        target = self.root / "t.txt"
        target.write_text("x")
        link = self.root / "l"
        link.symlink_to(target)
        fileops.trash(link)
        self.assertTrue(target.exists())
        self.assertFalse(link.is_symlink())


    def test_write_and_read_roundtrip(self):
        f = self.root / "code.py"
        f.write_text("old")
        os.chmod(f, 0o600)
        path = fileops.write(str(f), "print('hello')\n")
        self.assertEqual(path, str(f.resolve()))
        self.assertEqual(fileops.read_text(path), "print('hello')\n")
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)

    def test_write_creates_new_file(self):
        path = fileops.write(str(self.root / "new.txt"), "abc")
        self.assertEqual(pathlib.Path(path).read_text(), "abc")

    def test_write_confined_to_root(self):
        proj = self.root / "proj"
        proj.mkdir()
        inside = proj / "a.txt"
        fileops.write(str(inside), "x", root=str(proj))
        with self.assertRaises(fileops.OpError):
            fileops.write(str(self.root / "outside.txt"), "x", root=str(proj))
        with self.assertRaises(fileops.OpError):
            fileops.write(str(proj / ".." / "escape.txt"), "x", root=str(proj))

    def test_write_refuses_protected(self):
        with self.assertRaises(fileops.OpError):
            fileops.write(os.path.expanduser("~/.ssh/glance-test-key"), "x")

    def test_read_rejects_binary_and_missing(self):
        binf = self.root / "bin.dat"
        binf.write_bytes(b"\x00\x01\x02binary")
        with self.assertRaises(fileops.OpError):
            fileops.read_text(str(binf))
        with self.assertRaises(fileops.OpError):
            fileops.read_text(str(self.root / "nope.txt"))

    def test_size_cap(self):
        old = fileops.MAX_EDIT_BYTES
        fileops.MAX_EDIT_BYTES = 10
        try:
            with self.assertRaises(fileops.OpError):
                fileops.write(str(self.root / "big.txt"), "x" * 11)
            (self.root / "big2.txt").write_text("x" * 11)
            with self.assertRaises(fileops.OpError):
                fileops.read_text(str(self.root / "big2.txt"))
        finally:
            fileops.MAX_EDIT_BYTES = old


if __name__ == "__main__":
    unittest.main()
