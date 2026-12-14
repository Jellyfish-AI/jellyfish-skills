#!/usr/bin/env python3
"""Checks attention.py against made-up session logs.

    python3 test_attention.py
"""
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

import attention

DAY = date(2026, 11, 10)


def at(hh, mm, day=10):
    return datetime(2026, 11, day, hh, mm).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class Session:
    """Writes one session's log, the way Claude Code lays it out on disk."""

    def __init__(self, root, sid):
        self.sid, self.path, self.n = sid, os.path.join(root, "project-SECRET-DIR", sid + ".jsonl"), 0
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    def add(self, ts, uuid=None, **e):
        self.n += 1
        e.update(timestamp=ts, sessionId=self.sid, uuid=uuid or f"{self.sid}-{self.n}")
        with open(self.path, "a") as f:
            f.write(json.dumps(e) + "\n")
        return e["uuid"]

    def prompt(self, ts, mode=None, **kw):
        e = {"type": "user", "origin": {"kind": "human"}, "message": {"content": "SECRET PROMPT"}}
        if mode:
            e["permissionMode"] = mode
        return self.add(ts, **e, **kw)

    def tool(self, ts):
        self.add(ts, type="assistant", message={"stop_reason": "tool_use", "content": [{"type": "tool_use", "input": "SECRET"}]})
        self.add(ts, type="user", toolUseResult="SECRET OUTPUT", message={"content": [{"type": "tool_result"}]})

    def stop(self, ts, **kw):
        return self.add(ts, type="assistant", message={"stop_reason": "end_turn", "content": "SECRET ANSWER"}, **kw)


class Attention(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name

        a = Session(root, "a")
        first_prompt = a.prompt(at(10, 0), mode="auto")
        a.tool(at(10, 2))
        a.add(at(10, 4), type="assistant", isSidechain=True, message={"content": "SECRET SUBAGENT"})
        last = a.stop(at(10, 10))
        a.prompt(at(10, 30), mode="default")                    # waited 20 minutes
        a.stop(at(10, 35))
        a.add(at(10, 36), type="user", message={"content": "[Request interrupted by user]"})
        a.prompt(at(20, 0))                                     # over 8 hours later: parked, not waiting

        b = Session(root, "b")                                  # overlaps a's first turn
        b.prompt(at(10, 5))
        b.stop(at(10, 20))

        c = Session(root, "c")                                  # a fork of a: copies a's first turn
        c.prompt(at(10, 0), uuid=first_prompt, mode="auto")
        c.stop(at(10, 10), uuid=last)
        c.prompt(at(9, 0, day=11))
        c.stop(at(9, 5, day=11))

        d = Session(root, "d")                                  # stops, then a background task wakes it
        d.prompt(at(14, 0))
        d.stop(at(14, 5))
        d.add(at(15, 0), type="user", origin={"kind": "task-notification"}, message={"content": "<task-notification>"})
        d.stop(at(15, 2))

        e = Session(root, "e")                                  # runs while d is quiet
        e.prompt(at(14, 30))
        e.stop(at(14, 40))

        self.r = attention.analyse(root, days=30, today=DAY + timedelta(days=1), scheduled_ids=set())

    def tearDown(self):
        self.tmp.cleanup()

    def test_peak(self):
        # a and b overlap; the fork's copy of a's turn and d's quiet hour don't add to it
        self.assertEqual(self.r["peak_30"], 2)
        self.assertEqual(self.r["day_counts"], {"1": 1, "2": 1, "3": 0, "4+": 0})

    def test_waiting(self):
        self.assertEqual(self.r["median_wait_minutes"], 20)
        self.assertAlmostEqual(self.r["wait_hours"], 20 / 60)

    def test_prompts_and_approval(self):
        self.assertEqual(self.r["prompts"], 7)                  # the interrupt and the notification aren't prompts
        self.assertEqual(self.r["sessions"], 5)
        self.assertEqual(self.r["auto_30"], 0.5)                # of the two prompts with a recorded mode

    def test_report_keeps_no_text(self):
        page = attention.render(self.r)
        self.assertNotIn("SECRET", page)
        self.assertNotIn('id="v-all"', page)                    # no scheduled tasks, so no toggle
        self.assertEqual(self.r["scheduled_sessions"], 0)
        self.assertIsNone(self.r["with_scheduled"])


class Scheduled(unittest.TestCase):
    """Scheduled tasks are left out of the main numbers, however the logs mark them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name

        a = Session(root, "a")                                  # the one session a person is working in
        a.prompt(at(10, 0))
        a.stop(at(10, 30))

        f = Session(root, "f")                                  # the run's prompt carries the task's id
        f.add(at(10, 5), type="user", scheduledTaskId="t1", origin={"kind": "human"}, message={"content": "SECRET TASK"})
        f.stop(at(10, 20))
        f.prompt(at(11, 0))                                     # a reply typed into the run still belongs to it
        f.stop(at(11, 5))

        g = Session(root, "g")                                  # only the desktop app's record says it's scheduled
        g.prompt(at(10, 6))
        g.stop(at(10, 20))

        h = Session(root, "h")                                  # the run's prompt is wrapped in the task's tag
        h.add(at(10, 7), type="user", origin={"kind": "human"}, promptSource="sdk",
              message={"content": [{"type": "text", "text": '<scheduled-task name="SECRET">SECRET</scheduled-task>'}]})
        h.stop(at(10, 20))

        k = Session(root, "k")                                  # older runs: a hidden note, then the task's prompt
        k.add(at(10, 8), type="user", isMeta=True,
              message={"content": "This is an automated run of a scheduled task. The user is not present. SECRET"})
        k.add(at(10, 8), type="user", message={"content": "SECRET TASK"})
        k.stop(at(10, 20))

        i = Session(root, "i")                                  # a person's session that a schedule also wakes
        i.prompt(at(14, 0))
        i.stop(at(14, 5))
        i.add(at(14, 30), type="user", origin={"kind": "task-notification", "subkind": "scheduled-trigger"},
              message={"content": "SECRET"})
        i.tool(at(14, 31))
        i.stop(at(14, 40))

        m = Session(root, "m")                                  # overlaps only the scheduled part of i
        m.prompt(at(14, 32))
        m.stop(at(14, 38))

        self.r = attention.analyse(root, days=30, today=DAY + timedelta(days=1), scheduled_ids={"g"})

    def tearDown(self):
        self.tmp.cleanup()

    def test_left_out(self):
        self.assertEqual(self.r["peak_30"], 1)
        self.assertEqual(self.r["prompts"], 3)                  # a, i and m
        self.assertEqual(self.r["sessions"], 3)
        self.assertEqual(self.r["scheduled_sessions"], 5)       # f, g, h, k, and i's scheduled turn

    def test_added_back(self):
        everything = self.r["with_scheduled"]
        self.assertEqual(everything["peak_30"], 5)              # a, f, g, h and k at 10:08
        self.assertEqual(everything["day_counts"], {"1": 0, "2": 0, "3": 0, "4+": 1})
        self.assertEqual(everything["sessions"], 7)

    def test_report_has_both_views(self):
        page = attention.render(self.r)
        self.assertIn('id="v-all"', page)
        self.assertIn("1 session working at once.", page)
        self.assertIn("5 sessions working at once counting scheduled tasks.", page)
        self.assertNotIn("SECRET", page)


if __name__ == "__main__":
    unittest.main()
