"""Transient provider failures (timeouts, 429/5xx, connection resets) retry on their
own small cap and never consume budget.attempts — an attempt is work that was built
and judged by CI/review, so a flaky network must not escalate a healthy ticket."""

import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator import codex_live
from orchestrator import orchestrator as orch


def ticket(*, infra_retries=0, attempt=1, state="in_progress"):
    return {"id": "T-1", "title": "t", "state": state,
            "spec": {"goal": "g"}, "acceptance": [], "budget": {"attempts": 3},
            "risk": {}, "links": {"blocked_by": [], "blocks": [], "relates": []},
            "execution": {"attempt": attempt, "assignee": "codex",
                          "infra_retries": infra_retries, "feedback": []}}


class _SpendCur:
    """Accepts only record_spend and reports 'not over budget'."""

    def execute(self, sql, params=None):
        assert "record_spend" in sql, sql

    def fetchone(self):
        return {"record_spend": False}


class TransientFailures(unittest.TestCase):
    def _advance(self, t, error):
        with mock.patch.object(orch, "BACKEND", SimpleNamespace(live=True, build=None)), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump", return_value=("error", error)), \
             mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(_SpendCur(), t), 1)
        return transition.call_args.args

    def test_transient_failure_retries_without_consuming_an_attempt(self):
        args = self._advance(ticket(), codex_live.CodexTimeout("slow"))
        self.assertEqual(args[2:4], ("worker_failed_retry", "system:orchestrator"))
        execution = args[4]["execution"]
        self.assertEqual(execution["infra_retries"], 1)
        self.assertNotIn("attempt", execution)      # the work attempt is untouched

    def test_final_work_attempt_still_gets_transient_retries(self):
        # Previously a blip on the last attempt escalated straight to recovery.
        args = self._advance(ticket(attempt=3), codex_live.CodexError("429 rate limit"))
        self.assertEqual(args[2], "worker_failed_retry")

    def test_transient_retries_have_their_own_cap(self):
        with mock.patch.object(orch, "MAX_INFRA_RETRIES", 2):
            args = self._advance(ticket(infra_retries=2),
                                 codex_live.CodexTimeout("slow"))
        self.assertEqual(args[2], "worker_failed_exhausted")
        self.assertIn("transient", args[4]["execution"]["recovery_issue"].lower())

    def test_non_transient_crash_goes_to_recovery_not_retry(self):
        args = self._advance(ticket(), RuntimeError("claude CLI crashed"))
        self.assertEqual(args[2], "needs_human")
        self.assertTrue(args[4]["execution"]["resume_sandbox"])

    def test_completed_build_resets_the_transient_counter(self):
        result = {"note": "1 turns, $0.00", "tokens": 0, "usd": 0.0, "seconds": 0,
                  "diff_nonempty": True, "changed_files": ["f.py"]}
        with mock.patch.object(orch, "BACKEND", SimpleNamespace(live=True, build=None)), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump", return_value=("done", result)), \
             mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(_SpendCur(), ticket(infra_retries=2)), 1)
        args = transition.call_args.args
        self.assertEqual(args[2], "verification_requested")
        self.assertEqual(args[4]["execution"]["infra_retries"], 0)

    def test_worker_spawn_starts_with_a_fresh_transient_counter(self):
        t = ticket(infra_retries=2, state="queued")
        backend = SimpleNamespace(prepare_sandbox=mock.Mock())
        with mock.patch.object(orch, "BACKEND", backend), \
             mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(object(), t), 1)
        self.assertEqual(transition.call_args.args[4]["execution"]["infra_retries"], 0)


if __name__ == "__main__":
    unittest.main()
