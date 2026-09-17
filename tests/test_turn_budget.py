"""A hard ticket must not die on turns: workers get turns in proportion to the work,
know their exact shell grants up front, and an out-of-turns run's edits go through
the deterministic gates instead of being discarded. Failed runs are metered."""

import json
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator import agents_live, backends, codex_live, runners
from orchestrator import orchestrator as orch


def ticket(difficulty="hard", stack="node", **execution):
    return {"id": "T-1", "title": "wire the game", "state": "in_progress",
            "spec": {"goal": "g", "difficulty": difficulty, "stack": stack,
                     "constraints": [], "non_goals": [], "files": []},
            "acceptance": [{"kind": "command", "stage": "verify", "run": "npm run test",
                            "argv": ["npm", "run", "test"]}],
            "budget": {"attempts": 3}, "risk": {},
            "links": {"blocked_by": [], "blocks": [], "relates": []},
            "execution": {"attempt": 1, "assignee": "claude-sonnet", "infra_retries": 0,
                          "feedback": [], **execution}}


def claude_failure(payload):
    proc = mock.Mock(returncode=1)
    proc.communicate.return_value = (json.dumps(payload), "")
    with mock.patch.object(agents_live, "_claude_argv", return_value=["claude"]), \
         mock.patch.object(agents_live.subprocess, "Popen", return_value=proc), \
         mock.patch.object(agents_live.cancellation, "register"), \
         mock.patch.object(agents_live.cancellation, "unregister"):
        agents_live.run_claude("prompt", cwd=".", allowed_tools="Read")


class Turns(unittest.TestCase):
    def test_turns_and_timeouts_scale_with_difficulty(self):
        self.assertEqual([agents_live.worker_turns(ticket(d)) for d in ("easy", "medium", "hard")],
                         [25, 40, 60])
        self.assertEqual(agents_live.worker_timeout(ticket("easy")), 600)
        self.assertEqual(agents_live.worker_timeout(ticket("hard")), 1200)
        tight = ticket("hard", budget_remaining={"seconds": 300})
        self.assertEqual(agents_live.worker_timeout(tight), 300)   # still capped by the budget

    def test_every_worker_lane_uses_the_scaled_turns(self):
        done = {"text": "ok", "usd": 0, "tokens": 1, "turns": 3, "seconds": 1}
        with mock.patch.object(agents_live, "run_claude", return_value=done) as claude, \
             mock.patch("orchestrator.context.for_prompt", return_value=""):
            agents_live.run_builder(ticket("hard"), "wt")
            agents_live.run_recovery(ticket("hard"), "wt", "broken")
        self.assertEqual([c.kwargs["max_turns"] for c in claude.call_args_list], [60, 60])
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_BUILDER_MODEL": "ollama/qwen"}), \
             mock.patch.object(runners, "_openai_agent", return_value=done) as openai, \
             mock.patch("orchestrator.context.for_prompt", return_value=""):
            runners.run_builder({**ticket("medium"), "execution": {
                **ticket()["execution"], "model": "ollama/qwen"}}, "wt")
        self.assertEqual(openai.call_args.kwargs["max_turns"], 40)


class Grants(unittest.TestCase):
    def test_python_test_runner_is_granted_only_where_python_runs(self):
        self.assertNotIn("python -m unittest", agents_live.worker_tools(ticket(stack="node")))
        for stack in ("python", None):     # a Python project, or the default toy repo
            self.assertIn("Bash(python -m unittest*)", agents_live.worker_tools(ticket(stack=stack)))

    def test_the_builder_is_told_its_exact_commands_and_turns(self):
        done = {"text": "ok", "usd": 0, "tokens": 1, "turns": 3, "seconds": 1}
        with mock.patch.object(agents_live, "run_claude", return_value=done) as claude, \
             mock.patch("orchestrator.context.for_prompt", return_value=""):
            agents_live.run_builder(ticket("hard"), "wt")
        prompt = claude.call_args.args[0]
        self.assertIn("You have 60 turns", prompt)
        self.assertIn("- `npm run test`", prompt)
        self.assertIn("no `cd … &&` prefix", prompt)
        self.assertNotIn("python -m unittest", prompt)


class FailedRunsCarrySpend(unittest.TestCase):
    PAYLOAD = {"is_error": True, "subtype": "error_max_turns", "terminal_reason": "max_turns",
               "total_cost_usd": 0.42, "num_turns": 60,
               "usage": {"input_tokens": 1000, "output_tokens": 234}}

    def test_out_of_turns_is_its_own_failure_and_reports_what_it_spent(self):
        with self.assertRaises(agents_live.TurnBudgetExhausted) as caught:
            claude_failure(self.PAYLOAD)
        error = caught.exception
        self.assertNotIsInstance(error, agents_live.PermissionDenialExhausted)
        self.assertEqual((error.usd, error.tokens, error.turns), (0.42, 1234, 60))
        self.assertIn("error_max_turns", str(error))

    def test_refused_calls_are_still_an_out_of_turns_failure(self):
        payload = {**self.PAYLOAD, "permission_denials": [
            {"tool_name": "Bash", "tool_input": {"command": "ls src"}}]}
        with self.assertRaises(agents_live.PermissionDenialExhausted) as caught:
            claude_failure(payload)
        self.assertIsInstance(caught.exception, agents_live.TurnBudgetExhausted)
        self.assertEqual(caught.exception.usd, 0.42)

    def test_a_failed_provider_handoff_reports_every_attempts_spend(self):
        quota = RuntimeError("usage limit reached")
        quota.tokens, quota.usd, quota.seconds = 100, 0.10, 5.0
        backup = RuntimeError("codex exec failed: You've hit your usage limit")
        backup.tokens, backup.seconds = 50, 2.0
        t = {**ticket(), "execution": {**ticket()["execution"], "model": "claude-opus-5",
                                       "provider_fallbacks": [{"agent_id": "codex", "model": "codex"}]}}
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_FALLBACK_MODEL": ""}), \
             mock.patch.object(agents_live, "run_builder", side_effect=quota), \
             mock.patch.object(codex_live, "run_builder", side_effect=backup):
            with self.assertRaises(RuntimeError) as caught:
                runners.run_builder(t, "wt")
        self.assertEqual((caught.exception.tokens, caught.exception.seconds), (150, 7.0))
        self.assertAlmostEqual(caught.exception.usd, 0.10)


