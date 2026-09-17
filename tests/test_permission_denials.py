"""A worker that burns its turn budget on DENIED tool calls has hit a permission or
spec defect, not a crash. The denied calls become feedback for the next attempt, and
recovery is skipped: a recovery agent runs with the same grants and would be refused
identically, so a human decides instead."""

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator import agents_live
from orchestrator import orchestrator as orch

DENIALS = [
    {"tool_name": "Bash", "tool_input": {"command": "npm install --no-audit"}},
    {"tool_name": "Bash", "tool_input": {"command": "npm install --no-audit"}},
    {"tool_name": "Bash", "tool_input": {"command": "ls -la D:/Test/honney"}},
]
GRANTS = "Read,Edit,Write,Glob,Grep,Bash(npm run build*)"


def ticket(*, attempt=1, state="in_progress"):
    return {"id": "T-1", "title": "t", "state": state,
            "spec": {"goal": "g"}, "acceptance": [], "budget": {"attempts": 3},
            "risk": {}, "links": {"blocked_by": [], "blocks": [], "relates": []},
            "execution": {"attempt": attempt, "assignee": "builder-1",
                          "infra_retries": 0, "feedback": []}}


class _SpendCur:
    """Accepts only record_spend and reports 'not over budget'."""

    def execute(self, sql, params=None):
        assert "record_spend" in sql, sql

    def fetchone(self):
        return {"record_spend": False}


def _claude_run(payload: dict, allowed_tools: str = GRANTS):
    proc = mock.Mock(returncode=1)
    proc.communicate.return_value = (json.dumps(payload), "")
    with mock.patch.object(agents_live, "_claude_argv", return_value=["claude"]), \
         mock.patch.object(agents_live.subprocess, "Popen", return_value=proc), \
         mock.patch.object(agents_live.cancellation, "register"), \
         mock.patch.object(agents_live.cancellation, "unregister"):
        return agents_live.run_claude("prompt", cwd=".", allowed_tools=allowed_tools)


class DenialMessage(unittest.TestCase):
    def test_lists_denied_calls_with_retry_counts_and_the_grants(self):
        message = agents_live.denial_message(DENIALS, GRANTS)

        self.assertIn("npm install --no-audit", message)
        self.assertIn("tried 2x", message)          # retries collapsed, not repeated
        self.assertIn("ls -la D:/Test/honney", message)
        self.assertIn("Bash(npm run build*)", message)   # what WAS permitted


class ClassifyCliFailure(unittest.TestCase):
    def test_max_turns_with_denials_is_a_permission_defect(self):
        with self.assertRaises(agents_live.PermissionDenialExhausted) as caught:
            _claude_run({"is_error": True, "subtype": "error_max_turns",
                         "terminal_reason": "max_turns", "permission_denials": DENIALS})

        self.assertEqual(len(caught.exception.denials), 3)
        self.assertIn("npm install", str(caught.exception))

    def test_max_turns_without_denials_stays_a_plain_failure(self):
        with self.assertRaises(RuntimeError) as caught:
            _claude_run({"is_error": True, "subtype": "error_max_turns",
                         "result": "ran out of turns", "permission_denials": []})

        self.assertNotIsInstance(caught.exception, agents_live.PermissionDenialExhausted)


class OrchestratorHandling(unittest.TestCase):
    def _advance(self, t, error):
        with mock.patch.object(orch, "BACKEND", SimpleNamespace(live=True, build=None)), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump", return_value=("error", error)), \
             mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(_SpendCur(), t), 1)
        return transition.call_args.args

    def test_denied_worker_escalates_with_feedback_and_skips_recovery(self):
        error = agents_live.PermissionDenialExhausted(
            agents_live.denial_message(DENIALS, GRANTS), DENIALS)

        args = self._advance(ticket(), error)

        self.assertEqual(args[2], "needs_human")
        execution = args[4]["execution"]
        # No recovery_issue: the blocked branch then escalates straight to a human
        # instead of spending a recovery cycle that would be denied the same way.
        self.assertIsNone(execution["recovery_issue"])
        self.assertIn("npm install", execution["feedback"][-1])
        self.assertIn("permissions", args[4]["note"])

    def test_the_next_attempt_sees_the_denied_calls(self):
        error = agents_live.PermissionDenialExhausted(
            agents_live.denial_message(DENIALS, GRANTS), DENIALS)
        execution = self._advance(ticket(), error)[4]["execution"]

        resumed = ticket(attempt=2)
        resumed["execution"].update(feedback=execution["feedback"], resume_sandbox=True)
        prompt = agents_live.builder_prompt(resumed, "C:/sandboxes/t-1")

        self.assertIn("Feedback from previous attempt", prompt)
        self.assertIn("npm install", prompt)

    def test_a_plain_crash_still_goes_to_recovery(self):
        args = self._advance(ticket(), RuntimeError("claude CLI crashed"))

        self.assertEqual(args[2], "needs_human")
        self.assertIn("Builder crashed", args[4]["execution"]["recovery_issue"])


if __name__ == "__main__":
    unittest.main()
