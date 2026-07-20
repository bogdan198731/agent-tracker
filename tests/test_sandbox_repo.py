"""Per-ticket target folder: the worktree is cut from the ticket's chosen repo."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import sandbox


class RepoSelection(unittest.TestCase):
    def test_repo_for_default_and_override(self):
        self.assertEqual(sandbox.repo_for({"spec": {}}), sandbox.TOYREPO)
        self.assertEqual(sandbox.repo_for({"spec": {"repo": str(Path("x/y").resolve())}}),
                         Path("x/y").resolve())

    def test_worktree_is_cut_from_the_chosen_repo(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "myproj"
            repo.mkdir()
            (repo / "marker.txt").write_text("hello from myproj", encoding="utf-8")
            for args in (["init", "-q"], ["checkout", "-q", "-b", "main"],
                         ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                         ["add", "-A"], ["commit", "-q", "-m", "init"]):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

            ticket = {"id": "TEST-REPO-1", "spec": {"repo": str(repo)}}
            try:
                wt = sandbox.create(ticket["id"], sandbox.repo_for(ticket))
                # The chosen repo's content is present in the worktree, proving the
                # worktree was cut from THAT repo, not the default toyrepo.
                self.assertTrue((wt / "marker.txt").exists())
                self.assertEqual((wt / "marker.txt").read_text(encoding="utf-8"),
                                 "hello from myproj")
            finally:
                sandbox.remove(ticket["id"], sandbox.repo_for(ticket))

    def test_human_retry_reuses_the_frozen_worktree(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "project"
            repo.mkdir()
            (repo / "base.txt").write_text("base", encoding="utf-8")
            for args in (["init", "-q"], ["checkout", "-q", "-b", "main"],
                         ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                         ["add", "-A"], ["commit", "-q", "-m", "init"]):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
            ticket = {"id": "RESUME-1", "spec": {"repo": str(repo)},
                      "acceptance": [], "execution": {"resume_sandbox": True}}
            try:
                wt = sandbox.create(ticket["id"], repo)
                (wt / "partial.txt").write_text("keep me", encoding="utf-8")
                self.assertTrue(sandbox.resumable(ticket))
                with mock.patch("orchestrator.sandbox.create") as fresh:
                    self.assertEqual(sandbox.prepare(ticket), wt)
                fresh.assert_not_called()
                self.assertEqual((wt / "partial.txt").read_text(encoding="utf-8"), "keep me")
            finally:
                sandbox.remove(ticket["id"], repo)

    def test_resumed_conflict_reaches_agent_before_setup(self):
        """A conflicted package manifest must not fail setup before the repair turn."""
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "project"
            repo.mkdir()
            (repo / ".git").mkdir()
            folder = Path(d) / "ticket-worktree"
            folder.mkdir()
            ticket = {
                "id": "RESUME-CONFLICT-1", "spec": {"repo": str(repo)},
                "acceptance": [{"kind": "setup", "stage": "setup",
                                "run": "npm install", "argv": ["npm", "install"]}],
                "execution": {"resume_sandbox": True},
            }
            with mock.patch("orchestrator.sandbox.resumable", return_value=True), \
                 mock.patch("orchestrator.sandbox.worktree_path", return_value=folder), \
                 mock.patch("orchestrator.sandbox.conflicted_files",
                            return_value=["package.json"]), \
                 mock.patch("orchestrator.sandbox.run_setup") as setup:
                self.assertEqual(sandbox.prepare(ticket), folder)
            setup.assert_not_called()


def _make_repo(parent: Path, branch: str) -> Path:
    repo = parent / "proj"
    repo.mkdir()
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    for args in (["init", "-q"], ["checkout", "-q", "-b", branch],
                 ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                 ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo


class IntegrationBranch(unittest.TestCase):
    """The integration branch is whatever the target repo has checked out — never a
    hardcoded 'main'. Plain `git init` still creates 'master' on most machines, and
    user repos may use anything; a hardcoded name silently produced an empty
    reviewer diff and a broken reconcile on every such repo."""

    def test_resolves_the_checked_out_branch(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), "trunk")
            self.assertEqual(sandbox.integration_branch(repo), "trunk")

    def test_falls_back_to_main_outside_a_repo(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(sandbox.integration_branch(Path(d)), "main")

    def test_ticket_flow_on_a_master_repo(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), "master")
            ticket = {"id": "TEST-BRANCH-1", "spec": {"repo": str(repo)}}
            try:
                wt = sandbox.create(ticket["id"], repo)
                (wt / "feature.txt").write_text("new\n", encoding="utf-8")
                self.assertTrue(sandbox.stage_and_commit(ticket["id"], 1))
                self.assertIn("feature.txt", sandbox.diff(ticket["id"], repo))
                self.assertEqual(sandbox.changed_files(ticket), ["feature.txt"])
                self.assertTrue(sandbox.merge(ticket["id"], "branch test", repo))
                self.assertTrue((repo / "feature.txt").exists())
            finally:
                sandbox.remove(ticket["id"], repo)

    def test_reconcile_merges_the_repo_branch_into_the_worktree(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), "trunk")
            ticket_id = "TEST-BRANCH-2"
            try:
                wt = sandbox.create(ticket_id, repo)
                (repo / "sibling.txt").write_text("merged first\n", encoding="utf-8")
                for args in (["add", "-A"], ["commit", "-q", "-m", "sibling"]):
                    subprocess.run(["git", *args], cwd=repo, check=True,
                                   capture_output=True)
                self.assertEqual(sandbox.reconcile(ticket_id, repo), [])
                self.assertTrue((wt / "sibling.txt").exists())
            finally:
                sandbox.remove(ticket_id, repo)


class Fingerprint(unittest.TestCase):
    """The workspace fingerprint must see edits inside untracked files (status
    lists only their names; diff HEAD excludes them entirely) — but regenerated
    bytecode must never read as a repair."""

    def test_untracked_content_edits_change_the_fingerprint(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), "main")
            ticket = {"id": "TEST-FP-1", "spec": {"repo": str(repo)}}
            try:
                wt = sandbox.create(ticket["id"], repo)
                (wt / "notes.txt").write_text("draft v1\n", encoding="utf-8")
                first = sandbox.working_tree_fingerprint(ticket)
                (wt / "notes.txt").write_text("repaired v2\n", encoding="utf-8")
                self.assertNotEqual(first, sandbox.working_tree_fingerprint(ticket))
            finally:
                sandbox.remove(ticket["id"], repo)

    def test_regenerated_bytecode_never_reads_as_a_repair(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), "main")
            ticket = {"id": "TEST-FP-2", "spec": {"repo": str(repo)}}
            try:
                wt = sandbox.create(ticket["id"], repo)
                first = sandbox.working_tree_fingerprint(ticket)
                pyc = wt / "pkg" / "__pycache__" / "mod.cpython-312.pyc"
                pyc.parent.mkdir(parents=True)
                pyc.write_bytes(b"bytecode-v1")
                self.assertEqual(first, sandbox.working_tree_fingerprint(ticket))
                pyc.write_bytes(b"bytecode-v2")   # tests re-ran during recovery
                self.assertEqual(first, sandbox.working_tree_fingerprint(ticket))
            finally:
                sandbox.remove(ticket["id"], repo)


class StaleDebris(unittest.TestCase):
    def test_create_heals_an_interrupted_runs_leftovers(self):
        """The wedge that stranded EPIC-1-3: a crashed run leaves the worktree DIR
        (unregistered — `worktree remove` refuses it) and the ticket branch behind;
        create() must clear both and still cut a fresh worktree."""
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "proj"
            repo.mkdir()
            (repo / "a.txt").write_text("x", encoding="utf-8")
            for args in (["init", "-q"], ["checkout", "-q", "-b", "main"],
                         ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                         ["add", "-A"], ["commit", "-q", "-m", "init"]):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

            tid = "TEST-STALE-1"
            try:
                # simulate the crash: worktree created, then metadata dropped while
                # the dir and branch survive (what a killed server leaves behind)
                sandbox.create(tid, repo)
                wt_dir = sandbox.worktree_path(tid)
                subprocess.run(["git", "worktree", "prune"], cwd=repo, capture_output=True)
                (wt_dir / ".git").unlink()      # unregister: dir is now plain leftover
                subprocess.run(["git", "worktree", "prune"], cwd=repo, capture_output=True)
                left = subprocess.run(["git", "worktree", "list"], cwd=repo,
                                      capture_output=True, text=True).stdout
                self.assertNotIn(tid.lower(), left)          # git forgot the worktree
                self.assertTrue(wt_dir.exists())             # ...but the dir remains

                wt = sandbox.create(tid, repo)               # must self-heal, not raise
                self.assertTrue((wt / "a.txt").exists())
                br = subprocess.run(["git", "branch", "--list", sandbox.branch_name(tid)],
                                    cwd=repo, capture_output=True, text=True).stdout
                self.assertIn(sandbox.branch_name(tid), br)  # fresh branch in place
            finally:
                sandbox.remove(tid, repo)

    def test_remove_deletes_the_ticket_branch_too(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "proj"
            repo.mkdir()
            (repo / "a.txt").write_text("x", encoding="utf-8")
            for args in (["init", "-q"], ["checkout", "-q", "-b", "main"],
                         ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                         ["add", "-A"], ["commit", "-q", "-m", "init"]):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
            sandbox.create("TEST-TIDY-1", repo)
            sandbox.remove("TEST-TIDY-1", repo)
            br = subprocess.run(["git", "branch", "--list", "tickets/test-tidy-1"],
                                cwd=repo, capture_output=True, text=True).stdout
            self.assertEqual(br.strip(), "")                 # no branch pile-up


class MergeConflicts(unittest.TestCase):
    def test_conflict_aborts_and_leaves_main_pristine(self):
        """The albine wedge: two branches editing the same file; the loser's merge
        must raise MergeConflict AND abort — main stays clean, later merges work."""
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "proj"
            repo.mkdir()
            (repo / "page.txt").write_text("base\n", encoding="utf-8")
            for args in (["init", "-q"], ["checkout", "-q", "-b", "main"],
                         ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                         ["add", "-A"], ["commit", "-q", "-m", "init"]):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

            for tid, text in (("CF-1", "one\n"), ("CF-2", "two\n")):
                wt = sandbox.create(tid, repo)
                (wt / "page.txt").write_text(text, encoding="utf-8")
                sandbox.stage_and_commit(tid, 1)

            self.assertTrue(sandbox.merge("CF-1", "first", repo) in (True, False))  # lands
            with self.assertRaises(sandbox.MergeConflict):
                sandbox.merge("CF-2", "second", repo)                # conflicts...

            status = subprocess.run(["git", "status", "--porcelain"], cwd=repo,
                                    capture_output=True, text=True).stdout
            self.assertEqual(status.strip(), "")                     # ...but main is clean
            self.assertFalse((repo / ".git" / "MERGE_HEAD").exists())  # no half-done merge
            self.assertEqual((repo / "page.txt").read_text(encoding="utf-8"), "one\n")

            # a third, non-conflicting ticket can still merge afterwards
            wt = sandbox.create("CF-3", repo)
            (wt / "other.txt").write_text("fine\n", encoding="utf-8")
            sandbox.stage_and_commit("CF-3", 1)
            sandbox.merge("CF-3", "third", repo)
            self.assertTrue((repo / "other.txt").exists())

            # reconcile: the HARNESS merges main into the loser's worktree, leaving
            # conflict markers for the agent to edit — the agent never runs git
            conflicted = sandbox.reconcile("CF-2", repo)
            self.assertEqual(conflicted, ["page.txt"])
            wt2 = sandbox.worktree_path("CF-2")
            body = (wt2 / "page.txt").read_text(encoding="utf-8")
            self.assertIn("<<<<<<<", body)                 # markers await the agent
            (wt2 / "page.txt").write_text("one and two\n", encoding="utf-8")  # 'agent' resolves
            self.assertTrue(sandbox.stage_and_commit("CF-2", 2))  # completes the merge
            sandbox.merge("CF-2", "second retry", repo)     # now lands clean
            self.assertEqual((repo / "page.txt").read_text(encoding="utf-8"), "one and two\n")
            for tid in ("CF-1", "CF-2", "CF-3"):
                sandbox.remove(tid, repo)

    def test_red_post_merge_gate_rolls_main_back(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "proj"
            repo.mkdir()
            (repo / "ok.txt").write_text("base\n", encoding="utf-8")
            for args in (["init", "-q"], ["checkout", "-q", "-b", "main"],
                         ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                         ["add", "-A"], ["commit", "-q", "-m", "init"]):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
            before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                                    check=True, capture_output=True, text=True).stdout.strip()
            tid = "RED-1"
            wt = sandbox.create(tid, repo)
            (wt / "bad.txt").write_text("break gate\n", encoding="utf-8")
            sandbox.stage_and_commit(tid, 1)
            ticket = {
                "id": tid, "title": "bad merge", "spec": {"repo": str(repo)},
                "acceptance": [{"kind": "command", "stage": "verify",
                                "run": "python rejects bad.txt",
                                "argv": ["python", "-c", "import pathlib,sys; "
                                         "sys.exit(pathlib.Path('bad.txt').exists())"]}],
            }
            try:
                result = sandbox.integrate(ticket)
                self.assertFalse(result["green"])
                self.assertTrue(result["rolled_back"])
                after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                                       check=True, capture_output=True, text=True).stdout.strip()
                self.assertEqual(after, before)
                self.assertFalse((repo / "bad.txt").exists())
            finally:
                sandbox.remove(tid, repo)

    def test_red_post_merge_gate_prepares_combined_ticket_sandbox_for_recovery(self):
        """Recovery sees a failure caused only by combining a ticket with new main."""
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "proj"
            repo.mkdir()
            (repo / "base.txt").write_text("base\n", encoding="utf-8")
            for args in (["init", "-q"], ["checkout", "-q", "-b", "main"],
                         ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                         ["add", "-A"], ["commit", "-q", "-m", "init"]):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

            tid = "INTEGRATION-RECOVERY-1"
            wt = sandbox.create(tid, repo)
            (wt / "ticket.txt").write_text("ticket feature\n", encoding="utf-8")
            sandbox.stage_and_commit(tid, 1)

            # A sibling lands after this ticket was cut. Each side is green alone;
            # the deterministic gate below rejects only their combined state.
            (repo / "sibling.txt").write_text("sibling feature\n", encoding="utf-8")
            for args in (["add", "sibling.txt"], ["commit", "-q", "-m", "sibling"]):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
            main_before = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            ticket = {
                "id": tid, "title": "integration-only failure",
                "spec": {"repo": str(repo)},
                "acceptance": [{
                    "kind": "command", "stage": "verify",
                    "run": "python reject incompatible combined features",
                    "argv": ["python", "-c", "import pathlib,sys; "
                             "sys.exit(pathlib.Path('ticket.txt').exists() and "
                             "pathlib.Path('sibling.txt').exists())"],
                }],
            }
            try:
                self.assertTrue(sandbox.run_acceptance(ticket, wt)[0])
                result = sandbox.integrate(ticket)
                self.assertFalse(result["green"])
                self.assertTrue(result["rolled_back"])
                self.assertTrue(result["integration_prepared"])
                self.assertIsNone(result["integration_error"])

                # Main remains pristine. The ticket sandbox now is the rejected
                # integration candidate and reproduces the deterministic failure.
                main_after = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                    capture_output=True, text=True,
                ).stdout.strip()
                self.assertEqual(main_after, main_before)
                self.assertFalse((repo / "ticket.txt").exists())
                self.assertTrue((wt / "ticket.txt").exists())
                self.assertTrue((wt / "sibling.txt").exists())
                self.assertFalse(sandbox.run_acceptance(ticket, wt)[0])
            finally:
                sandbox.remove(tid, repo)


class PlainFolder(unittest.TestCase):
    def test_plain_folder_is_edited_in_place_without_git(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / "just_local"  # not a git repo, doesn't exist yet
            ticket = {"id": "PLAIN-1", "spec": {"repo": str(folder)},
                      "acceptance": [{"kind": "command", "run": 'python -c "pass"',
                                      "expect": "exit 0"}]}

            self.assertFalse(sandbox.is_git_repo(folder))
            wd = sandbox.prepare(ticket)                     # creates folder + snapshot
            self.assertEqual(wd, folder)
            self.assertEqual(sandbox.workdir(ticket), folder)  # work in the folder itself
            self.assertFalse((folder / ".git").exists())       # never gitified

            self.assertFalse(sandbox.commit(ticket, 1))      # nothing changed yet
            (folder / "app.py").write_text("print('hi')\n", encoding="utf-8")  # 'agent' edit
            self.assertTrue(sandbox.commit(ticket, 1))       # change detected

            self.assertIn("print('hi')", sandbox.review_diff(ticket))  # diff for reviewer
            self.assertTrue(sandbox.integrate(ticket)["green"])  # no-op merge, re-check green
            sandbox.teardown(ticket)
            self.assertTrue((folder / "app.py").exists())    # folder untouched by teardown

    def test_deferred_setup_waits_until_scaffold_exists_and_is_cached(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            ticket = {"id": "NEW-SETUP", "spec": {"repo": str(folder)},
                      "acceptance": [{"kind": "setup", "stage": "setup",
                                      "run": "npm install", "argv": ["npm", "install"],
                                      "when_present": "package.json"}]}
            with mock.patch("orchestrator.sandbox._run_item") as run:
                self.assertTrue(sandbox.run_setup(ticket, folder)[0])
                run.assert_not_called()
                (folder / "package.json").write_text("{}", encoding="utf-8")
                run.return_value = subprocess.CompletedProcess([], 0, "", "")
                self.assertTrue(sandbox.run_setup(ticket, folder)[0])
                self.assertTrue(sandbox.run_setup(ticket, folder)[0])
                self.assertEqual(run.call_count, 1)

                (folder / ".npmrc").write_text("include=dev\n", encoding="utf-8")
                self.assertTrue(sandbox.run_setup(ticket, folder)[0])
                self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