class UnfinishedWorkIsVerified(unittest.TestCase):
    def _build(self, error, diff_nonempty):
        with mock.patch.object(runners, "run_builder", side_effect=error), \
             mock.patch.object(backends.sandbox, "workdir", return_value="wt"), \
             mock.patch.object(backends.sandbox, "save_transcript"), \
             mock.patch.object(backends.sandbox, "run_setup", return_value=(True, [])), \
             mock.patch.object(backends.sandbox, "commit", return_value=diff_nonempty) as commit, \
             mock.patch.object(backends.sandbox, "changed_files", return_value=["src/index.ts"]):
            return backends.LiveBackend().build(ticket()), commit

    def test_edits_left_by_an_out_of_turns_run_go_to_the_gates(self):
        error = agents_live.TurnBudgetExhausted("claude failed (exit 1): error_max_turns")
        error.tokens, error.usd, error.seconds, error.turns = 900, 0.3, 140.0, 60
        result, commit = self._build(error, diff_nonempty=True)
        commit.assert_called_once()
        self.assertTrue(result["incomplete"])
        self.assertTrue(result["diff_nonempty"])
        self.assertEqual((result["tokens"], result["usd"]), (900, 0.3))
        self.assertIn("out of turns", result["note"])

    def test_an_out_of_turns_run_with_no_edits_still_fails(self):
        error = agents_live.PermissionDenialExhausted("refused", [{"tool_name": "Bash"}])
        with self.assertRaises(agents_live.PermissionDenialExhausted):
            self._build(error, diff_nonempty=False)

    def test_the_review_of_unfinished_work_needs_an_explicit_approval(self):
        t = ticket(incomplete_build=True)
        diff = "diff --git a/src/index.ts b/src/index.ts\n+wired"
        self.assertIn("ran out of turns", agents_live.reviewer_prompt(t, diff))
        unsure = {"text": "Looks partly done.", "usd": 0, "tokens": 1}
        with mock.patch.object(agents_live, "run_claude", return_value=unsure):
            self.assertEqual(agents_live.run_reviewer(t, "wt", diff)["verdict"], "changes")
            self.assertEqual(agents_live.run_reviewer(ticket(), "wt", diff)["verdict"], "approve")


class _Cur:
    def __init__(self, over=False):
        self.calls, self.over = [], over

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchone(self):
        return {"record_spend": self.over}


class Metering(unittest.TestCase):
    def _advance(self, t, phase_result, cur, backend=None):
        fake = backend or SimpleNamespace(live=True, build=None, review=None, recover=None)
        with mock.patch.object(orch, "BACKEND", fake), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump", return_value=phase_result), \
             mock.patch.object(orch, "record_provider_failover"), \
             mock.patch.object(orch, "transition") as transition:
            orch.advance(cur, t)
        return transition.call_args.args

    def test_a_failed_build_is_metered_with_its_real_cost(self):
        error = RuntimeError("claude failed (exit 1): boom")
        error.tokens, error.usd, error.seconds = 1234, 0.42, 95.4
        cur = _Cur()
        self._advance(ticket(), ("error", error), cur)
        sql, params = cur.calls[0]
        self.assertIn("record_spend", sql)
        self.assertEqual(params, ("T-1", 1, 1234, 0.42, 95, "builder"))

    def test_failing_runs_stop_at_the_budget_cap(self):
        error = RuntimeError("claude failed (exit 1): boom")
        error.tokens, error.usd, error.seconds = 1, 20.0, 1
        args = self._advance(ticket(), ("error", error), _Cur(over=True))
        self.assertEqual(args[2], "budget_exhausted")

    def test_a_crashed_reviewer_is_metered_too(self):
        error = RuntimeError("claude failed (exit 1): boom")
        error.tokens, error.usd, error.seconds = 10, 0.05, 3
        cur = _Cur()
        self._advance({**ticket(), "state": "in_review"}, ("error", error), cur)
        self.assertEqual(cur.calls[0][1][-1], "reviewer")

    def test_an_unfinished_build_is_marked_for_the_reviewer(self):
        result = {"tokens": 9, "usd": 0.1, "seconds": 3, "diff_nonempty": True,
                  "incomplete": True, "note": "out of turns", "changed_files": ["a"]}
        args = self._advance(ticket(), ("done", result), _Cur())
        self.assertEqual(args[2], "verification_requested")
        self.assertTrue(args[4]["execution"]["incomplete_build"])
        self.assertIn("ran out of turns", args[4]["note"])


if __name__ == "__main__":
    unittest.main()
