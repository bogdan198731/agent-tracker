"""Tests before code: a QA agent turns the ticket's goal into acceptance tests that
the builder must pass and cannot change.

A builder that writes its own tests grades its own work: UI-2's tests passed while
the boss fight they covered could not be won. Here a separate agent (a registered
QA agent when there is one) writes tests from the goal alone, before any
implementation exists, in new files of its own, and names the command that runs
them. The harness then owns those tests:

- edits outside new test files are reverted; the tests are committed, and a copy is
  kept under runs/<ticket>/acceptance_tests;
- their command joins the gate on every worker copy of the ticket (like agent hooks),
  so the builder may run it and CI must pass it;
- before checks run, any authored test the builder changed or deleted is restored.

Tests are written once per goal: editing the goal writes them again. A failed QA run
never blocks the build; the orchestrator logs it as ticket.tests_skipped.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from . import sandbox
from .commands import command_env, resolve_argv, run_bounded

COPIES_DIR = "acceptance_tests"
COMMAND_TIMEOUT = 600
_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|specs?)/|(^|/)test_[^/]*\.py$"
                        r"|_test\.(py|go)$|\.(test|spec)\.[^/]+$", re.IGNORECASE)
_COMMAND_LINE = re.compile(r"(?im)^TEST COMMAND:\s*(\[.*\])\s*$")
_SAFE_ARG = re.compile(r"^[A-Za-z0-9_@%+=:./\\-]+$")
_SHELLS = {"cmd", "powershell", "pwsh", "bash", "sh", "zsh"}


class TestAuthoringFailed(RuntimeError):
    """The QA agent produced no usable tests; carries its spend like any failed run."""


def enabled(ticket: dict) -> bool:
    """Live git sandboxes only; AGENT_TRACKER_TESTS_FIRST=0 or spec.tests_first=false opt out."""
    if os.environ.get("AGENT_TRACKER_TESTS_FIRST", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    if (ticket.get("spec") or {}).get("tests_first") is False:
        return False
    return sandbox.is_git_repo(sandbox.repo_for(ticket))


def goal_sha(ticket: dict) -> str:
    goal = str((ticket.get("spec") or {}).get("goal") or "").strip()
    return hashlib.sha256(goal.encode("utf-8")).hexdigest()[:16]


def record_of(ticket: dict) -> dict | None:
    return (ticket.get("execution") or {}).get("tests") or None


def copies_dir(ticket_id: str) -> Path:
    return sandbox.RUNS / ticket_id.lower() / COPIES_DIR


def needed(ticket: dict) -> bool:
    """Whether the QA agent must (re)write this ticket's tests before the build."""
    if not enabled(ticket):
        return False
    record = record_of(ticket)
    if not record or record.get("goal_sha") != goal_sha(ticket):
        return True
    if record.get("skipped"):
        return False                      # tried for this goal already; logged as skipped
    copies = copies_dir(ticket["id"])
    return not all((copies / item["path"]).is_file() for item in record.get("files") or [])


def skipped(ticket: dict, reason: str) -> dict:
    return {"skipped": " ".join(str(reason).split())[:500], "goal_sha": goal_sha(ticket)}


def is_test_path(path: str) -> bool:
    return bool(_TEST_PATH.search(path.replace("\\", "/")))


def parse_command(text: str, created: list[str]) -> list[str] | None:
    """The last `TEST COMMAND: [...]` line, if it is a shell-free argv that runs
    at least one of the test files (or a folder holding them)."""
    matches = _COMMAND_LINE.findall(text or "")
    if not matches:
        return None
    try:
        argv = json.loads(matches[-1])
    except ValueError:
        return None
    if not (isinstance(argv, list) and argv
            and all(isinstance(arg, str) and _SAFE_ARG.fullmatch(arg) for arg in argv)):
        return None
    if Path(argv[0]).stem.lower() in _SHELLS:
        return None
    paths = [path.replace("\\", "/") for path in created]

    def names_a_test(arg: str) -> bool:
        arg = arg.replace("\\", "/").removeprefix("./").rstrip("/")
        return any(arg == path or path.startswith(arg + "/") or Path(arg).name == Path(path).name
                   for path in paths)

    return argv if any(names_a_test(arg) for arg in argv[1:]) else None


def gate_item(record: dict | None) -> dict | None:
    if not record or record.get("skipped") or not record.get("command"):
        return None
    return {"kind": "command", "stage": "verify", "run": " ".join(record["command"]),
            "argv": list(record["command"]), "expect": "exit 0",
            "timeout": COMMAND_TIMEOUT, "source": "tests:qa"}


def apply(job_ticket: dict) -> dict:
    """Merge the authored tests' command into a worker's ticket copy (never the DB row)."""
    item = gate_item(record_of(job_ticket))
    acceptance = list(job_ticket.get("acceptance") or [])
    if item and all(existing.get("run") != item["run"] for existing in acceptance):
        job_ticket["acceptance"] = acceptance + [item]
    return job_ticket


def prompt_section(ticket: dict) -> str:
    """What builders and recovery agents are told about tests they may not change."""
    record = record_of(ticket)
    if not record or record.get("skipped") or not record.get("files"):
        return ""
    listed = "\n".join(f"- {item['path']}" for item in record["files"])
    return ("\n## Acceptance tests written before you started\n"
            "A separate QA agent turned this ticket's goal into these tests before any code "
            f"existed:\n{listed}\n"
            f"- They run with `{' '.join(record['command'])}` as part of the gate, and they "
            "define done.\n"
            "- Make them pass by implementing the goal. Do not edit, rename or delete them, "
            "and do not special-case them in the code: the harness restores any change "
            "before the checks run.\n"
            "- If a test contradicts the ticket's goal or decisions, say so in your final "
            "message instead of working around it.\n")


