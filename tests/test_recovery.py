"""Bounded recovery-agent orchestration and backend behavior."""

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator import agents_live, backends, orchestrator as orch


def ticket(*, cycles=0):
    return {
        "id": "R-1", "title": "recover me", "state": "blocked",
        "spec": {"goal": "g", "constraints": [], "non_goals": [], "files": []},
        "acceptance": [], "budget": {"attempts": 3}, "risk": {},
        "execution": {"attempt": 3, "feedback": [], "recovery_cycles": cycles,
                      "recovery_issue": "reviewer rejected valid behavior"},
    }


class Orchestration(unittest.TestCase):
    def test_resumed_run_keeps_escalation_evidence_for_builder(self):
        t = ticket()
        t["state"] = "queued"
        t["execution"].update({
            "resume_sandbox": True,
            "recovery_issue": "Resolve conflict markers in package.json",
            "feedback": ["preserve both sibling features"],
        })
        backend = SimpleNamespace(prepare_sandbox=mock.Mock())
        with mock.patch.object(orch, "BACKEND", backend), \
             mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(object(), t), 1)
        execution = transition.call_args.args[4]["execution"]
        self.assertEqual(execution["recovery_cycles"], 0)
        self.assertFalse(execution["resume_sandbox"])
        self.assertEqual(execution["feedback"], [
            "preserve both sibling features",
            "Resolve conflict markers in package.json",
        ])

    def test_resolved_recovery_returns_through_ci(self):
        result = {"resolved": True, "action": "retry", "notes": "false rejection",
                  "tokens": 0, "usd": 0, "changed_files": []}
        with mock.patch.object(orch, "BACKEND", SimpleNamespace(live=False, recover=None)), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump", return_value=("done", result)), \
             mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(object(), ticket()), 1)
        args = transition.call_args.args
        self.assertEqual(args[2:4], ("recovery_completed", "agent:recovery-1"))
        execution = transition.call_args.args[4]["execution"]
        self.assertEqual(execution["recovery_cycles"], 1)
        self.assertIsNone(execution["recovery_issue"])

    def test_unresolved_recovery_escalates(self):
        result = {"resolved": False, "action": "needs_human", "notes": "ambiguous",
                  "tokens": 0, "usd": 0, "changed_files": []}
        with mock.patch.object(orch, "BACKEND", SimpleNamespace(live=False, recover=None)), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump", return_value=("done", result)), \
             mock.patch.object(orch, "transition") as transition:
            orch.advance(object(), ticket())
        self.assertEqual(transition.call_args.args[2:4],
                         ("triage_escalated", "agent:recovery-1"))

    def test_cycle_limit_escalates_without_running_another_agent(self):
        with mock.patch.object(orch, "MAX_RECOVERY_CYCLES", 1), \
             mock.patch.object(orch, "BACKEND", SimpleNamespace(live=False)), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump") as pump, \
             mock.patch.object(orch, "transition") as transition:
            orch.advance(object(), ticket(cycles=1))
        pump.assert_not_called()
        self.assertEqual(transition.call_args.args[2], "triage_escalated")


