"""Live mode: one ticket, real builder, real CI gate, real merge — on toyrepo.

    python -m orchestrator.live

Drives TCK-101 through the same state machine as demo.py, but every side
effect is real: a git worktree per ticket, a Claude Code builder editing the
sandbox, the acceptance commands as the CI gate, a cross-examining reviewer,
and a --no-ff merge into toyrepo's main. No database — this is the design's
step 2 ("one builder, end-to-end"); the Postgres loop is orchestrator.py.

NOTE: each run resets toyrepo to the `baseline` tag so the ticket is
reproducible, and deletes any leftover sandbox for the ticket.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from . import agents_live, rails, workers
from .sandbox import integration_branch
from .state_machine import Actor, GuardContext, State, Trigger, apply

ROOT = Path(__file__).resolve().parent.parent
TOYREPO = ROOT / "toyrepo"
SANDBOXES = ROOT / "sandboxes"
RUNS = ROOT / "runs"

TICKET = {
    "id": "TCK-101",
    "type": "feature",
    "title": "Implement percent_change in calc.py",
    "state": State.DRAFT,
    "spec": {
        "goal": (
            "calc.percent_change(old, new) must return the percentage change from "
            "old to new as a float (increase positive, decrease negative), and raise "
            "ValueError when old is 0. The failing tests in test_calc.py define the "
            "exact behavior."
        ),
        "context": [{"path": "calc.py", "reason": "the stub raising NotImplementedError"},
                    {"path": "test_calc.py", "reason": "acceptance behavior, currently failing"}],
        "constraints": ["No new dependencies", "Standard library only"],
        "non_goals": ["Do not modify test_calc.py", "Do not touch add() or divide()"],
    },
    "acceptance": [
        {"kind": "command", "run": "python -m unittest discover -q", "expect": "exit 0"},
        {"kind": "review", "approver": "agent:reviewer"},
    ],
    "budget": {"tokens": 2_000_000, "wall_clock_minutes": 10, "attempts": 3,
               "cost_usd_cap": 3.0},
    "risk": {"level": "low", "irreversible": False},
    "execution": {},
}


def git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")


def step(t: dict, trigger: Trigger, actor: Actor, note: str = "", **facts) -> None:
    result = apply(t["state"], trigger, actor, GuardContext.all_clear(**facts))
    print(f"  [{t['id']}] {t['state'].value} -> {result.new_state.value:12s} "
          f"{trigger.value} ({actor.value})" + (f"  # {note}" if note else ""))
    t["state"] = result.new_state


def save_transcript(t: dict, attempt: int, role: str, text: str) -> Path:
    """Transcripts attach to the ticket (design principle 6) — escalations must
    be debuggable without re-running anything."""
    run_dir = RUNS / t["id"].lower()
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / f"attempt-{attempt}-{role}.md"
    path.write_text(text, encoding="utf-8")
    return path


def escalate(t: dict, why: str, budget: bool = False) -> None:
    if budget:
        step(t, Trigger.BUDGET_EXHAUSTED, Actor.SYSTEM, why)
        step(t, Trigger.TRIAGE_ESCALATED, Actor.AGENT)
    else:
        step(t, Trigger.NEEDS_HUMAN, Actor.AGENT, why, concrete_question=True)
    print(f"\n  waiting on a human: {why}")


def reset_workspaces(t: dict) -> Path:
    branch = f"tickets/{t['id'].lower()}"
    worktree = SANDBOXES / t["id"].lower()
    git(["worktree", "remove", "--force", str(worktree)], TOYREPO)
    git(["branch", "-D", branch], TOYREPO)
    git(["reset", "--hard", "baseline"], TOYREPO)
    git(["clean", "-fd"], TOYREPO)
    return worktree


def main() -> None:
    t = TICKET
    branch = f"tickets/{t['id'].lower()}"
    spent_usd = 0.0
    max_attempts = t["budget"]["attempts"]
    t["execution"]["attempt"] = 1

    print(f"live mode: {t['id']} on {TOYREPO}")
    worktree = reset_workspaces(t)

    problems = rails.spec_lint(t)
    if problems:
        raise SystemExit(f"spec lint failed: {problems}")
    step(t, Trigger.SPEC_LINT_PASSED, Actor.SYSTEM)

    t["execution"].update(workers.choose_builder(t))
    step(t, Trigger.DISPATCHED, Actor.SYSTEM)

    SANDBOXES.mkdir(exist_ok=True)
    wt = git(["worktree", "add", str(worktree), "-b", branch], TOYREPO)
    if wt.returncode != 0:
        raise SystemExit(f"worktree failed: {wt.stderr}")
    step(t, Trigger.WORKER_SPAWNED, Actor.SYSTEM, f"sandbox {worktree.name}, branch {branch}")

    while t["state"] not in (State.DONE, State.ESCALATED, State.ABANDONED):
        attempt = t["execution"]["attempt"]

        if t["state"] == State.IN_PROGRESS:
            print(f"  [{t['id']}] builder running (attempt {attempt}) ...")
            res = agents_live.run_builder(t, str(worktree))
            spent_usd += res["usd"]
            save_transcript(t, attempt, "builder", res["text"])
            print(f"  [{t['id']}] builder done: {res['turns']} turns, "
                  f"${res['usd']:.2f} (total ${spent_usd:.2f})")
            if spent_usd > t["budget"]["cost_usd_cap"]:
                escalate(t, f"cost cap blown: ${spent_usd:.2f}", budget=True)
                break
            git(["add", "-A", "--", ".", ":(exclude)__pycache__", ":(exclude)*.pyc"], worktree)
            has_diff = git(["diff", "--cached", "--quiet"], worktree).returncode != 0
            if not has_diff:
                escalate(t, "builder made no change — it likely disputes the review; "
                            f"its position: {res['text'][-300:]}")
                break
            git(["commit", "-m", f"{t['id']} attempt {attempt}"], worktree)
            step(t, Trigger.VERIFICATION_REQUESTED, Actor.AGENT,
                 f"attempt {attempt} committed", diff_nonempty=True)

        elif t["state"] == State.VERIFYING:
            failures = []
            for item in t["acceptance"]:
                if item["kind"] not in ("command", "test"):
                    continue
                check = subprocess.run(item["run"], shell=True, cwd=worktree,
                                       capture_output=True, text=True,
                                       encoding="utf-8", errors="replace", timeout=120)
                if check.returncode != 0:
                    failures.append(f"$ {item['run']}\n{(check.stdout + check.stderr)[-1500:]}")
            if not failures:
                step(t, Trigger.CHECKS_PASSED, Actor.CI, checks_green=True)
            elif attempt < max_attempts:
                t["execution"]["attempt"] = attempt + 1
                t["execution"].setdefault("feedback", []).append(
                    "CI checks failed:\n" + "\n".join(failures))
                step(t, Trigger.CHECKS_FAILED_RETRY, Actor.CI,
                     f"-> attempt {attempt + 1}", attempts_left=True)
            else:
                step(t, Trigger.CHECKS_FAILED_EXHAUSTED, Actor.CI, attempts_left=False)
                step(t, Trigger.TRIAGE_ESCALATED, Actor.AGENT)

        elif t["state"] == State.IN_REVIEW:
            diff = git(["diff", f"{integration_branch(TOYREPO)}...HEAD"], worktree).stdout
            print(f"  [{t['id']}] reviewer examining {len(diff.splitlines())}-line diff ...")
            rev = agents_live.run_reviewer(t, str(worktree), diff)
            spent_usd += rev["usd"]
            save_transcript(t, attempt, "reviewer", rev["notes"])
            print(f"  [{t['id']}] reviewer verdict: {rev['verdict']} "
                  f"(${rev['usd']:.2f}, total ${spent_usd:.2f})")
            if rev["verdict"] == "approve":
                step(t, Trigger.REVIEW_APPROVED, Actor.AGENT)
            elif attempt < max_attempts:
                t["execution"]["attempt"] = attempt + 1
                t["execution"].setdefault("feedback", []).append(
                    "Reviewer requested changes:\n" + rev["notes"][-1500:])
                step(t, Trigger.CHANGES_REQUESTED, Actor.AGENT,
                     f"-> attempt {attempt + 1}", attempts_left=True)
            else:
                step(t, Trigger.REVIEW_FLAGGED, Actor.AGENT, "attempts exhausted")

        elif t["state"] == State.APPROVED:
            step(t, Trigger.MERGE_STARTED, Actor.CI, queue_slot_free=True)

        elif t["state"] == State.MERGING:
            merged = git(["merge", "--no-ff", branch, "-m",
                          f"Merge {t['id']}: {t['title']}"], TOYREPO)
            if merged.returncode != 0:
                raise SystemExit(f"merge failed: {merged.stderr}")
            post = subprocess.run("python -m unittest discover -q", shell=True,
                                  cwd=TOYREPO, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace")
            step(t, Trigger.MERGE_COMPLETED, Actor.CI,
                 post_merge_checks_green=(post.returncode == 0))
            git(["worktree", "remove", "--force", str(worktree)], TOYREPO)

        elif t["state"] == State.BLOCKED:
            step(t, Trigger.TRIAGE_ESCALATED, Actor.AGENT)

    print(f"\nfinal: {t['id']} = {t['state'].value}  "
          f"(attempts {t['execution']['attempt']}, spend ${spent_usd:.2f})")
    log = git(["log", "--oneline", "-4"], TOYREPO).stdout.strip()
    print("toyrepo history:\n" + "\n".join(f"  {line}" for line in log.splitlines()))


if __name__ == "__main__":
    main()
