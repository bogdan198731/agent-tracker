"""The provider-agnostic runner: dispatch + the OpenAI-compatible agentic loop.

Verified against a local mock endpoint (no API key), proving a non-Claude agent
can drive file edits + tests through the same runner contract the backend uses.
"""

import io
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from orchestrator import orchestrator as orch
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

    def test_ollama_models_use_the_openai_compatible_ollama_lane(self):
        self.assertEqual(runners.provider_of("ollama/qwen2.5-coder"), "ollama")

    def test_openai_compatible_hosts_are_distinct_quota_boundaries(self):
        self.assertNotEqual(
            runners.provider_key("gpt-4o", {"base": "https://api.openai.com/v1"}),
            runners.provider_key("qwen", {"base": "http://localhost:11434/v1"}),
        )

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

    def test_claude_session_limit_falls_back_to_registered_codex_planner(self):
        routing = {"assignee": "planner-1", "model": None, "endpoint": {},
                   "provider_fallbacks": [
                       {"agent_id": "codex", "model": "codex"}]}
        failovers = []
        with mock.patch("orchestrator.agents_live.run_claude",
                        side_effect=RuntimeError(
                            "You've hit your session limit · resets 10:50pm "
                            "(Europe/Bucharest)")), \
             mock.patch("orchestrator.codex_live.run_codex",
                        return_value={"text": '[{"title":"x"}]', "tokens": 4,
                                      "usd": 0.0, "seconds": 1.0}):
            out = runners.run_planner("Decompose the epic", routing, failovers.append)
        self.assertEqual(out, '[{"title":"x"}]')
        self.assertEqual(failovers[0]["role"], "planner")
        self.assertEqual(failovers[0]["to"]["agent_id"], "codex")

    def test_planner_question_schema_carries_ui_template_options(self):
        result = {"text": '{"questions":[]}', "tokens": 1, "usd": 0.0, "seconds": 0.1}
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_PLANNER_MODEL": ""}), \
             mock.patch.object(runners.agents_live, "run_claude",
                               return_value=result) as run:
            runners.run_planner("produce clarifying questions for this UI")
        schema = run.call_args.kwargs["json_schema"]
        item = schema["properties"]["questions"]["items"]
        self.assertEqual(item["properties"]["kind"]["enum"], ["text", "ui_template"])
        options = item["properties"]["options"]
        self.assertEqual(options["maxItems"], 3)
        self.assertIn("layout", options["items"]["required"])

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

    def test_codex_quota_failure_uses_registered_claude_route(self):
        ticket = {**TICKET, "execution": {
            "model": "codex", "assignee": "codex", "attempt": 1,
            "provider_fallbacks": [
                {"agent_id": "claude-backup", "model": "claude-sonnet-5"}],
        }}
        result = {"text": "built", "tokens": 1, "usd": 0}
        with mock.patch("orchestrator.codex_live.run_builder",
                        side_effect=RuntimeError("usage limit reached")), \
             mock.patch("orchestrator.agents_live.run_builder",
                        return_value=result) as fallback:
            out = runners.run_builder(ticket, "wt")
        self.assertEqual(out["text"], "built")
        self.assertEqual(out["provider_failover"]["from"]["provider"], "codex")
        self.assertEqual(out["provider_failover"]["to"]["agent_id"], "claude-backup")
        self.assertEqual(fallback.call_args.kwargs["model"], "claude-sonnet-5")

    def test_codex_non_capacity_failure_does_not_switch(self):
        ticket = {**TICKET, "execution": {
            "model": "codex", "assignee": "codex", "attempt": 1,
            "provider_fallbacks": [
                {"agent_id": "claude-backup", "model": "claude-sonnet-5"}],
        }}
        with mock.patch("orchestrator.codex_live.run_builder",
                        side_effect=RuntimeError("invalid repository")), \
             mock.patch("orchestrator.agents_live.run_builder") as fallback:
            with self.assertRaisesRegex(RuntimeError, "invalid repository"):
                runners.run_builder(ticket, "wt")
        fallback.assert_not_called()

    def test_non_capacity_error_in_backup_stops_the_failover_chain(self):
        ticket = {**TICKET, "execution": {
            "model": "codex", "assignee": "codex", "attempt": 1,
            "provider_fallbacks": [
                {"agent_id": "claude-backup", "model": "claude-sonnet-5"},
                {"agent_id": "local", "model": "qwen",
                 "endpoint": {"base": "http://localhost:11434/v1"}}],
        }}
        with mock.patch("orchestrator.codex_live.run_builder",
                        side_effect=RuntimeError("usage limit reached")), \
             mock.patch("orchestrator.agents_live.run_builder",
                        side_effect=RuntimeError("invalid repository")), \
             mock.patch("orchestrator.runners._openai_agent") as third:
            with self.assertRaisesRegex(RuntimeError, "invalid repository"):
                runners.run_builder(ticket, "wt")
        third.assert_not_called()

    def test_failed_capacity_attempt_usage_is_included_in_success(self):
        ticket = {**TICKET, "execution": {
            "model": "codex", "assignee": "codex", "attempt": 1,
            "provider_fallbacks": [
                {"agent_id": "claude-backup", "model": "claude-sonnet-5"}],
        }}
        error = RuntimeError("usage limit reached")
        error.tokens, error.seconds, error.usd = 7, 2.5, 0.03
        result = {"text": "built", "tokens": 11, "seconds": 3.0, "usd": 0.05}
        with mock.patch("orchestrator.codex_live.run_builder", side_effect=error), \
             mock.patch("orchestrator.agents_live.run_builder", return_value=result):
            out = runners.run_builder(ticket, "wt")
        self.assertEqual(out["tokens"], 18)
        self.assertEqual(out["seconds"], 5.5)
        self.assertAlmostEqual(out["usd"], 0.08)
        self.assertEqual(out["provider_failover"]["failed_attempts"][0]["tokens"], 7)

    def test_dispatch_builds_calibrated_cross_provider_failover_routes(self):
        cur = mock.Mock()
        cur.fetchall.return_value = [
            {"id": "same-claude", "model": "claude-haiku", "reputation": {}},
            {"id": "codex", "model": "codex", "reputation": {
                "rep": 1.0, "optimism": 1.0, "true_cost": {"medium": 0.1}}},
            {"id": "local", "model": "qwen", "reputation": {
                "base_url": "http://localhost:11434/v1", "rep": 1.0,
                "optimism": 1.0, "true_cost": {"medium": 0.05}}},
        ]
        routes = orch.provider_failover_routes(
            cur, {"spec": {"difficulty": "medium"}},
            {"assignee": "primary", "model": "claude-sonnet-5"})
        self.assertEqual([r["agent_id"] for r in routes], ["local", "codex"])
        self.assertEqual(routes[0]["endpoint"]["base"], "http://localhost:11434/v1")
        self.assertEqual(cur.execute.call_args.args[1], (["builder"],))

    def test_successful_switch_is_written_to_the_audit_log(self):
        cur = mock.Mock()
        failover = {"role": "builder", "from": {"provider": "claude"},
                    "to": {"provider": "codex", "agent_id": "codex"},
                    "reason": "usage limit reached", "remaining": []}
        orch.record_provider_failover(cur, "T-1", {"provider_failover": failover})
        sql, params = cur.execute.call_args.args
        self.assertIn("provider.failover", sql)
        self.assertEqual(params[0], "T-1")
        self.assertEqual(__import__("json").loads(params[1]), failover)

    def test_unusable_backup_is_skipped_and_every_reason_is_reported(self):
        # Claude out of quota -> a local model that cannot load (HTTP 500) -> Codex out
        # of quota: the 500 must not end the chain, and the final error must not hide
        # that the other providers were out of quota.
        ticket = {**TICKET, "execution": {
            "model": "claude-opus-5", "assignee": "claude-opus", "attempt": 1,
            "provider_fallbacks": [
                {"agent_id": "ollama", "model": "ollama/gpt-oss:20b",
                 "endpoint": {"base": "http://127.0.0.1:11434/v1"}},
                {"agent_id": "codex", "model": "codex"}]}}
        broken = urllib.error.HTTPError("http://127.0.0.1:11434/v1/chat/completions", 500,
                                        'Internal Server Error: tensor "blk.0" size overflow',
                                        {}, None)
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_FALLBACK_MODEL": ""}), \
             mock.patch("orchestrator.agents_live.run_builder",
                        side_effect=RuntimeError("Claude usage limit reached")), \
             mock.patch("orchestrator.runners._openai_agent", side_effect=broken), \
             mock.patch("orchestrator.codex_live.run_builder",
                        side_effect=RuntimeError("codex exec failed (exit 1): "
                                                 "You've hit your usage limit")) as codex:
            with self.assertRaises(RuntimeError) as caught:
                runners.run_builder(ticket, "wt")
        codex.assert_called_once()
        message = str(caught.exception)
        for reason in ("Claude usage limit reached", "size overflow", "hit your usage limit"):
            self.assertIn(reason, message)

    def test_http_errors_carry_the_providers_explanation(self):
        body = io.BytesIO(b'{"error": {"message": "tensor \\"blk.0\\" size overflow"}}')
        error = urllib.error.HTTPError("http://x/v1/chat/completions", 500,
                                       "Internal Server Error", {}, body)
        with mock.patch("orchestrator.runners.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                runners._chat("ollama/gpt-oss:20b", [], [], "http://x/v1", None)
        self.assertEqual(caught.exception.code, 500)               # status-based routing unchanged
        self.assertIn('tensor "blk.0" size overflow', str(caught.exception))
        self.assertTrue(runners.provider_server_failure(caught.exception))
        self.assertFalse(runners.provider_capacity_failure(caught.exception))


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
            passed = subprocess.run([sys.executable, "-m", "unittest", "discover", "-q"],
                                    cwd=wt, capture_output=True, text=True)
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


class CapacityDetection(unittest.TestCase):
    """Typed HTTP errors decide failover by status code; strings are only the
    fallback for CLI lanes, and loose words in build output no longer count."""

    @staticmethod
    def _http_error(code, msg):
        import urllib.error
        return urllib.error.HTTPError("http://api.example/v1", code, msg, None, None)

    def test_status_code_authorizes_failover(self):
        for code in (402, 429, 503, 529):
            self.assertTrue(runners.provider_capacity_failure(
                self._http_error(code, "anything at all")), code)

    def test_status_code_vetoes_failover_whatever_the_body_says(self):
        # a 500 whose message mentions "rate limit" is a server bug, not capacity
        self.assertFalse(runners.provider_capacity_failure(
            self._http_error(500, "handler crashed computing rate limit stats")))

    def test_chained_http_errors_are_recognized(self):
        try:
            try:
                raise self._http_error(429, "Too Many Requests")
            except Exception as inner:
                raise RuntimeError("planner call failed") from inner
        except RuntimeError as exc:
            self.assertTrue(runners.provider_capacity_failure(exc))

    def test_endpoint_outage_authorizes_another_provider(self):
        import urllib.error
        self.assertTrue(runners.provider_capacity_failure(
            urllib.error.URLError(ConnectionRefusedError("offline"))))

    def test_build_output_containing_capacity_is_not_a_quota_signal(self):
        self.assertFalse(runners.provider_capacity_failure(
            RuntimeError("test_capacity_planner failed: queue capacity exceeded")))

    def test_quota_exceeded_message_is_recognized(self):
        # OpenAI's actual insufficient-credit message never said "insufficient_quota"
        self.assertTrue(runners.provider_capacity_failure(
            RuntimeError("You exceeded your current quota, please check your plan")))

    def test_cli_limit_phrases_still_work(self):
        for message in ("You're out of extra usage; resets 6:30pm",
                        "usage limit reached; resets 6:30pm",
                        "API Error: 429 rate_limit_error", "Overloaded"):
            self.assertTrue(runners.provider_capacity_failure(RuntimeError(message)),
                            message)


if __name__ == "__main__":
    unittest.main()