class LiveBackend(unittest.TestCase):
    def test_repaired_work_is_committed_before_verification(self):
        t = ticket()
        result = {"action": "repaired", "notes": "fixed\nRECOVERY: repaired",
                  "tokens": 10, "usd": 0.01, "seconds": 2}
        with mock.patch("orchestrator.backends.sandbox.workdir", return_value="wt"), \
             mock.patch("orchestrator.backends.sandbox.run_acceptance",
                        return_value=(True, [])), \
             mock.patch("orchestrator.backends.sandbox.working_tree_fingerprint",
                        side_effect=["before", "after"]), \
             mock.patch("orchestrator.backends.runners.run_recovery", return_value=result), \
             mock.patch("orchestrator.backends.sandbox.save_transcript"), \
             mock.patch("orchestrator.backends.sandbox.run_setup", return_value=(True, [])), \
             mock.patch("orchestrator.backends.sandbox.commit") as commit, \
             mock.patch("orchestrator.backends.sandbox.changed_files", return_value=["x.py"]):
            out = backends.LiveBackend().recover(t)
        commit.assert_called_once_with(t, 3)
        self.assertTrue(out["resolved"])
        self.assertEqual(out["changed_files"], ["x.py"])

    def test_malformed_response_with_a_real_edit_is_still_validated(self):
        t = ticket()
        result = {"action": "needs_human", "contract_valid": False,
                  "notes": "Created vitest.setup.ts. May I run npm test?",
                  "tokens": 10, "usd": 0.01, "seconds": 2}
        with mock.patch("orchestrator.backends.sandbox.workdir", return_value="wt"), \
             mock.patch("orchestrator.backends.sandbox.run_acceptance",
                        return_value=(True, [])), \
             mock.patch("orchestrator.backends.sandbox.working_tree_fingerprint",
                        side_effect=["clean", "edited"]), \
             mock.patch("orchestrator.backends.runners.run_recovery", return_value=result), \
             mock.patch("orchestrator.backends.sandbox.save_transcript"), \
             mock.patch("orchestrator.backends.sandbox.run_setup", return_value=(True, [])), \
             mock.patch("orchestrator.backends.sandbox.commit") as commit, \
             mock.patch("orchestrator.backends.sandbox.changed_files",
                        return_value=["vitest.setup.ts"]):
            out = backends.LiveBackend().recover(t)
        self.assertTrue(out["resolved"])
        self.assertEqual(out["action"], "repaired")
        self.assertIn("candidate repair", out["notes"])
        commit.assert_called_once_with(t, 3)

    def test_malformed_response_without_an_edit_still_needs_human(self):
        t = ticket()
        result = {"action": "needs_human", "contract_valid": False,
                  "notes": "I am unsure", "tokens": 1, "usd": 0, "seconds": 1}
        with mock.patch("orchestrator.backends.sandbox.workdir", return_value="wt"), \
             mock.patch("orchestrator.backends.sandbox.run_acceptance",
                        return_value=(True, [])), \
             mock.patch("orchestrator.backends.sandbox.working_tree_fingerprint",
                        side_effect=["same", "same"]), \
             mock.patch("orchestrator.backends.runners.run_recovery", return_value=result), \
             mock.patch("orchestrator.backends.sandbox.save_transcript"), \
             mock.patch("orchestrator.backends.sandbox.changed_files", return_value=[]):
            out = backends.LiveBackend().recover(t)
        self.assertFalse(out["resolved"])
        self.assertEqual(out["action"], "needs_human")

    def test_fresh_acceptance_failure_is_sent_to_recovery_agent(self):
        t = ticket()
        result = {"action": "repaired", "contract_valid": True,
                  "notes": "RECOVERY: repaired", "tokens": 1, "usd": 0, "seconds": 1}
        failure = "$ npm run test\nCannot find module 'phaser3spectorjs'"
        with mock.patch("orchestrator.backends.sandbox.workdir", return_value="wt"), \
             mock.patch("orchestrator.backends.sandbox.run_acceptance",
                        return_value=(False, [failure])), \
             mock.patch("orchestrator.backends.sandbox.working_tree_fingerprint",
                        side_effect=["before", "after"]), \
             mock.patch("orchestrator.backends.runners.run_recovery",
                        return_value=result) as recover, \
             mock.patch("orchestrator.backends.sandbox.save_transcript"), \
             mock.patch("orchestrator.backends.sandbox.run_setup", return_value=(True, [])), \
             mock.patch("orchestrator.backends.sandbox.commit"), \
             mock.patch("orchestrator.backends.sandbox.changed_files", return_value=[]):
            backends.LiveBackend().recover(t)
        issue = recover.call_args.args[2]
        self.assertIn("Fresh deterministic recovery preflight: FAIL", issue)
        self.assertIn("phaser3spectorjs", issue)

    def test_generated_only_edit_is_retry_not_a_claimed_repair(self):
        t = ticket()
        result = {"action": "repaired", "contract_valid": True,
                  "notes": "edited node_modules\nRECOVERY: repaired",
                  "tokens": 1, "usd": 0, "seconds": 1}
        with mock.patch("orchestrator.backends.sandbox.workdir", return_value="wt"), \
             mock.patch("orchestrator.backends.sandbox.run_acceptance",
                        return_value=(False, ["missing module"])), \
             mock.patch("orchestrator.backends.sandbox.working_tree_fingerprint",
                        side_effect=["same", "same"]), \
             mock.patch("orchestrator.backends.runners.run_recovery", return_value=result), \
             mock.patch("orchestrator.backends.sandbox.save_transcript"), \
             mock.patch("orchestrator.backends.sandbox.run_setup", return_value=(True, [])), \
             mock.patch("orchestrator.backends.sandbox.commit"), \
             mock.patch("orchestrator.backends.sandbox.changed_files", return_value=[]):
            out = backends.LiveBackend().recover(t)
        self.assertTrue(out["resolved"])
        self.assertEqual(out["action"], "retry")
        self.assertIn("ignored/generated paths", out["notes"])


