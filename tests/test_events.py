import json
import os
import tempfile
import threading
import time
import unittest


class EventLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = self.tmp.name
        from glance import events
        events._sessions.clear()
        self.events = events

    def tearDown(self):
        self.tmp.cleanup()

    def test_emit_appends_and_persists(self):
        s = self.events.create({"title": "t", "root": "/tmp"})
        a = s.emit("start")
        cid = s.new_id()
        b = s.emit("write", "start", id=cid, target="x.py", icon="write-new")
        s.emit("write", "end", id=cid, exit=0, data={"adds": 3, "dels": 0})
        self.assertEqual([a["seq"], b["seq"]], [1, 2])
        self.assertEqual(b["icon"], "write-new")
        lines = (s.dir / "events.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(json.loads(lines[2])["data"]["adds"], 3)
        # a fresh load from disk sees the same events
        self.events._sessions.clear()
        again = self.events.get(s.id)
        self.assertEqual(len(again.events), 3)
        self.assertEqual(again.meta["title"], "t")

    def test_unknown_kind_rejected(self):
        s = self.events.create({})
        with self.assertRaises(ValueError):
            s.emit("teleport")

    def test_open_events(self):
        s = self.events.create({})
        s.emit("gate", "start", id="g1")
        s.emit("run", "start", id="r1")
        s.emit("run", "end", id="r1", exit=0)
        self.assertEqual([e["id"] for e in s.open_events()], ["g1"])

    def test_since_wakes_on_emit(self):
        s = self.events.create({})
        got = []
        t = threading.Thread(target=lambda: got.extend(s.since(0, timeout=5)))
        t.start()
        time.sleep(0.1)
        s.emit("say", detail="hi")
        t.join(2)
        self.assertEqual([e["kind"] for e in got], ["say"])

    def test_get_rejects_bad_ids(self):
        self.assertIsNone(self.events.get("../etc"))
        self.assertIsNone(self.events.get("nope"))


if __name__ == "__main__":
    unittest.main()
