"""File triggers: a change wakes the agent; its own edits do not; another agent's change is remembered as the cause;
cooldown and a burst limit stop agents triggering each other for ever."""
import os
import pathlib
import tempfile
import time
import unittest


class Triggers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = os.path.join(self.tmp.name, "state")
        from glance import events, triggers
        events._sessions.clear()
        triggers._snaps.clear()
        self.events, self.T = events, triggers
        self.docs = pathlib.Path(self.tmp.name, "docs")
        (self.docs / ".git").mkdir(parents=True)
        (self.docs / "a.md").write_text("a")
        self.s = events.create({"title": "indexer", "grants": [{"path": str(self.docs), "mode": "rw"}]})
        self.s.meta["triggers"] = triggers.clean([{"path": str(self.docs), "text": "update the index"}], grants=self.s.meta["grants"])
        self.started = []

    def tearDown(self):
        self.tmp.cleanup()

    def start(self, s, t, due):
        self.started.append(due)
        return True

    def touch(self, p, text="x"):
        p.write_text(text)
        st = p.stat()
        ns = max(st.st_mtime_ns, getattr(self, "_touch_ns", 0)) + 10_000_000_000
        self._touch_ns = ns
        os.utime(p, ns=(st.st_atime_ns, ns))   # surely a new, monotonic mtime

    def tick(self, sessions=None, now=None):
        self.T.tick(sessions or [self.s], self.start, now=now)

    def test_a_change_wakes_the_agent_once(self):
        self.tick()                         # first look: nothing to compare with
        self.assertEqual(self.started, [])
        self.touch(self.docs / "b.md")
        self.tick()
        self.assertEqual(self.started[0]["changed"], [str(self.docs / "b.md")])
        ev = [e for e in self.s.events if e["kind"] == "trigger"][-1]
        self.assertEqual((ev["target"], ev["detail"]), (str(self.docs), "update the index"))
        self.tick()                         # nothing new
        self.assertEqual(len(self.started), 1)
        self.touch(self.docs / ".git" / "HEAD")   # skipped folders do not count
        self.tick()
        self.assertEqual(len(self.started), 1)

    def write_event(self, s, path):
        s.emit("write", "start", id="w-" + path, target=path, path=path)
        s.emit("write", "end", id="w-" + path, exit=0)

    def test_its_own_edit_does_not_wake_it_another_agents_does(self):
        other = self.events.create({"title": "writer"})
        self.tick([self.s, other])
        self.touch(self.docs / "a.md")
        self.write_event(self.s, str(self.docs / "a.md"))
        self.tick([self.s, other])
        self.assertEqual(self.started, [])
        self.touch(self.docs / "c.md")
        self.write_event(other, str(self.docs / "c.md"))
        self.tick([self.s, other])
        self.assertEqual(self.started[0]["by"], other.id)

    def test_busy_waits_cooldown_and_burst(self):
        self.tick()
        self.touch(self.docs / "a.md")
        self.T.tick([self.s], lambda s, t, due: False)   # busy: it waits
        self.assertTrue(self.s.meta["triggers"][0]["due"])
        self.tick()
        self.assertEqual(len(self.started), 1)
        self.touch(self.docs / "a.md", "y")
        self.tick()                         # within the cooldown: remembered, not started
        self.assertEqual(len(self.started), 1)
        self.tick(now=time.time() + self.T.COOLDOWN + 1)
        self.assertEqual(len(self.started), 2)
        t = self.s.meta["triggers"][0]
        t["fired"] = [time.time() - 100 + i for i in range(self.T.BURST)]
        self.touch(self.docs / "a.md", "z")
        self.tick()
        self.assertFalse(t["on"])
        self.assertTrue(any("switched off" in (e.get("detail") or "") for e in self.s.events if e["kind"] == "error"))

    def connect(self, path, signal):
        self.s.meta["triggers"] = self.T.clean([{"path": path, "signal": signal, "text": "react"}], grants=self.s.meta["grants"])
        self.T._snaps.clear()
        self.started.clear()

    def test_folder_signals(self):
        self.connect(str(self.docs), "file_added")
        self.tick()
        self.touch(self.docs / "a.md")             # a change, not a new file: not this signal
        self.tick()
        self.assertEqual(self.started, [])
        self.touch(self.docs / "new.md")
        self.tick()
        self.assertEqual(self.started[0]["changed"], [str(self.docs / "new.md")])
        self.connect(str(self.docs), "file_removed")
        self.tick()
        (self.docs / "a.md").unlink()
        self.tick()
        self.assertEqual(self.started[0]["changed"], [str(self.docs / "a.md")])
        ev = [e for e in self.s.events if e["kind"] == "trigger"][-1]
        self.assertEqual(ev["data"]["signal"], "file_removed")

    def test_file_deleted(self):
        f = self.docs / "a.md"
        self.connect(str(f), "deleted")
        self.tick()
        self.touch(f)
        self.tick()
        self.assertEqual(self.started, [])
        f.unlink()
        self.tick()
        self.assertEqual(self.started[0]["changed"], [str(f)])

    def test_device_online_offline(self):
        state = {"v": False}
        real = self.T.device_online
        self.T.device_online = lambda path, memo: state["v"]
        try:
            self.connect("@/devices/tailnet/phone", "online")
            now = time.time()
            self.tick(now=now)
            self.assertEqual(self.started, [])
            state["v"] = True
            self.tick(now=now + 1)                 # looked at every DEVICE_TICK only
            self.assertEqual(self.started, [])
            self.tick(now=now + self.T.DEVICE_TICK + 1)
            self.assertEqual(self.started[0]["changed"], ["@/devices/tailnet/phone"])
            state["v"] = False                     # going offline is not "online"
            self.tick(now=now + 2 * self.T.DEVICE_TICK + self.T.COOLDOWN + 2)
            self.assertEqual(len(self.started), 1)
        finally:
            self.T.device_online = real

    def test_signals_are_checked(self):
        g = self.s.meta["grants"]
        with self.assertRaises(ValueError) as cm:
            self.T.clean([{"path": str(self.docs / "a.md"), "signal": "file_added", "text": "x"}], grants=g)
        self.assertIn("a file emits changed, deleted", str(cm.exception))
        with self.assertRaises(ValueError):
            self.T.clean([{"path": "@/devices/../../etc", "signal": "online", "text": "x"}], grants=g)
        dev = self.T.clean([{"path": "@/servers/box", "signal": "offline", "text": "x"}], grants=g)[0]
        self.assertEqual((dev["path"], dev["signal"]), ("@/servers/box", "offline"))
        self.assertEqual(self.s.meta["triggers"][0]["signal"], "changed")   # the default, as triggers were before

    def test_clean(self):
        g = self.s.meta["grants"]
        for bad, why in (([{"path": "docs", "text": "x"}], "full path"), ([{"path": str(self.docs), "text": " "}], "should do"),
                         ([{"path": str(self.docs / "nope"), "text": "x"}], "does not exist"),
                         ([{"path": self.tmp.name, "text": "x"}], "cannot read")):
            with self.assertRaises(ValueError) as cm:
                self.T.clean(bad, grants=g)
            self.assertIn(why, str(cm.exception))
        old = self.s.meta["triggers"]
        old[0]["fired"] = [1.0]
        kept = self.T.clean([{"id": old[0]["id"], "path": str(self.docs), "text": "new text", "on": False}], old, g)
        self.assertEqual((kept[0]["id"], kept[0]["fired"], kept[0]["on"], kept[0]["text"]), (old[0]["id"], [1.0], False, "new text"))


if __name__ == "__main__":
    unittest.main()
