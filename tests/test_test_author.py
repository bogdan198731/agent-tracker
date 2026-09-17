"""Tests before code: a separate QA agent writes a ticket's acceptance tests before the
build, and the harness keeps the builder from changing them."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import agents_live, backends, runners, sandbox, test_author
from orchestrator import orchestrator as orch

TEST_FILE = "tests/test_qa_t1.py"
# Run as a script: `python -m unittest tests/...` would import a top-level `tests`
# package, which another installed distribution can shadow.
TEST_BODY = ("import sys, unittest\nfrom pathlib import Path\n"
             "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
             "from calc import add\n\n\nclass Add(unittest.TestCase):\n"
             "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n\n"
             "unittest.main()\n")
COMMAND_LINE = f'TEST COMMAND: ["python", "{TEST_FILE}"]'


def git_repo(root: Path, implemented: bool = False) -> Path:
    repo = root / "proj"
    repo.mkdir()
    body = "    return a + b\n" if implemented else "    raise NotImplementedError\n"
    (repo / "calc.py").write_text("def add(a, b):\n" + body, encoding="utf-8")
    for args in (["init", "-q"], ["checkout", "-q", "-b", "main"], ["config", "user.email", "t@t"],
                 ["config", "user.name", "t"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo


def make_ticket(repo: Path, **execution) -> dict:
    return {"id": "QA-T1", "title": "add numbers",
            "spec": {"repo": str(repo), "goal": "add(a, b) returns the sum",
                     "constraints": [], "non_goals": [], "files": ["calc.py"]},
            "acceptance": [{"kind": "command", "stage": "verify", "run": "python -m unittest",
                            "argv": ["python", "-m", "unittest"]}],
            "execution": {"attempt": 1, "feedback": [], **execution}}


def fake_qa(files: dict, text: str):
    def run(ticket, worktree):
        for path, body in files.items():
            target = Path(worktree) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
        return {"text": text, "tokens": 50, "usd": 0.02, "seconds": 3.0,
                "agent_id": "qa-1", "model": "claude-sonnet-5"}
    return run


class SandboxCase(unittest.TestCase):
    """A real git repo and ticket worktree; the harness's runs/ folder in a temp dir."""

    implemented = False

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.tmp.name)
        self.repo = git_repo(root, self.implemented)
        self.runs = mock.patch.object(sandbox, "RUNS", root / "runs")
        self.runs.start()
        self.ticket = make_ticket(self.repo)
        self.wt = sandbox.create(self.ticket["id"], self.repo)

    def tearDown(self):
        sandbox.remove(self.ticket["id"], self.repo)
        self.runs.stop()
        self.tmp.cleanup()

    def author(self, files, text):
        with mock.patch.object(runners, "run_test_author", side_effect=fake_qa(files, text)):
            return test_author.author(self.ticket)


class WhenAndWhat(SandboxCase):
    def test_tests_are_written_once_per_goal(self):
        self.assertTrue(test_author.needed(self.ticket))
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_TESTS_FIRST": "0"}):
            self.assertFalse(test_author.needed(self.ticket))
        self.assertFalse(test_author.needed({**self.ticket, "spec": {**self.ticket["spec"], "tests_first": False}}))

        outcome = self.author({TEST_FILE: TEST_BODY}, COMMAND_LINE)
        written = {**self.ticket, "execution": {"tests": outcome["record"]}}
        self.assertFalse(test_author.needed(written))
        new_goal = {**written, "spec": {**written["spec"], "goal": "add(a, b) returns a + b + 1"}}
        self.assertTrue(test_author.needed(new_goal))
        skipped = {**self.ticket, "execution": {"tests": test_author.skipped(self.ticket, "no agent")}}
        self.assertFalse(test_author.needed(skipped))   # logged once; a new goal tries again

    def test_the_test_command_must_be_a_shell_free_argv_that_runs_the_tests(self):
        created = ["tests/acceptance/qa-t1.test.mjs"]
        parse = test_author.parse_command
        self.assertEqual(parse('done\nTEST COMMAND: ["node", "--test", "tests/acceptance/qa-t1.test.mjs"]', created),
                         ["node", "--test", "tests/acceptance/qa-t1.test.mjs"])
        self.assertEqual(parse('TEST COMMAND: ["npx", "vitest", "run", "tests/acceptance"]', created),
                         ["npx", "vitest", "run", "tests/acceptance"])
        for bad in ("no command line",
                    'TEST COMMAND: ["bash", "-c", "node tests/acceptance/qa-t1.test.mjs"]',
                    'TEST COMMAND: ["node", "--test", "tests/acceptance/qa-t1.test.mjs;rm"]',
                    'TEST COMMAND: ["npm", "test"]',
                    "TEST COMMAND: node --test tests/acceptance/qa-t1.test.mjs"):
            self.assertIsNone(parse(bad, created), bad)


