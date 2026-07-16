"""The provider-agnostic runner: dispatch + the OpenAI-compatible agentic loop.

Verified against a local mock endpoint (no API key), proving a non-Claude agent
can drive file edits + tests through the same runner contract the backend uses.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import runners
from tests.mock_openai import MockOpenAI

STUB = "def add_one(n):\n    raise NotImplementedError\n"
FIX = "def add_one(n):\n    return n + 1\n"
TESTFILE = ("import unittest\nimport mathx\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_add_one(self):\n"
            "        self.assertEqual(mathx.add_one(4), 5)\n")

TICKET = {
    "id": "T-1", "title": "Implement add_one",
    "spec": {"goal": "add_one(n) returns n + 1", "constraints": [], "non_goals": [],
             "files": ["mathx.py"]},
    "acceptance": [{"kind": "command", "run": "python -m unittest discover -q", "expect": "exit 0"}],
    "execution": {"model": "mock-gpt", "attempt": 1},
}


class Dispatch(unittest.TestCase):
    def test_claude_models_route_to_cli(self):
        self.assertEqual(runners.provider_of("claude-opus-4-8"), "claude")
        self.assertEqual(runners.provider_of(None), "claude")

    def test_other_models_route_to_openai(self):
        self.assertEqual(runners.provider_of("gpt-4o"), "openai")
        self.assertEqual(runners.provider_of("ollama/qwen2.5-coder"), "openai")

    def test_claude_quota_failure_falls_back_to_codex_reviewer(self):
        result = {"verdict": "approve", "notes": "ok", "tokens": 1, "usd": 0}
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_FALLBACK_MODEL": "codex",
                                          "AGENT_TRACKER_REVIEWER_MODEL": ""}), \
             mock.patch("orchestrator.agents_live.run_reviewer",
                        side_effect=RuntimeError("You're out of extra usage; resets 6:30pm")), \
             mock.patch("orchestrator.codex_live.run_reviewer",
                        return_value=result) as fallback:
            out = runners.run_reviewer(TICKET, "wt", "diff")
        self.assertEqual(out["verdict"], "approve")
        self.assertEqual(fallback.call_args.kwargs["model"], "codex")

    def test_non_capacity_claude_failure_does_not_switch_provider(self):
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_REVIEWER_MODEL": ""}), \
             mock.patch("orchestrator.agents_live.run_reviewer",
                        side_effect=RuntimeError("invalid repository")), \
             mock.patch("orchestrator.codex_live.run_reviewer") as fallback:
            with self.assertRaisesRegex(RuntimeError, "invalid repository"):
                runners.run_reviewer(TICKET, "wt", "diff")
        fallback.assert_not_called()

    def test_claude_quota_failure_falls_back_for_builder_and_recovery(self):
        ticket = {**TICKET, "execution": {"model": "claude-haiku", "attempt": 1}}
        error = RuntimeError("usage limit reached; resets 6:30pm")
        builder_result = {"text": "built", "tokens": 1, "usd": 0}
        recovery_result = {"action": "retry", "notes": "ok", "tokens": 1, "usd": 0}
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_FALLBACK_MODEL": "codex"}), \
             mock.patch("orchestrator.agents_live.run_builder", side_effect=error), \
             mock.patch("orchestrator.codex_live.run_builder",
                        return_value=builder_result) as builder, \
             mock.patch("orchestrator.agents_live.run_recovery", side_effect=error), \
             mock.patch("orchestrator.codex_live.run_recovery",
                        return_value=recovery_result) as recovery:
            self.assertEqual(runners.run_builder(ticket, "wt")["text"], "built")
            self.assertEqual(runners.run_recovery(ticket, "wt", "broken")["action"], "retry")
        self.assertEqual(builder.call_args.kwargs["model"], "codex")
        self.assertEqual(recovery.call_args.kwargs["model"], "codex")


class PathSafety(unittest.TestCase):
    def test_nested_paths_stay_available(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "ticket"
            root.mkdir()
            self.assertEqual(runners._safe(root, "src/main.py"),
                             (root / "src/main.py").resolve())

    def test_prefix_sibling_does_not_bypass_the_worktree_guard(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "ticket"
            root.mkdir()
            with self.assertRaisesRegex(ValueError, "path escapes the worktree"):
                runners._safe(root, "../ticket-evil/pwn.txt")


class OpenAIBuilder(unittest.TestCase):
    def setUp(self):
        self._base = runners.OPENAI_BASE

    def tearDown(self):
        runners.OPENAI_BASE = self._base

    def test_builder_edits_worktree_and_passes_tests(self):
        with tempfile.TemporaryDirectory() as d:
            wt = Path(d)
            (wt / "mathx.py").write_text(STUB, encoding="utf-8")
            (wt / "test_mathx.py").write_text(TESTFILE, encoding="utf-8")

            with MockOpenAI({"path": "mathx.py", "content": FIX}) as base:
                runners.OPENAI_BASE = base
                res = runners.run_builder(TICKET, str(wt))

            self.assertIn("return n + 1", (wt / "mathx.py").read_text(encoding="utf-8"))
            self.assertGreater(res["tokens"], 0)      # usage captured from the endpoint
            self.assertEqual(res["usd"], 0.0)         # localhost endpoint is free
            passed = subprocess.run("python -m unittest discover -q", shell=True, cwd=wt,
                                    capture_output=True, text=True)
            self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_per_agent_endpoint_overrides_global(self):
        # Global base is unreachable; the ticket carries a per-agent endpoint, so a
        # gpt agent and a local agent could run in the same auction with different bases.
        with tempfile.TemporaryDirectory() as d:
            wt = Path(d)
            (wt / "mathx.py").write_text(STUB, encoding="utf-8")
            (wt / "test_mathx.py").write_text(TESTFILE, encoding="utf-8")
            with MockOpenAI({"path": "mathx.py", "content": FIX}) as base:
                runners.OPENAI_BASE = "http://127.0.0.1:1/v1"  # dead global on purpose
                ticket = {**TICKET, "execution": {
                    "model": "gpt-x", "attempt": 1, "assignee": "gpt-x",
                    "endpoint": {"base": base}}}
                runners.run_builder(ticket, str(wt))
            self.assertIn("return n + 1", (wt / "mathx.py").read_text(encoding="utf-8"))

    def test_key_env_slug(self):
        self.assertEqual(runners.key_env_for("gpt-4o-builder"), "AGENT_TRACKER_KEY_GPT_4O_BUILDER")

    def test_builder_streams_a_play_by_play_log(self):
        # the live log written turn by turn — what the UI tails during a build
        from orchestrator import sandbox
        with tempfile.TemporaryDirectory() as d:
            wt = Path(d)
            (wt / "mathx.py").write_text(STUB, encoding="utf-8")
            (wt / "test_mathx.py").write_text(TESTFILE, encoding="utf-8")
            with MockOpenAI({"path": "mathx.py", "content": FIX}) as base:
                runners.OPENAI_BASE = base
                runners.run_builder(TICKET, str(wt))
            log = sandbox.transcript_path(TICKET["id"], 1, "builder-log")
            body = log.read_text(encoding="utf-8")
        self.assertIn("→ write_file", body)          # tool call streamed
        self.assertIn("← wrote mathx.py", body)      # tool result streamed
        self.assertIn("→ run_tests", body)
        self.assertIn("## result", body)             # final message appended


class OpenAIReviewer(unittest.TestCase):
    def setUp(self):
        self._base = runners.OPENAI_BASE
        os.environ["AGENT_TRACKER_REVIEWER_MODEL"] = "mock-gpt"

    def tearDown(self):
        runners.OPENAI_BASE = self._base
        os.environ.pop("AGENT_TRACKER_REVIEWER_MODEL", None)

    def test_reviewer_returns_a_verdict(self):
        with MockOpenAI() as base:
            runners.OPENAI_BASE = base
            rev = runners.run_reviewer(TICKET, ".", "diff --git a/mathx.py b/mathx.py\n+ return n + 1")
        self.assertEqual(rev["verdict"], "approve")
        self.assertIn("verdict", rev["notes"].lower())


if __name__ == "__main__":
    unittest.main()