class ClaudeDiagnostics(unittest.TestCase):
    # run_claude spawns via Popen (so a human stop can kill the tree); the fake
    # matches that surface: communicate() -> (stdout, stderr) plus returncode.
    @staticmethod
    def _proc(returncode, stdout, stderr=""):
        proc = mock.Mock(returncode=returncode)
        proc.communicate.return_value = (stdout, stderr)
        return proc

    def test_cli_worker_disables_ambient_plugins_and_mcp_servers(self):
        response = {"is_error": False, "result": "done", "usage": {}}
        proc = self._proc(0, json.dumps(response))
        with mock.patch("orchestrator.agents_live._claude_argv", return_value=["claude"]), \
             mock.patch("orchestrator.agents_live.subprocess.Popen", return_value=proc) as run:
            agents_live.run_claude("work", ".", "Read")

        argv = run.call_args.args[0]
        self.assertIn("--safe-mode", argv)

    def test_cli_only_advertises_tools_that_can_be_allowed(self):
        response = {"is_error": False, "result": "done", "usage": {}}
        proc = self._proc(0, json.dumps(response))
        with mock.patch("orchestrator.agents_live._claude_argv", return_value=["claude"]), \
             mock.patch("orchestrator.agents_live.subprocess.Popen", return_value=proc) as run:
            agents_live.run_claude("work", ".", "Read,Bash(python -m unittest*)")

        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Bash")

    def test_cli_can_run_a_tool_free_planner_call(self):
        response = {"is_error": False, "result": "[]", "usage": {}}
        proc = self._proc(0, json.dumps(response))
        with mock.patch("orchestrator.agents_live._claude_argv", return_value=["claude"]), \
             mock.patch("orchestrator.agents_live.subprocess.Popen", return_value=proc) as run:
            agents_live.run_claude("plan", ".", "", max_turns=2)

        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--tools") + 1], "")

    def test_cli_returns_structured_output_as_json_text(self):
        response = {"is_error": False, "result": "", "usage": {},
                    "structured_output": [{"q": "Language?", "why": "stack",
                                           "suggest": "Python"}]}
        proc = self._proc(0, json.dumps(response))
        schema = {"type": "array"}
        with mock.patch("orchestrator.agents_live._claude_argv", return_value=["claude"]), \
             mock.patch("orchestrator.agents_live.subprocess.Popen", return_value=proc) as run:
            result = agents_live.run_claude("plan", ".", "", json_schema=schema)

        argv = run.call_args.args[0]
        self.assertIn("--json-schema", argv)
        self.assertEqual(json.loads(result["text"]), response["structured_output"])

    def test_structured_cli_failure_never_becomes_an_empty_error(self):
        response = {"is_error": True, "subtype": "error_max_turns",
                    "terminal_reason": "max_turns", "permission_denials": ["Bash(npm test)"]}
        proc = self._proc(1, json.dumps(response))
        with mock.patch("orchestrator.agents_live._claude_argv", return_value=["claude"]), \
             mock.patch("orchestrator.agents_live.subprocess.Popen", return_value=proc):
            with self.assertRaisesRegex(RuntimeError, "error_max_turns"):
                agents_live.run_claude("work", ".", "Read")


if __name__ == "__main__":
    unittest.main()