class Ownership(SandboxCase):
    def test_only_new_test_files_survive_and_are_committed(self):
        outcome = self.author({TEST_FILE: TEST_BODY, "calc.py": "def add(a, b):\n    return 5\n",
                               "helper.py": "x = 1\n"}, "Wrote the tests.\n" + COMMAND_LINE)
        record = outcome["record"]
        self.assertEqual([item["path"] for item in record["files"]], [TEST_FILE])
        self.assertEqual(record["command"], ["python", TEST_FILE])
        self.assertEqual(sorted(record["discarded"]), ["calc.py", "helper.py"])
        self.assertIn("NotImplementedError", (self.wt / "calc.py").read_text(encoding="utf-8"))
        self.assertFalse((self.wt / "helper.py").exists())
        self.assertTrue(record["red_before_build"])      # fails until the goal is implemented
        self.assertEqual((record["agent"], record["model"]), ("qa-1", "claude-sonnet-5"))
        self.assertEqual((outcome["tokens"], outcome["usd"]), (50, 0.02))
        log = subprocess.run(["git", "log", "--format=%s", "-1"], cwd=self.wt, capture_output=True, text=True)
        self.assertEqual(log.stdout.strip(), "QA-T1 acceptance tests")
        copy = test_author.copies_dir("QA-T1") / TEST_FILE
        self.assertEqual(copy.read_text(encoding="utf-8"), TEST_BODY)

    def test_unusable_output_fails_with_its_spend_and_leaves_nothing_behind(self):
        with self.assertRaises(test_author.TestAuthoringFailed) as caught:
            self.author({"calc.py": "def add(a, b):\n    return a + b\n"}, COMMAND_LINE)
        self.assertIn("no test files", str(caught.exception))
        self.assertEqual(caught.exception.tokens, 50)
        with self.assertRaises(test_author.TestAuthoringFailed) as caught:
            self.author({TEST_FILE: TEST_BODY}, "I wrote tests but forgot the command.")
        self.assertIn("TEST COMMAND", str(caught.exception))
        self.assertFalse((self.wt / TEST_FILE).exists())
        self.assertIn("NotImplementedError", (self.wt / "calc.py").read_text(encoding="utf-8"))

    def test_a_crashed_qa_run_leaves_no_half_written_tests(self):
        def crash(ticket, worktree):
            (Path(worktree) / "tests").mkdir()
            (Path(worktree) / TEST_FILE).write_text("import unitt", encoding="utf-8")
            raise RuntimeError("claude failed (exit 1): error_max_turns")
        with mock.patch.object(runners, "run_test_author", side_effect=crash):
            with self.assertRaises(RuntimeError):
                test_author.author(self.ticket)
        self.assertFalse((self.wt / TEST_FILE).exists())

    def test_the_builder_cannot_change_or_delete_the_tests(self):
        record = self.author({TEST_FILE: TEST_BODY}, COMMAND_LINE)["record"]
        ticket = {**self.ticket, "execution": {"tests": record}}
        self.assertEqual(test_author.enforce(ticket), [])
        (self.wt / TEST_FILE).write_text("import unittest\n", encoding="utf-8")   # weakened
        subprocess.run(["git", "commit", "-qam", "builder"], cwd=self.wt, check=True)
        self.assertEqual(test_author.enforce(ticket), [TEST_FILE])
        self.assertEqual((self.wt / TEST_FILE).read_text(encoding="utf-8"), TEST_BODY)
        status = subprocess.run(["git", "status", "--porcelain", "--", "tests"], cwd=self.wt,
                                capture_output=True, text=True)
        self.assertEqual(status.stdout.strip(), "")                                  # restore committed
        (self.wt / TEST_FILE).unlink()
        self.assertEqual(test_author.enforce(ticket), [TEST_FILE])
        self.assertTrue((self.wt / TEST_FILE).is_file())


