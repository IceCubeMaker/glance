import importlib
import os
import pathlib
import stat
import tempfile
import unittest

# a stand-in for mirage-look that prints the arguments it got
FAKE = "#!/bin/sh\necho \"seen: $*\"\n"


class Look(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = pathlib.Path(self.tmp.name)
        os.environ["GLANCE_STATE"] = str(t / "state")
        (t / "bin").mkdir()
        fake = t / "bin" / "mirage-look"
        fake.write_text(FAKE)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = "%s:%s" % (t / "bin", self.old_path)
        from glance import events, tools
        self.tools = importlib.reload(tools)   # the look tool is offered only when mirage-look is on PATH
        self.root = t / "proj"
        self.root.mkdir()
        (self.root / "shot.png").write_bytes(b"png")
        (t / "other.png").write_bytes(b"png")
        self.other = t / "other.png"
        self.s = events.create({"title": "t", "root": str(self.root)})
        self.answers = []
        self.ctx = self.tools.Ctx(self.s, "main", self.root, waiter=lambda kind, fields: self.answers.pop(0))

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        from glance import tools
        importlib.reload(tools)
        self.tmp.cleanup()

    def test_offered_only_when_installed(self):
        self.assertIn("look", self.tools.SPEC_NAMES)

    def test_images_need_read_access(self):
        text, err = self.tools.run(self.ctx, "look", {"path": "shot.png", "read": True, "region": [1, 2, 3, 4]})
        self.assertFalse(err, text)
        self.assertIn("seen: %s --read --region 1,2,3,4" % (self.root / "shot.png"), text)
        text, err = self.tools.run(self.ctx, "look", {"path": str(self.other)})
        self.assertTrue(err)
        self.assertIn("no read access", text)

    def test_screen_needs_the_users_ok_once(self):
        self.answers = [{"decision": "deny"}]
        text, err = self.tools.run(self.ctx, "look", {"screen": "this"})
        self.assertTrue(err)
        self.assertIn("did not allow", text)
        self.answers = [{"decision": "approve"}]   # what the page really sends
        text, err = self.tools.run(self.ctx, "look", {"screen": "remote"})
        self.assertEqual((text.strip(), err), ("seen: --remote-screen", False))
        text, err = self.tools.run(self.ctx, "look", {"screen": "this"})   # no second question
        self.assertEqual((text.strip(), err), ("seen: --screen", False))
        self.assertEqual(self.answers, [])

    def test_bad_arguments(self):
        for a in ({}, {"path": "shot.png", "screen": "this"}, {"screen": "tv"}, {"path": "shot.png", "region": [1, 2]}):
            text, err = self.tools.run(self.ctx, "look", a)
            self.assertTrue(err, a)


if __name__ == "__main__":
    unittest.main()
