"""Abandoning a ticket archives its sandbox instead of leaking it: leftovers are
committed, the branch head survives as an archive/<id> tag, and the worktree and
branch are removed. The sandbox.archived event is both audit trail and
idempotency marker."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import orchestrator as orch
from orchestrator import sandbox
from ui import server


def _make_repo(parent: Path) -> Path:
    repo = parent / "proj"
    repo.mkdir()
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    for args in (["init", "-q"], ["checkout", "-q", "-b", "main"],
                 ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                 ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo


def _git_out(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True).stdout


class Archive(unittest.TestCase):
    def test_archive_preserves_work_and_removes_the_sandbox(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d))
            ticket = {"id": "TEST-ARCH-1", "spec": {"repo": str(repo)}}
            wt = sandbox.create(ticket["id"], repo)
            (wt / "attempt.txt").write_text("committed work\n", encoding="utf-8")
            sandbox.stage_and_commit(ticket["id"], 1)
            # a stopped build leaves uncommitted edits in the frozen worktree
            (wt / "partial.txt").write_text("uncommitted work\n", encoding="utf-8")

            tag = sandbox.archive(ticket)

            self.assertEqual(tag, "archive/test-arch-1")
            self.assertFalse(wt.exists())                        # worktree gone
            self.assertNotIn("tickets/test-arch-1",
                             _git_out(repo, "branch", "--list", "-a"))
            # both the committed and the formerly-uncommitted work survive
            self.assertIn("committed work",
                          _git_out(repo, "show", f"{tag}:attempt.txt"))
            self.assertIn("uncommitted work",
                          _git_out(repo, "show", f"{tag}:partial.txt"))

    def test_nothing_to_archive_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d))
            self.assertIsNone(sandbox.archive({"id": "TEST-ARCH-2",
                                               "spec": {"repo": str(repo)}}))
            self.assertEqual(_git_out(repo, "tag", "--list", "archive/*").strip(), "")

    def test_plain_folders_are_never_touched(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / "plain"
            folder.mkdir()
            (folder / "work.txt").write_text("keep", encoding="utf-8")
            self.assertIsNone(sandbox.archive({"id": "TEST-ARCH-3",
                                               "spec": {"repo": str(folder)}}))
            self.assertEqual((folder / "work.txt").read_text(encoding="utf-8"), "keep")


class _SweepCur:
    def __init__(self, rows):
        self.rows = rows
        self.events = []

    def execute(self, sql, params=None):
        if "insert into events" in sql:
            self.events.append(params)

    def fetchall(self):
        return self.rows


class Sweep(unittest.TestCase):
    def test_each_abandoned_ticket_is_archived_and_logged(self):
        cur = _SweepCur([{"id": "A-1", "spec": {}}])
        with mock.patch.object(orch.sandbox, "archive",
                               return_value="archive/a-1") as archive:
            self.assertEqual(orch.sweep_abandoned(cur), 1)
        archive.assert_called_once()
        [(tid, payload)] = cur.events
        self.assertEqual(tid, "A-1")
        self.assertIn("archive/a-1", payload)

    def test_a_failing_archive_never_wedges_the_loop_or_marks_done(self):
        cur = _SweepCur([{"id": "A-1", "spec": {}}])
        with mock.patch.object(orch.sandbox, "archive",
                               side_effect=RuntimeError("locked")):
            self.assertEqual(orch.sweep_abandoned(cur), 0)
        self.assertEqual(cur.events, [])       # no marker -> retried next sweep


class AbandonEndpoint(unittest.TestCase):
    def test_ui_abandon_archives_immediately(self):
        conn = mock.MagicMock()
        with mock.patch.object(server.orch, "sweep_abandoned") as sweep:
            server.abandon(conn, "T-1")
        sweep.assert_called_once()
        conn.commit.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
