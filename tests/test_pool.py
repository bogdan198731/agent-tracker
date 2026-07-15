"""The async execution pool: inline in sim (unchanged), concurrent in live.

Proves the two properties the concurrency rework rests on: the inline executor
finishes a step within the same call (so simulated runs are unchanged), and the
threaded executor actually runs disjoint steps at the same time (so live builds
stop being one-at-a-time).
"""

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from orchestrator import pool


class InlinePool(unittest.TestCase):
    def setUp(self):
        self.p = pool.select(live=False, max_workers=4)

    def test_submit_completes_in_place(self):
        key = ("T-1", 1, "build")
        self.assertEqual(self.p.status(key), "absent")
        self.p.submit(key, lambda t: {"ok": t}, "payload")
        self.assertEqual(self.p.status(key), "ready")   # inline: never 'running'
        self.assertTrue(self.p.busy())                  # result awaits collection
        self.assertTrue(self.p.has("T-1"))
        self.assertEqual(self.p.take(key), {"ok": "payload"})
        self.assertEqual(self.p.status(key), "absent")   # taken -> gone
        self.assertFalse(self.p.busy())                 # nothing outstanding
        self.assertFalse(self.p.has("T-1"))

    def test_submit_is_idempotent_per_key(self):
        key, calls = ("T-2", 1, "build"), []
        fn = lambda: calls.append(1) or len(calls)
        self.p.submit(key, fn)
        self.p.submit(key, fn)                           # ignored — already queued
        self.assertEqual(len(calls), 1)

    def test_take_reraises(self):
        key = ("T-3", 1, "review")

        def boom(_t):
            raise RuntimeError("agent exploded")

        self.p.submit(key, boom, {})
        with self.assertRaises(RuntimeError):
            self.p.take(key)


class ThreadedPool(unittest.TestCase):
    def test_disjoint_steps_run_concurrently(self):
        p = pool.select(live=True, max_workers=3)
        started = []
        gate = threading.Barrier(3, timeout=5)

        def work(t):
            started.append(time.time())
            gate.wait()          # all three must be running at once or this times out
            return t["id"]

        t0 = time.time()
        for i in range(3):
            p.submit((f"T-{i}", 1, "build"), work, {"id": f"T-{i}"})
        # right after submit the jobs are in flight, not finished
        self.assertTrue(p.busy())
        results = {p.take((f"T-{i}", 1, "build")) for i in range(3)}
        self.assertEqual(results, {"T-0", "T-1", "T-2"})
        self.assertFalse(p.busy())
        # the barrier only releases when all three are inside work() simultaneously,
        # so reaching here at all proves concurrency; time bound guards against regressions
        self.assertLess(time.time() - t0, 4.0)

    def test_reset_drops_tracking(self):
        p = pool.select(live=True, max_workers=2)
        p.submit(("T-9", 1, "build"), lambda: time.sleep(0.2))
        p.reset()
        self.assertEqual(p.status(("T-9", 1, "build")), "absent")


if __name__ == "__main__":
    unittest.main()