class AlreadyImplemented(SandboxCase):
    implemented = True

    def test_tests_that_pass_before_the_build_are_flagged(self):
        record = self.author({TEST_FILE: TEST_BODY}, COMMAND_LINE)["record"]
        self.assertFalse(record["red_before_build"])
        self.assertIn("already pass", record["note"])


class GateAndPrompts(SandboxCase):
    def test_the_tests_join_the_gate_and_every_prompt(self):
        record = self.author({TEST_FILE: TEST_BODY}, COMMAND_LINE)["record"]
        ticket = {**self.ticket, "execution": {**self.ticket["execution"], "tests": record}}
        job = test_author.apply(dict(ticket))
        self.assertEqual(job["acceptance"][-1]["argv"], ["python", TEST_FILE])
        self.assertEqual(len(test_author.apply(dict(job))["acceptance"]), len(job["acceptance"]))
        self.assertEqual(len(ticket["acceptance"]), 1)                      # stored contract untouched
        self.assertIn(f"Bash(python {TEST_FILE}*)", agents_live.worker_tools(job))
        with mock.patch("orchestrator.context.for_prompt", return_value=""):
            self.assertIn("Acceptance tests written before you started", agents_live.builder_prompt(job))
            self.assertIn(TEST_FILE, agents_live.recovery_prompt(job, "checks failed"))
        self.assertIn(f"QA agent before the build are part of the passing gate: {TEST_FILE}",
                      agents_live.reviewer_prompt(job, "diff --git a/calc.py b/calc.py"))

    def test_checks_run_the_authored_tests_as_written(self):
        # real git, real commands: the builder weakens the test instead of implementing add()
        record = self.author({TEST_FILE: TEST_BODY}, COMMAND_LINE)["record"]
        job = orch.with_gates({**self.ticket, "acceptance": [],
                               "execution": {**self.ticket["execution"], "tests": record}})
        (self.wt / TEST_FILE).write_text("print('ok')\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-qam", "QA-T1 attempt 1"], cwd=self.wt, check=True)
        green, failures = backends.LiveBackend().run_checks(job)
        self.assertFalse(green)
        self.assertIn("restored them", failures[0])
        self.assertIn("NotImplementedError", failures[1])
        (self.wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-qam", "QA-T1 attempt 2"], cwd=self.wt, check=True)
        self.assertEqual(backends.LiveBackend().run_checks(job), (True, []))

    def test_checks_explain_a_restore_when_they_fail(self):
        with mock.patch.object(test_author, "enforce", return_value=[TEST_FILE]), \
             mock.patch.object(sandbox, "run_acceptance", return_value=(False, ["$ python -m unittest\nFAIL"])):
            green, failures = backends.LiveBackend().run_checks(self.ticket)
        self.assertFalse(green)
        self.assertIn(f"restored them: {TEST_FILE}", failures[0])


class _Cur:
    def __init__(self, qa_agent=None):
        self.calls, self.qa_agent = [], qa_agent

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        sql = self.calls[-1][0]
        if "from agents" in sql:
            return self.qa_agent
        return {"record_spend": False}


class QueuedStep(unittest.TestCase):
    RECORD = {"files": [{"path": TEST_FILE, "sha256": "abc"}], "command": ["python", "-m", "unittest", TEST_FILE],
              "goal_sha": "g", "red_before_build": True, "discarded": [], "agent": "qa-1", "model": "m"}

    def advance(self, pump, needed=True, status="absent"):
        ticket = {"id": "QA-T1", "state": "queued", "spec": {"goal": "g"}, "acceptance": [],
                  "budget": {"attempts": 3}, "risk": {}, "links": {},
                  "execution": {"attempt": 1, "assignee": "builder-1"}}
        backend = SimpleNamespace(live=True, prepare_sandbox=mock.Mock(), author_tests=mock.Mock())
        cur = _Cur()
        with mock.patch.object(orch, "BACKEND", backend), \
             mock.patch.object(orch, "POOL", mock.Mock(status=mock.Mock(return_value=status))), \
             mock.patch.object(orch, "_pump", return_value=pump), \
             mock.patch.object(test_author, "needed", return_value=needed), \
             mock.patch.object(test_author, "enforce", return_value=[]) as enforce, \
             mock.patch.object(orch, "transition") as transition:
            moved = orch.advance(cur, ticket)
        return moved, backend, cur, transition, enforce

    def test_authored_tests_are_metered_logged_and_recorded_on_spawn(self):
        outcome = {"record": self.RECORD, "tokens": 50, "usd": 0.02, "seconds": 3.0}
        moved, backend, cur, transition, _ = self.advance(("done", outcome), status="ready")
        backend.prepare_sandbox.assert_not_called()          # prepared before the QA run started
        self.assertEqual(moved, 1)
        self.assertEqual(transition.call_args.args[2], "worker_spawned")
        self.assertEqual(transition.call_args.args[4]["execution"]["tests"], self.RECORD)
        spend = next(params for sql, params in cur.calls if "record_spend" in sql)
        self.assertEqual(spend, ("QA-T1", 1, 50, 0.02, 3))
        self.assertTrue(any("'tester'" in sql for sql, _ in cur.calls if "record_spend" in sql))
        event = next(params for sql, params in cur.calls if "insert into events" in sql)
        self.assertEqual(event[1], "ticket.tests_authored")
        self.assertEqual(json.loads(event[2])["files"], [TEST_FILE])

    def test_a_failed_qa_run_is_skipped_visibly_and_the_build_goes_on(self):
        error = test_author.TestAuthoringFailed("the QA agent wrote no test files")
        error.tokens, error.usd, error.seconds = 40, 0.01, 2
        moved, _, cur, transition, _ = self.advance(("error", error), status="ready")
        self.assertEqual(transition.call_args.args[2], "worker_spawned")
        record = transition.call_args.args[4]["execution"]["tests"]
        self.assertIn("wrote no test files", record["skipped"])
        event = next(params for sql, params in cur.calls if "insert into events" in sql)
        self.assertEqual(event[1], "ticket.tests_skipped")
        self.assertTrue(any("record_spend" in sql and params[-1] == "tester" for sql, params in cur.calls))

    def test_the_build_waits_while_the_qa_agent_works(self):
        moved, backend, _, transition, _ = self.advance(("running", None))
        self.assertEqual(moved, 0)
        backend.prepare_sandbox.assert_called_once()
        transition.assert_not_called()

    def test_recorded_tests_are_reinstalled_into_a_fresh_worktree(self):
        moved, backend, _, transition, enforce = self.advance(("done", None), needed=False)
        backend.prepare_sandbox.assert_called_once()
        enforce.assert_called_once()
        self.assertNotIn("tests", transition.call_args.args[4]["execution"])

    def test_a_registered_qa_agent_writes_the_tests(self):
        cur = _Cur(qa_agent={"id": "qa-sonnet", "model": "claude-sonnet-5", "reputation": {}})
        job = {"id": "QA-T1", "budget": {}, "acceptance": [], "execution": {}}
        with mock.patch.object(orch, "remaining_budget", return_value={"seconds": 60, "tokens": 9}):
            orch.prepare_tester(cur, job)
        self.assertEqual(job["execution"]["tester_route"], {"agent_id": "qa-sonnet", "model": "claude-sonnet-5"})
        done = {"text": "ok", "tokens": 1, "usd": 0, "turns": 1, "seconds": 1}
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_TESTER_MODEL": ""}), \
             mock.patch.object(agents_live, "run_test_author", return_value=done) as claude:
            result = runners.run_test_author({**job, "spec": {}}, "wt")
        self.assertEqual(claude.call_args.kwargs["model"], "claude-sonnet-5")
        self.assertEqual(result["agent_id"], "qa-sonnet")


if __name__ == "__main__":
    unittest.main()
