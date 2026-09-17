"""The Codex CLI lane: dispatch, model parsing, and the exec wrapper.

A stub `codex` executable (env-overridden) stands in for the real CLI, so the
argv contract, output-file plumbing, token scraping, and provider routing are
all verified without a ChatGPT login or any spend.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import agents_live, codex_live, runners

STUB = '''import json, os, sys, time
args = sys.argv[1:]
prompt = sys.stdin.read()
out = args[args.index("-o") + 1]
with open(out, "w", encoding="utf-8") as f:
    f.write("Implemented the fix; the suite passes.\\nVERDICT: approve")
with open(out + ".argv", "w", encoding="utf-8") as f:
    json.dump({"args": args, "prompt_head": prompt[:60]}, f)
if os.environ.get("CODEX_STUB_FAIL"):
    print("fatal stub failure", file=sys.stderr)
    sys.exit(7)
if os.environ.get("CODEX_STUB_QUOTA"):
    print("ERROR codex_rmcp_client::oauth::refresh_transaction: error=failed to refresh "
          "OAuth tokens for server cloudflare-api", file=sys.stderr)
    limit = "You've hit your usage limit. Try again at Sep 19th, 2026 1:23 PM."
    print(json.dumps({"type": "error", "message": limit}))
    print(json.dumps({"type": "turn.failed", "error": {"message": limit}}))
    sys.exit(1)
if os.environ.get("CODEX_STUB_SLEEP"):
    time.sleep(float(os.environ["CODEX_STUB_SLEEP"]))
if os.environ.get("CODEX_STUB_SANDBOX_FAIL"):
    print("orchestrator_helper_launch_failed: codex-windows-sandbox-setup.exe is missing",
          file=sys.stderr)
print(json.dumps({"type": "turn.completed", "usage": {"total_tokens": 321}}))
'''


class Provider(unittest.TestCase):
    def test_desktop_child_process_binary_precedes_windowsapps_alias(self):
        with tempfile.TemporaryDirectory() as td:
            child_exe = Path(td) / "codex.exe"
            child_exe.touch()
            with mock.patch("orchestrator.codex_live._SANDBOX_BIN", child_exe), \
                 mock.patch("orchestrator.codex_live.shutil.which",
                            return_value="C:/Program Files/WindowsApps/codex.exe"):
                self.assertEqual(codex_live.codex_exe(), str(child_exe))

    def test_fresh_and_existing_databases_enroll_codex_non_destructively(self):
        root = Path(__file__).resolve().parent.parent
        schema = (root / "schema.sql").read_text(encoding="utf-8")
        migration = (root / "orchestrator" / "migrate.py").read_text(encoding="utf-8")
        for text in (schema, migration):
            self.assertIn("values ('codex', 'builder', 'codex'", text)
            self.assertIn("on conflict (id) do nothing", text)

    def test_agent_model_picker_exposes_codex(self):
        root = Path(__file__).resolve().parent.parent
        html = (root / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<option value="codex"></option>', html)

    def test_codex_models_route_to_the_cli_lane(self):
        self.assertEqual(runners.provider_of("codex"), "codex")
        self.assertEqual(runners.provider_of("codex/gpt-5.3-codex"), "codex")

    def test_lookalikes_still_route_to_openai(self):
        self.assertEqual(runners.provider_of("codex-mini-api"), "openai")
        self.assertEqual(runners.provider_of("gpt-5-codex"), "openai")

    def test_model_suffix_split(self):
        self.assertIsNone(codex_live.split_model("codex"))
        self.assertEqual(codex_live.split_model("codex/gpt-5.3-codex"), "gpt-5.3-codex")

    def test_only_transient_failures_retry(self):
        self.assertTrue(codex_live.retryable(codex_live.CodexTimeout("slow")))
        self.assertTrue(codex_live.retryable(codex_live.CodexError("429 rate limit")))
        self.assertFalse(codex_live.retryable(codex_live.CodexError("not logged in")))

    def test_reviewer_must_inspect_the_worktree_and_cite_evidence(self):
        ticket = {"id": "CX-1", "title": "header", "spec": {
            "goal": "smooth-scroll links", "constraints": [], "non_goals": []}}
        prompt = agents_live.reviewer_prompt(ticket, "diff --git a/header.ts b/header.ts")
        self.assertIn("CURRENT working tree", prompt)
        self.assertIn("Never infer absence", prompt)
        self.assertIn("EVIDENCE: relative/path:line", prompt)

    def test_speculative_review_cannot_block_a_passing_build(self):
        review = ("Smooth scrolling is missing from this diff. If a global stylesheet "
                  "already provides it, this is fine.\nVERDICT: changes")
        self.assertEqual(agents_live.parse_verdict(review), "approve")

    def test_concrete_review_with_file_evidence_can_block(self):
        review = ("The handler accepts an empty token.\n"
                  "EVIDENCE: src/auth/handler.py:41 - empty tokens bypass validation\n"
                  "VERDICT: changes")
        self.assertEqual(agents_live.parse_verdict(review), "changes")

    def test_last_exact_verdict_wins(self):
        review = ("The old response said:\nVERDICT: approve\n"
                  "EVIDENCE: src/auth.py:8 - current branch bypasses authentication\n"
                  "VERDICT: changes")
        self.assertEqual(agents_live.parse_verdict(review), "changes")

    def test_line_range_evidence_can_block(self):
        # EPIC-2-10's real review cited ranges and was silently downgraded to approve
        review = ("The subsystems are never wired into the game.\n"
                  "EVIDENCE: src/index.ts:1-401 - the main scene never calls battle or save\n"
                  "EVIDENCE: build.js:139–157 — only the dialogue modules are inlined\n"
                  "VERDICT: changes")
        self.assertEqual(agents_live.parse_verdict(review), "changes")
        self.assertIn("line range", agents_live.reviewer_prompt(
            {"id": "T", "title": "t", "spec": {"goal": "g"}}, "diff --git a/x b/x"))

    def test_a_no_diff_attempt_passes_only_on_an_explicit_approval(self):
        unsure = "I could not find the battle wiring anywhere."
        self.assertEqual(agents_live.parse_verdict(unsure), "approve")          # a diff: lenient
        for review in (unsure, unsure + "\nVERDICT: changes",
                       "VERDICT: approve\nOn reflection it is missing.\nVERDICT: changes"):
            self.assertEqual(agents_live.parse_verdict(review, explicit_approval=True), "changes")
        self.assertEqual(agents_live.parse_verdict("Already wired.\nVERDICT: approve",
                                                   explicit_approval=True), "approve")

    def test_every_reviewer_lane_applies_the_no_diff_rule(self):
        ticket = {"id": "T-1", "title": "wire it", "spec": {"goal": "g"},
                  "acceptance": [], "execution": {"attempt": 1}}
        unsure = {"text": "Could not verify the goal.", "usd": 0, "tokens": 1}
        with mock.patch("orchestrator.agents_live.run_claude", return_value=unsure):
            self.assertEqual(agents_live.run_reviewer(ticket, "wt", "")["verdict"], "changes")
            self.assertEqual(agents_live.run_reviewer(
                ticket, "wt", "diff --git a/x b/x\n+y")["verdict"], "approve")
        with mock.patch("orchestrator.codex_live.run_codex", return_value=unsure):
            self.assertEqual(codex_live.run_reviewer(ticket, "wt", "")["verdict"], "changes")
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_REVIEWER_MODEL": "ollama/qwen"}), \
             mock.patch("orchestrator.runners._openai_agent", return_value=unsure):
            self.assertEqual(runners.run_reviewer(ticket, "wt", "")["verdict"], "changes")

    def test_builder_is_told_nobody_answers_questions(self):
        ticket = {"id": "T-1", "title": "wire it", "acceptance": [],
                  "spec": {"goal": "g", "constraints": [], "non_goals": [], "files": []},
                  "execution": {"feedback": []}}
        with mock.patch("orchestrator.context.for_prompt", return_value=""):
            prompt = agents_live.builder_prompt(ticket)
        self.assertIn("nobody reads or answers questions", prompt)

    def test_recovery_prompt_is_bounded_and_safe(self):
        ticket = {"id": "CX-R", "title": "recover", "spec": {
            "goal": "fix header", "constraints": [], "non_goals": [], "files": []},
            "acceptance": [], "execution": {"attempt": 3}}
        with mock.patch("orchestrator.context.for_prompt", return_value=""):
            prompt = agents_live.recovery_prompt(ticket, "reviewer rejected smooth scroll")
        self.assertIn("ONE bounded pass", prompt)
        self.assertIn("RECOVERY: repaired", prompt)
        self.assertIn("RECOVERY: needs_human", prompt)
        self.assertIn("reviewer rejected smooth scroll", prompt)

    def test_recovery_prompt_treats_missing_dependency_as_repairable(self):
        ticket = {"id": "CX-R2", "title": "repair test environment", "spec": {
            "goal": "make the tilemap tests pass", "constraints": [],
            "non_goals": [], "files": ["src/scenes/WorldScene.ts"]},
            "acceptance": [{"kind": "command", "run": "npm run test"}],
            "execution": {"attempt": 3}}
        failure = "MISSING DEPENDENCY Cannot find dependency 'jsdom'"
        with mock.patch("orchestrator.context.for_prompt", return_value=""):
            prompt = agents_live.recovery_prompt(ticket, failure)
        self.assertIn("Reproducible local build and test failures are repair work", prompt)
        self.assertIn("declare the correct runtime/dev dependency", prompt)
        self.assertIn("planner omitted them from the predicted file footprint", prompt)
        self.assertIn("Do not hand-edit generated lockfiles", prompt)
        self.assertIn("Never repair `node_modules`", prompt)
        self.assertIn("requesting package's manifest", prompt)
        self.assertIn(failure, prompt)

    def test_recovery_prompt_treats_post_merge_incompatibility_as_repairable(self):
        ticket = {"id": "CX-R3", "title": "repair integration", "spec": {
            "goal": "keep sibling and ticket features working", "constraints": [],
            "non_goals": [], "files": ["src/feature.js"]},
            "acceptance": [{"kind": "command", "run": "npm run test"}],
            "execution": {"attempt": 3}}
        with mock.patch("orchestrator.context.for_prompt", return_value=""):
            prompt = agents_live.recovery_prompt(
                ticket,
                "Post-merge checks failed: ReferenceError: require is not defined",
            )
        self.assertIn("combined tree as the authoritative reproduction", prompt)
        self.assertIn("Cross-ticket incompatibilities", prompt)
        self.assertIn("already-merged sibling behavior", prompt)

    def test_worker_may_run_only_safe_deterministic_acceptance_commands(self):
        ticket = {"acceptance": [
            {"kind": "setup", "stage": "setup", "argv": ["npm", "install"]},
            {"kind": "command", "stage": "verify", "argv": ["npm", "run", "test"]},
            {"kind": "command", "stage": "verify", "run": "echo unsafe && whoami"},
        ]}
        tools = agents_live.worker_tools(ticket)
        self.assertIn("Bash(npm run test*)", tools)
        self.assertNotIn("Bash(npm install*)", tools)
        self.assertNotIn("whoami", tools)

    def test_recovery_action_parser_fails_safe(self):
        self.assertEqual(agents_live.parse_recovery("RECOVERY: retry"), "retry")
        self.assertEqual(agents_live.parse_recovery("`RECOVERY: repaired`"), "repaired")
        self.assertEqual(agents_live.parse_recovery("unclear response"), "needs_human")
        self.assertTrue(agents_live.recovery_contract_valid("RECOVERY: repaired"))
        self.assertFalse(agents_live.recovery_contract_valid("May I run npm test?"))


class ExecWrapper(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        (d / "stub.py").write_text(STUB, encoding="utf-8")
        stub = d / "codex.cmd"
        stub.write_text(f'@"{sys.executable}" "{d / "stub.py"}" %*\n', encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {"AGENT_TRACKER_CODEX_EXE": str(stub)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.dir.cleanup()

    def _argv_dump(self):
        dumps = list(Path(tempfile.gettempdir()).glob("codex_last_*.txt.argv"))
        latest = max(dumps, key=lambda p: p.stat().st_mtime)
        data = json.loads(latest.read_text(encoding="utf-8"))
        latest.unlink()
        return data

    def test_exec_contract_and_result_mapping(self):
        res = codex_live.run_codex("fix the bug", cwd="D:/somewhere",
                                   sandbox="workspace-write", model="codex/gpt-5.3-codex")
        self.assertIn("suite passes", res["text"])     # final message from -o file
        self.assertEqual(res["tokens"], 321)           # usage scraped from JSONL
        self.assertEqual(res["usd"], 0.0)              # subscription lane: no dollars
        self.assertFalse(res["is_error"])
        dump = self._argv_dump()
        args = dump["args"]
        self.assertEqual(args[args.index("-s") + 1], "workspace-write")
        self.assertEqual(args[args.index("-C") + 1], "D:/somewhere")
        self.assertEqual(args[args.index("-m") + 1], "gpt-5.3-codex")
        for flag in ("--skip-git-repo-check", "--ephemeral", "--json"):
            self.assertIn(flag, args)
        self.assertIn("fix the bug", dump["prompt_head"])   # prompt via stdin

    def test_reviewer_lane_is_read_only_and_parses_verdict(self):
        ticket = {"id": "CX-1", "title": "t",
                  "spec": {"goal": "g", "constraints": [], "non_goals": [], "files": []},
                  "acceptance": [], "execution": {"attempt": 1}}
        rev = codex_live.run_reviewer(ticket, "D:/somewhere", "diff --git a b")
        self.assertEqual(rev["verdict"], "approve")
        args = self._argv_dump()["args"]
        self.assertEqual(args[args.index("-s") + 1], "read-only")

    def test_nonzero_exit_is_error_even_when_final_message_exists(self):
        with mock.patch.dict(os.environ, {"CODEX_STUB_FAIL": "1"}):
            with self.assertRaisesRegex(codex_live.CodexError, "exit 7"):
                codex_live.run_codex("work", self.dir.name)

    def test_usage_limit_in_the_event_stream_is_the_reported_reason(self):
        # stderr holds only an unrelated MCP OAuth warning; the limit is in stdout events
        with mock.patch.dict(os.environ, {"CODEX_STUB_QUOTA": "1"}):
            with self.assertRaises(codex_live.CodexError) as caught:
                codex_live.run_codex("work", self.dir.name)
        message = str(caught.exception)
        self.assertEqual(message.count("usage limit"), 1)        # error + turn.failed deduped
        self.assertLess(message.index("usage limit"), message.index("cloudflare-api"))
        self.assertTrue(runners.provider_capacity_failure(caught.exception))

    def test_access_denied_startup_has_actionable_error(self):
        denied = PermissionError(13, "Access is denied")
        denied.winerror = 5
        with mock.patch("orchestrator.codex_live.subprocess.Popen", side_effect=denied):
            with self.assertRaisesRegex(codex_live.CodexError,
                                        "AGENT_TRACKER_CODEX_EXE"):
                codex_live.run_codex("work", self.dir.name)

    def test_exit_zero_sandbox_failure_cannot_advance_as_success(self):
        with mock.patch.dict(os.environ, {"CODEX_STUB_SANDBOX_FAIL": "1"}):
            with self.assertRaisesRegex(codex_live.CodexError,
                                        "sandbox infrastructure failed"):
                codex_live.run_codex("work", self.dir.name)

    def test_child_process_copy_requires_all_companions(self):
        d = Path(self.dir.name) / ".sandbox-bin"
        d.mkdir()
        exe = d / "codex.exe"
        exe.touch()
        self.assertIn("codex-windows-sandbox-setup.exe",
                      codex_live._missing_companions(str(exe)))
        for name in ("codex-windows-sandbox-setup.exe", "codex-command-runner.exe",
                     "codex-code-mode-host.exe"):
            (d / name).touch()
        self.assertEqual(codex_live._missing_companions(str(exe)), [])

    def test_codex_child_path_includes_ripgrep(self):
        with mock.patch("orchestrator.codex_live.shutil.which",
                        return_value="C:/tools/rg/rg.exe"), \
             mock.patch.dict(os.environ, {"PATH": "C:/Windows"}, clear=False):
            env = codex_live._codex_env()
        self.assertTrue(env["PATH"].startswith("C:\\tools\\rg" + os.pathsep))

    def test_timeout_terminates_the_process_tree(self):
        with mock.patch.dict(os.environ, {"CODEX_STUB_SLEEP": "2"}):
            with self.assertRaises(codex_live.CodexTimeout):
                codex_live.run_codex("work", self.dir.name, timeout=1)

    def test_streams_events_to_live_log(self):
        log = Path(self.dir.name) / "live.md"
        codex_live.run_codex("work", self.dir.name, log=log)
        text = log.read_text(encoding="utf-8")
        self.assertIn("turn.completed", text)
        self.assertIn("321 tokens", text)

    def test_token_usage_adds_input_and_output(self):
        usage = codex_live._usage_from_events(json.dumps({
            "usage": {"input_tokens": 200, "output_tokens": 121,
                      "cached_input_tokens": 100},
        }))
        self.assertEqual(usage["total_tokens"], 321)
        self.assertEqual(usage["cached_input_tokens"], 100)


class Dispatch(unittest.TestCase):
    def test_run_builder_routes_codex_models_to_the_cli_lane(self):
        ticket = {"id": "CX-2", "title": "t",
                  "spec": {"goal": "g", "constraints": [], "non_goals": [], "files": []},
                  "acceptance": [], "execution": {"attempt": 1, "model": "codex"}}
        with mock.patch("orchestrator.codex_live.run_builder",
                        return_value={"text": "ok", "usd": 0.0, "tokens": 5,
                                      "turns": 1, "is_error": False}) as m:
            res = runners.run_builder(ticket, "wt")
        m.assert_called_once()
        self.assertEqual(res["text"], "ok")

    def test_codex_builder_defers_sandbox_blocked_checks_to_harness(self):
        ticket = {"id": "CX-3", "title": "t",
                  "spec": {"goal": "g", "constraints": [], "non_goals": [], "files": []},
                  "acceptance": [{"kind": "command", "run": "npm run build"}],
                  "execution": {"attempt": 1, "model": "codex"}}
        with mock.patch("orchestrator.codex_live.run_codex",
                        return_value={"text": "ok", "usd": 0.0, "tokens": 5,
                                      "turns": 1, "is_error": False}) as run:
            codex_live.run_builder(ticket, "wt")
        prompt = run.call_args.args[0]
        self.assertIn("outer Agent Tracker harness", prompt)
        self.assertIn("spawn EPERM", prompt)
        self.assertIn("stop retrying", prompt)

    def test_codex_recovery_uses_write_sandbox_and_recovery_contract(self):
        ticket = {"id": "CX-4", "title": "t",
                  "spec": {"goal": "g", "constraints": [], "non_goals": [], "files": []},
                  "acceptance": [], "execution": {"attempt": 3, "model": "codex"}}
        result = {"text": "fixed\nRECOVERY: repaired", "usd": 0.0, "tokens": 5,
                  "turns": 1, "is_error": False}
        with mock.patch("orchestrator.context.for_prompt", return_value=""), \
             mock.patch("orchestrator.codex_live.run_codex", return_value=result) as run:
            out = codex_live.run_recovery(ticket, "wt", "broken")
        self.assertEqual(out["action"], "repaired")
        self.assertEqual(run.call_args.kwargs["sandbox"], "workspace-write")
        self.assertIn("ONE bounded pass", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
