"""Per-project CONTEXT.md: pure rendering, change-aware writing, prompt injection.

gather() needs the DB and is covered by the e2e; everything else is testable
here — including that the builder's prompt actually carries the project memory.
"""

import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import agents_live, context

PROJECT = {
    "repo": "D:/x", "goals": ["build a calculator app"],
    "decisions": [{"q": "Which language?", "a": "Python 3, stdlib only"}],
    "modules": [{"file": "engine.py", "ticket": "EPIC-1-2", "goal": "arithmetic engine"}],
    "issues": [{"id": "EPIC-1-3", "title": "Scientific Functions", "state": "escalated",
                "goal": "sin/cos/tan", "note": "sandbox prepare failed: locked"}],
    "gotchas": [{"id": "kb://epic-1-2", "title": "float rounding",
                 "body": "round display values to 12 significant digits"}],
    "history": [{"id": "EPIC-1-2", "title": "Arithmetic Engine", "state": "done", "attempts": 2}],
}


class Render(unittest.TestCase):
    def test_all_sections_present_and_populated(self):
        md = context.render(PROJECT)
        self.assertIn("# Project context", md)
        self.assertIn("**Which language?** Python 3, stdlib only", md)
        self.assertIn("`engine.py` — arithmetic engine (EPIC-1-2)", md)
        self.assertIn("Known issues", md)
        self.assertIn("sandbox prepare failed: locked", md)
        self.assertIn("float rounding", md)
        self.assertIn("Arithmetic Engine — done (2 attempts)", md)

    def test_empty_sections_are_omitted(self):
        md = context.render({"repo": "x", "goals": [], "decisions": [], "modules": [],
                             "issues": [], "gotchas": [], "history": []})
        for h in ("Decisions", "Module map", "Known issues", "Gotchas", "Build history"):
            self.assertNotIn(h, md)


class Write(unittest.TestCase):
    def _git_repo(self, d):
        repo = Path(d) / "proj"
        repo.mkdir()
        for args in (["init", "-q"], ["checkout", "-q", "-b", "main"],
                     ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                     ["commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        return repo

    def test_git_mode_commits_so_worktrees_inherit_it(self):
        with tempfile.TemporaryDirectory() as d:
            repo = self._git_repo(d)
            self.assertTrue(context.write(repo, "# ctx v1\n"))
            log = subprocess.run(["git", "log", "--oneline"], cwd=repo,
                                 capture_output=True, text=True).stdout
            self.assertIn("context: refresh project context", log)
            # unchanged content -> no rewrite, no commit noise
            self.assertFalse(context.write(repo, "# ctx v1\n"))
            log2 = subprocess.run(["git", "log", "--oneline"], cwd=repo,
                                  capture_output=True, text=True).stdout
            self.assertEqual(log.count("context:"), log2.count("context:"))

    def test_plain_folder_gets_the_file_without_git(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / "plain"
            folder.mkdir()
            self.assertTrue(context.write(folder, "# ctx\n"))
            self.assertTrue((folder / "CONTEXT.md").exists())
            self.assertFalse((folder / ".git").exists())

    def test_missing_folder_is_a_noop(self):
        self.assertFalse(context.write(Path("Z:/does/not/exist"), "# ctx\n"))


class PromptInjection(unittest.TestCase):
    def test_builder_prompt_carries_the_project_memory(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "CONTEXT.md").write_text(
                "# Project context\n- **Which DB?** SQLite via sqlite3\n", encoding="utf-8")
            ticket = {"id": "T-1", "title": "fix rounding bug",
                      "spec": {"goal": "display shows 0.30000000000000004", "repo": d,
                               "constraints": [], "non_goals": [], "files": []},
                      "acceptance": [], "execution": {"attempt": 1}}
            prompt = agents_live.builder_prompt(ticket)
        self.assertIn("# Product identity", prompt)
        self.assertIn("agent work tracker and orchestration system", prompt)
        self.assertIn("deterministic verification gates", prompt)
        self.assertIn("Project context (CONTEXT.md", prompt)
        self.assertIn("SQLite via sqlite3", prompt)
        self.assertIn("Never edit CONTEXT.md", prompt)

    def test_no_context_file_no_section(self):
        with tempfile.TemporaryDirectory() as d:
            ticket = {"id": "T-2", "title": "t", "spec": {"goal": "g", "repo": d,
                      "constraints": [], "non_goals": [], "files": []},
                      "acceptance": [], "execution": {"attempt": 1}}
            prompt = agents_live.builder_prompt(ticket)
        self.assertNotIn("Project context (CONTEXT.md", prompt)

    def test_explicit_context_ownership_allows_only_the_ticketed_update(self):
        with tempfile.TemporaryDirectory() as d:
            ticket = {"id": "T-3", "title": "document launch",
                      "spec": {"goal": "document npm run launch", "repo": d,
                               "constraints": [], "non_goals": [],
                               "files": ["CONTEXT.md"]},
                      "acceptance": [], "execution": {"attempt": 1}}
            prompt = agents_live.builder_prompt(ticket)
        self.assertIn("CONTEXT.md is explicitly owned by this ticket", prompt)
        self.assertNotIn("Never edit CONTEXT.md", prompt)
        recovery = agents_live.recovery_prompt(ticket, "documentation missing")
        self.assertIn("CONTEXT.md is explicitly owned by this ticket", recovery)
        self.assertNotIn("never edit CONTEXT.md", recovery)

    def test_for_prompt_truncates(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "CONTEXT.md").write_text("x" * 5000, encoding="utf-8")
            out = context.for_prompt(Path(d), limit=100)
        self.assertLess(len(out), 200)
        self.assertIn("truncated", out)


if __name__ == "__main__":
    unittest.main()