# --- the QA run ---------------------------------------------------------------------

def _pending(worktree: Path) -> tuple[list[str], list[str]]:
    """(new untracked files, modified or deleted tracked files) in the worktree."""
    status = sandbox._git(["status", "--porcelain=v1", "--untracked-files=all", "--",
                           *sandbox.NO_CRUFT], worktree).stdout
    created, changed = [], []
    for line in status.splitlines():
        code, name = line[:2], line[3:].strip().strip('"')
        name = name.split(" -> ", 1)[-1]
        (created if code == "??" else changed).append(name)
    return created, changed


def _discard(worktree: Path, created: list[str], changed: list[str]) -> None:
    root = worktree.resolve()
    for path in created:
        target = (worktree / path).resolve()
        if target.is_relative_to(root) and target.is_file():
            target.unlink()
    if changed:
        sandbox._git(["checkout", "HEAD", "--", *changed], worktree)


def _commit(worktree: Path, paths: list[str], message: str) -> None:
    sandbox._git(["add", "--", *paths], worktree)
    sandbox._git(["commit", "-m", message], worktree)


def _failed(message: str, result: dict) -> TestAuthoringFailed:
    error = TestAuthoringFailed(message)
    for key in ("tokens", "usd", "seconds"):
        setattr(error, key, result.get(key, 0) or 0)
    return error


def _drop_previous(ticket: dict, worktree: Path) -> None:
    """Tests for an older goal (or with no harness copy left) no longer describe the
    ticket: remove them before the QA agent writes new ones."""
    record = record_of(ticket) or {}
    old = [item["path"] for item in record.get("files") or [] if (worktree / item["path"]).is_file()]
    if old:
        sandbox._git(["rm", "-q", "--", *old], worktree)
        sandbox._git(["commit", "-m", f"{ticket['id']} drop outdated acceptance tests"], worktree)
    shutil.rmtree(copies_dir(ticket["id"]), ignore_errors=True)


def author(ticket: dict) -> dict:
    """Run the QA agent in the ticket's sandbox and take ownership of what it wrote.

    Returns the spend and a `record` for execution.tests; raises TestAuthoringFailed
    (with spend attached) when no usable tests came out."""
    from . import runners

    worktree = sandbox.workdir(ticket)
    attempt = (ticket.get("execution") or {}).get("attempt", 1)
    _drop_previous(ticket, worktree)
    try:
        result = runners.run_test_author(ticket, str(worktree))
    except BaseException:
        _discard(worktree, *_pending(worktree))   # a half-written test must not reach the builder
        raise
    sandbox.save_transcript(ticket["id"], attempt, "tester", result.get("text") or "")

    created, changed = _pending(worktree)
    tests = sorted(path for path in created if is_test_path(path))
    discarded = sorted(set(created) - set(tests)) + sorted(changed)
    _discard(worktree, [path for path in created if path not in tests], changed)
    if not tests:
        raise _failed("the QA agent wrote no test files", result)
    command = parse_command(result.get("text") or "", tests)
    if command is None:
        _discard(worktree, tests, [])
        raise _failed("the QA agent did not end with a TEST COMMAND line that runs its test files",
                      result)
    try:
        before = run_bounded(resolve_argv(command, worktree), cwd=worktree,
                             timeout=COMMAND_TIMEOUT, env=command_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        _discard(worktree, tests, [])
        raise _failed(f"the TEST COMMAND could not run: {exc}", result)

    _commit(worktree, tests, f"{ticket['id']} acceptance tests")
    copies = copies_dir(ticket["id"])
    files = []
    for path in tests:
        data = (worktree / path).read_bytes()
        copy = copies / path
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(data)
        files.append({"path": path, "sha256": hashlib.sha256(data).hexdigest()})
    record = {"files": files, "command": command, "goal_sha": goal_sha(ticket),
              "red_before_build": before.returncode != 0, "discarded": discarded,
              "agent": result.get("agent_id"), "model": result.get("model")}
    if before.returncode == 0:
        record["note"] = "the tests already pass before the build, so they may not check the change"
    return {"record": record, "output": (before.stdout + before.stderr)[-1500:],
            **{key: result.get(key, 0) or 0 for key in ("tokens", "usd", "seconds")},
            **({"provider_failover": result["provider_failover"]}
               if result.get("provider_failover") else {})}


def enforce(ticket: dict) -> list[str]:
    """Put every authored test back to what the QA agent wrote (a fresh worktree gets
    them installed; a builder's edit or deletion is undone). Returns what changed."""
    record = record_of(ticket)
    if not record or record.get("skipped") or not record.get("files") or not enabled(ticket):
        return []
    worktree, copies, restored = sandbox.workdir(ticket), copies_dir(ticket["id"]), []
    for item in record["files"]:
        target, copy = worktree / item["path"], copies / item["path"]
        current = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
        if current != item["sha256"] and copy.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(copy.read_bytes())
            restored.append(item["path"])
    if restored:
        _commit(worktree, restored, f"{ticket['id']} restore acceptance tests")
    return restored
