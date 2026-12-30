import os
import pathlib
import tempfile
import time
import unittest

from glance import schedule
from glance.providers import Reply


def at(text):
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))


def show(t):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else None


class NextRun(unittest.TestCase):
    def setUp(self):
        self.tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Oslo"
        time.tzset()

    def tearDown(self):
        os.environ.pop("TZ") if self.tz is None else os.environ.update(TZ=self.tz)
        time.tzset()

    def check(self, s, after, want):
        self.assertEqual(show(schedule.next_run(s, at(after))), want)

    def test_daily(self):
        s = {"kind": "daily", "time": "07:30"}
        self.check(s, "2026-12-30 07:29", "2026-12-30 07:30")
        self.check(s, "2026-12-30 07:30", "2026-12-31 07:30")
        self.check(s, "2026-12-31 08:00", "2027-01-01 07:30")

    def test_weekly(self):
        s = {"kind": "weekly", "time": "09:00", "days": [0, 4]}          # Monday, Friday
        self.check(s, "2026-12-30 12:00", "2027-01-01 09:00")            # Wednesday -> Friday
        self.check(s, "2027-01-01 09:00", "2027-01-04 09:00")            # Friday -> Monday
        self.check({"kind": "weekly", "time": "09:00", "days": [2]}, "2026-12-30 09:00", "2027-01-06 09:00")   # a full week

    def test_every_keeps_its_rhythm(self):
        s = {"kind": "every", "hours": 6, "since": at("2026-12-30 01:00")}
        self.check(s, "2026-12-30 01:00", "2026-12-30 07:00")
        self.check(s, "2026-12-31 02:00", "2026-12-31 07:00")

    def test_once(self):
        s = {"kind": "once", "at": "2026-12-31T23:59"}
        self.check(s, "2026-12-30 12:00", "2026-12-31 23:59")
        self.check(s, "2027-01-01 00:00", None)

    def test_clock_changes(self):
        s = {"kind": "daily", "time": "08:00"}                            # the same wall-clock time on both sides
        self.check(s, "2027-03-27 09:00", "2027-03-28 08:00")
        self.check(s, "2027-10-30 09:00", "2027-10-31 08:00")
        t = schedule.next_run({"kind": "daily", "time": "02:30"}, at("2027-03-27 12:00"))   # 02:30 does not exist that night
        self.assertIn(show(t), ("2027-03-28 01:30", "2027-03-28 03:30"))

    def test_bad_input_is_refused_with_a_reason(self):
        ok = {"text": "x", "kind": "daily", "time": "07:00"}
        for bad, why in ((dict(ok, text=" "), "what the agent"), (dict(ok, kind="hourly"), "kind"), (dict(ok, time="25:00"), "HH:MM"),
                         (dict(ok, time="7:00"), "HH:MM"), ({"text": "x", "kind": "weekly", "time": "07:00", "days": []}, "day"),
                         ({"text": "x", "kind": "weekly", "time": "07:00", "days": [7]}, "day"),
                         ({"text": "x", "kind": "every", "hours": 0}, "hours"), ({"text": "x", "kind": "every", "hours": True}, "hours"),
                         ({"text": "x", "kind": "once", "at": "2020-01-01T10:00"}, "past"),
                         ({"text": "x", "kind": "once", "at": "2027-02-30T10:00"}, "date"), ("x", "object")):
            with self.assertRaisesRegex(ValueError, why):
                schedule.clean([bad])
        with self.assertRaises(ValueError):
            schedule.clean([ok] * 21)

    def test_editing_the_text_keeps_the_time(self):
        now = at("2026-12-30 12:00")
        a = schedule.clean([{"text": "x", "kind": "every", "hours": 6}], now=now)
        b = schedule.clean([dict(a[0], text="y")], a, now + 3600)
        self.assertEqual((b[0]["id"], b[0]["next"], b[0]["text"]), (a[0]["id"], a[0]["next"], "y"))
        c = schedule.clean([dict(a[0], hours=2)], a, now + 3600)
        self.assertEqual(show(c[0]["next"]), "2026-12-30 15:00")
        self.assertIsNone(schedule.clean([dict(a[0], on=False)], a, now)[0]["next"])


