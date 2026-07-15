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

from orchestrator import codex_live, runners

STUB = '''import json, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
out = args[args.index("-o") + 1]
with open(out, "w", encoding="utf-8") as f:
    f.write("Implemented the fix; the suite passes.\\nVERDICT: approve")
with open(out + ".argv", "w", encoding="utf-8") as f:
    json.dump({"args": args, "prompt_head": prompt[:60]}, f)
print(json.dumps({"type": "turn.completed", "usage": {"total_tokens": 321}}))
'''


class Provider(unittest.TestCase):
    def test_codex_models_route_to_the_cli_lane(self):
        self.assertEqual(runners.provider_of("codex"), "codex")
        self.assertEqual(runners.provider_of("codex/gpt-5.3-codex"), "codex")

    def test_lookalikes_still_route_to_openai(self):
        self.assertEqual(runners.provider_of("codex-mini-api"), "openai")
        self.assertEqual(runners.provider_of("gpt-5-codex"), "openai")

    def test_model_suffix_split(self):
        self.assertIsNone(codex_live.split_model("codex"))
        self.assertEqual(codex_live.split_model("codex/gpt-5.3-codex"), "gpt-5.3-codex")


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


if __name__ == "__main__":
    unittest.main()
