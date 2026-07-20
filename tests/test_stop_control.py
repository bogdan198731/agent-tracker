"""Human stop control: a stop event is the durable cross-process signal, the
local cancellation registry kills the runner tree fast, and the orchestrator
routes the stopped ticket to the human gate without spawning more agents."""

import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator import cancellation
from orchestrator import orchestrator as orch
from ui import server


class Registry(unittest.TestCase):
    def tearDown(self):
        cancellation.clear("STOP-1")

    def _sleeper(self):
        return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_cancel_kills_a_registered_runner(self):
        proc = self._sleeper()
        cancellation.register("STOP-1", proc)
        try:
            self.assertTrue(cancellation.cancel("STOP-1"))
            proc.wait(timeout=15)                      # killed, not sleeping 60s
            self.assertNotEqual(proc.returncode, 0)
            self.assertTrue(cancellation.cancelled("STOP-1"))
        finally:
            cancellation.unregister("STOP-1", proc)
            if proc.poll() is None:
                proc.kill()

    def test_stop_racing_the_spawn_still_kills(self):
        cancellation.cancel("STOP-1")                  # stop lands before the spawn
        proc = self._sleeper()
        try:
            cancellation.register("STOP-1", proc)
            proc.wait(timeout=15)
            self.assertNotEqual(proc.returncode, 0)
        finally:
            cancellation.unregister("STOP-1", proc)
            if proc.poll() is None:
                proc.kill()

    def test_ticketless_calls_are_never_tracked(self):
        proc = mock.Mock()
        cancellation.register(None, proc)              # planner/calibration lane
        cancellation.cancel("STOP-1")
        proc.kill.assert_not_called()

    def test_clear_forgets_the_mark(self):
        cancellation.cancel("STOP-1")
        cancellation.clear("STOP-1")
        self.assertFalse(cancellation.cancelled("STOP-1"))


class _StopCur:
    """Answers only the stop-signal events query."""

    def __init__(self, stop_seq, spawn_seq):
        self._row = {"stop_seq": stop_seq, "spawn_seq": spawn_seq}

    def execute(self, sql, params=None):
        assert "human.stop_requested" in sql, sql

    def fetchone(self):
        return self._row


class StopSignal(unittest.TestCase):
    def test_stop_after_spawn_is_pending(self):
        self.assertTrue(orch.stop_requested(_StopCur(5, 1), {"id": "T-1"}))

    def test_requeue_consumes_older_stops(self):
        self.assertFalse(orch.stop_requested(_StopCur(5, 9), {"id": "T-1"}))

    def test_no_stop_no_signal(self):
        self.assertFalse(orch.stop_requested(_StopCur(None, 1), {"id": "T-1"}))


def _ticket(state):
    return {"id": "T-1", "title": "t", "state": state, "spec": {"goal": "g"},
            "acceptance": [], "budget": {"attempts": 3}, "risk": {},
            "links": {"blocked_by": []},
            "execution": {"attempt": 1, "assignee": "codex"}}


class StopRouting(unittest.TestCase):
    def tearDown(self):
        cancellation.clear("T-1")

    def _advance(self, state, pool_status):
        pool = SimpleNamespace(status=lambda key: pool_status,
                               take=mock.Mock(side_effect=RuntimeError("killed")))
        with mock.patch.object(orch, "stop_requested", return_value=True), \
             mock.patch.object(orch, "POOL", pool), \
             mock.patch.object(orch, "transition") as transition:
            moved = orch.advance(_StopCur(5, 1), _ticket(state))
        return moved, transition

    def test_stopped_build_goes_to_the_human_gate(self):
        moved, transition = self._advance("in_progress", "ready")
        self.assertEqual(moved, 1)
        args = transition.call_args.args
        self.assertEqual(args[2:4], ("needs_human", "agent:codex"))
        execution = args[4]["execution"]
        self.assertTrue(execution["human_stopped"])
        self.assertTrue(execution["resume_sandbox"])       # work is preserved

    def test_stop_waits_for_the_killed_step_to_settle(self):
        moved, transition = self._advance("in_progress", "running")
        self.assertEqual(moved, 0)
        transition.assert_not_called()

    def test_stopped_blocked_ticket_escalates_without_recovery(self):
        moved, transition = self._advance("blocked", "absent")
        self.assertEqual(moved, 1)
        self.assertEqual(transition.call_args.args[2:4],
                         ("triage_escalated", "agent:triage-1"))

    def test_stop_covers_every_pumped_phase(self):
        for state, trigger in (("verifying", "checks_failed_exhausted"),
                               ("in_review", "review_flagged")):
            moved, transition = self._advance(state, "absent")
            self.assertEqual(moved, 1)
            self.assertEqual(transition.call_args.args[2], trigger)
            cancellation.clear("T-1")


class StopEndpoint(unittest.TestCase):
    def test_stop_writes_the_event_and_kills_locally(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"state": "in_progress"}
        with mock.patch.object(server.cancellation, "cancel",
                               return_value=True) as cancel:
            out = server.request_stop(conn, "T-1")
        cancel.assert_called_once_with("T-1")
        self.assertTrue(out["killed_local_runner"])
        sql = "\n".join(str(call.args[0]) for call in cur.execute.call_args_list)
        self.assertIn("human.stop_requested", sql)
        conn.commit.assert_called_once_with()

    def test_stop_refuses_tickets_with_nothing_running(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"state": "done"}
        with self.assertRaises(ValueError):
            server.request_stop(conn, "T-1")


if __name__ == "__main__":
    unittest.main()