class Runs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = str(pathlib.Path(self.tmp.name) / "state")
        from glance import agent, events, providers
        events._sessions.clear()
        agent.runners.clear()
        self.agent, self.providers, self.real_get = agent, providers, providers.get
        self.replies = []

        class Model:
            model, context = "m", 64000

            def chat(_, messages, tools):
                return self.replies.pop(0) if self.replies else Reply("nothing left")
        providers.get = lambda name, model=None: Model()
        self.s = agent.start(None, "p", None, None, "timer")
        self.r = agent.runners[self.s.id]
        self.started = []

    def tearDown(self):
        self.agent.close(self.s.id)
        time.sleep(0.05)
        self.providers.get = self.real_get
        self.tmp.cleanup()

    def tick(self, now, ok=True):
        def start(s):
            if ok:
                self.started.append(s["text"])
            return ok
        schedule.tick([(self.s, start)], now)

    def test_runs_once_when_due_and_once_when_it_was_busy(self):
        now = time.time()
        self.agent.set_schedules(self.s.id, [{"text": "a", "kind": "every", "hours": 1}])
        self.tick(now + 60)
        self.assertEqual(self.started, [])
        self.tick(now + 3700)
        self.tick(now + 3710)
        self.assertEqual(self.started, ["a"])
        for h in (2, 3, 4):                                  # three times due while it works
            self.tick(now + h * 3700 + 300, ok=False)
        self.tick(now + 4 * 3700 + 400)
        self.tick(now + 4 * 3700 + 410)
        self.assertEqual(self.started, ["a", "a"])           # one run makes up for them

    def test_missed_while_off(self):
        now = time.time()
        for hours_off, runs in ((5, 1), (100, 0)):
            self.started.clear()
            when = time.strftime("%Y-%m-%dT%H:%M", time.localtime(now + 7200))
            self.agent.set_schedules(self.s.id, [{"text": "b", "kind": "once", "at": when}])
            self.tick(now + 7200 + hours_off * 3600)
            self.assertEqual(len(self.started), runs)
            self.assertFalse(self.s.meta["schedules"][0]["on"])

    def test_a_broken_schedule_is_switched_off_and_reported(self):
        good = schedule.clean([{"text": "good", "kind": "every", "hours": 1}])[0]
        self.s.meta["schedules"] = [{"id": "x", "text": "bad", "kind": "daily", "on": True, "next": 1.0}, good]
        self.tick(time.time() + 3700)
        self.assertEqual(self.started, ["good"])
        self.assertFalse(self.s.meta["schedules"][0]["on"])
        self.assertTrue(any(e["kind"] == "error" and "schedule failed" in e["detail"] for e in self.s.events))

    def test_a_run_opens_its_task_again(self):
        sch = self.agent.set_schedules(self.s.id, [{"text": "check the news", "kind": "every", "hours": 1}])[0]
        self.agent.set_brief(self.s.id, tasks=[{"text": "old", "state": "accepted"}])
        done = lambda: Reply(None, [{"id": "c", "name": "tasks", "args": {"number": 2, "state": "done"}}])
        for n in (1, 2):
            self.replies[:] = [done(), Reply("done")]
            self.assertTrue(self.agent.run_schedule(self.s.id, sch))
            end = time.time() + 5
            while sum(e["kind"] == "done" for e in self.s.events) < n and time.time() < end:
                time.sleep(0.02)
            self.assertEqual([(t["text"], t["state"]) for t in self.s.meta["tasks"]], [("old", "accepted"), ("check the news", "review")])
            self.agent.set_brief(self.s.id, tasks=self.s.meta["tasks"])   # saving in the page keeps the link to the schedule
        self.r.busy = True
        self.assertFalse(self.agent.run_schedule(self.s.id, sch))
        self.r.busy = False


if __name__ == "__main__":
    unittest.main()
