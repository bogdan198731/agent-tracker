"""--watch turns the one-shot batch runner into a daemon: without it the loop
still stops after three idle sweeps; with it, quiescence is just a pause."""

import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator import orchestrator as orch

_IDLE_POOL = SimpleNamespace(busy=lambda: False)


class WatchLoop(unittest.TestCase):
    def test_batch_mode_stops_after_three_idle_sweeps(self):
        with mock.patch.object(orch, "tick", return_value=0) as tick, \
             mock.patch.object(orch, "POOL", _IDLE_POOL), \
             mock.patch.object(orch.time, "sleep"):
            orch.run(object())
        self.assertEqual(tick.call_count, 3)

    def test_a_move_resets_the_idle_countdown(self):
        with mock.patch.object(orch, "tick", side_effect=[0, 0, 1, 0, 0, 0]) as tick, \
             mock.patch.object(orch, "POOL", _IDLE_POOL), \
             mock.patch.object(orch.time, "sleep"):
            orch.run(object())
        self.assertEqual(tick.call_count, 6)

    def test_watch_mode_outlives_quiescence(self):
        with mock.patch.object(orch, "tick",
                               side_effect=[0] * 10 + [KeyboardInterrupt]) as tick, \
             mock.patch.object(orch, "POOL", _IDLE_POOL), \
             mock.patch.object(orch.time, "sleep"):
            with self.assertRaises(KeyboardInterrupt):
                orch.run(object(), watch=True)
        self.assertEqual(tick.call_count, 11)   # far past the batch cutoff


if __name__ == "__main__":
    unittest.main()
