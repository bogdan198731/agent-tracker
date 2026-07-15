"""In-memory walkthrough of the ticket lifecycle. Zero dependencies.

    python demo.py

Drives orchestrator/state_machine.py through three scenarios without a
database: a happy path, a retry loop (CI failure + review rejection), and a
risky ticket that exhausts its budget, escalates to a human, and recovers.
The DB-backed version of this loop lives in orchestrator/orchestrator.py.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from orchestrator.state_machine import (
    Actor, GuardContext, Result, State, TransitionError, Trigger, apply,
)


@dataclass
class Ticket:
    id: str
    title: str
    max_attempts: int = 3
    risky: bool = False
    state: State = State.DRAFT
    attempt: int = 1
    human_signed: bool = False
    log: list[str] = field(default_factory=list)

    @property
    def attempts_left(self) -> bool:
        return self.attempt < self.max_attempts


EVENTS: list[tuple[str, str, str]] = []  # (ticket, transition, trigger)


def step(t: Ticket, trigger: Trigger, actor: Actor, note: str = "", **facts: bool) -> Result:
    ctx = GuardContext.all_clear(
        attempts_left=t.attempts_left,
        human_signed_if_risky=(not t.risky) or t.human_signed,
        **facts,
    )
    result = apply(t.state, trigger, actor, ctx)
    arrow = f"{t.state.value} -> {result.new_state.value}"
    EVENTS.append((t.id, arrow, trigger.value))
    print(f"  [{t.id}] {arrow:28s} {trigger.value:24s} ({actor.value})"
          + (f"  # {note}" if note else ""))
    for effect in result.side_effects:
        print(f"            . {effect}")
        if effect == "increment attempt":
            t.attempt += 1
    t.state = result.new_state
    return result


def refuse(t: Ticket, trigger: Trigger, actor: Actor, note: str, **facts: bool) -> None:
    """Attempt a transition we expect the rails to refuse, and show why."""
    ctx = GuardContext.all_clear(
        attempts_left=t.attempts_left,
        human_signed_if_risky=(not t.risky) or t.human_signed,
        **facts,
    )
    try:
        apply(t.state, trigger, actor, ctx)
    except TransitionError as e:
        print(f"  [{t.id}] REFUSED: {trigger.value} ({actor.value})  # {note}")
        print(f"            . {e}")
    else:
        raise AssertionError("expected the rails to refuse this transition")


def happy_path_from_ready(t: Ticket) -> None:
    step(t, Trigger.DISPATCHED, Actor.SYSTEM)
    step(t, Trigger.WORKER_SPAWNED, Actor.SYSTEM)
    step(t, Trigger.VERIFICATION_REQUESTED, Actor.AGENT)
    step(t, Trigger.CHECKS_PASSED, Actor.CI)
    step(t, Trigger.REVIEW_APPROVED, Actor.AGENT)
    step(t, Trigger.MERGE_STARTED, Actor.CI)
    step(t, Trigger.MERGE_COMPLETED, Actor.CI)


def main() -> None:
    print("=" * 78)
    print("TCK-1  Refresh auth tokens before expiry -- the happy path")
    print("=" * 78)
    t1 = Ticket("TCK-1", "Refresh auth tokens before expiry")
    step(t1, Trigger.SPEC_LINT_PASSED, Actor.SYSTEM, "gatekeeper approved the spec")
    happy_path_from_ready(t1)

    print()
    print("=" * 78)
    print("TCK-2  Fix flaky session test -- CI failure, then review rejection")
    print("=" * 78)
    t2 = Ticket("TCK-2", "Fix flaky session test")
    step(t2, Trigger.SPEC_LINT_PASSED, Actor.SYSTEM)
    step(t2, Trigger.DISPATCHED, Actor.SYSTEM)
    step(t2, Trigger.WORKER_SPAWNED, Actor.SYSTEM)
    step(t2, Trigger.VERIFICATION_REQUESTED, Actor.AGENT, "attempt 1")
    refuse(t2, Trigger.CHECKS_PASSED, Actor.AGENT,
           "builder tries to declare its own checks green -- wrong identity")
    step(t2, Trigger.CHECKS_FAILED_RETRY, Actor.CI, "test still flaky", checks_green=False)
    step(t2, Trigger.VERIFICATION_REQUESTED, Actor.AGENT, "attempt 2")
    step(t2, Trigger.CHECKS_PASSED, Actor.CI)
    step(t2, Trigger.CHANGES_REQUESTED, Actor.AGENT, "reviewer: race condition remains")
    step(t2, Trigger.VERIFICATION_REQUESTED, Actor.AGENT, "attempt 3, with review notes")
    step(t2, Trigger.CHECKS_PASSED, Actor.CI)
    step(t2, Trigger.REVIEW_APPROVED, Actor.AGENT)
    step(t2, Trigger.MERGE_STARTED, Actor.CI)
    step(t2, Trigger.MERGE_COMPLETED, Actor.CI)

    print()
    print("=" * 78)
    print("TCK-3  Migrate password hashing (irreversible) -- budget, escalation, human")
    print("=" * 78)
    t3 = Ticket("TCK-3", "Migrate password hashing", risky=True)
    step(t3, Trigger.SPEC_LINT_PASSED, Actor.SYSTEM)
    step(t3, Trigger.DISPATCHED, Actor.SYSTEM)
    step(t3, Trigger.WORKER_SPAWNED, Actor.SYSTEM)
    step(t3, Trigger.BUDGET_EXHAUSTED, Actor.SYSTEM, "token cap hit mid-build")
    step(t3, Trigger.TRIAGE_ESCALATED, Actor.AGENT, "triage: needs bigger budget + a decision")
    step(t3, Trigger.HUMAN_RESOLVED, Actor.HUMAN, "human raises budget, clarifies rollout")
    step(t3, Trigger.DISPATCHED, Actor.SYSTEM)
    step(t3, Trigger.WORKER_SPAWNED, Actor.SYSTEM)
    step(t3, Trigger.VERIFICATION_REQUESTED, Actor.AGENT)
    step(t3, Trigger.CHECKS_PASSED, Actor.CI)
    refuse(t3, Trigger.REVIEW_APPROVED, Actor.AGENT,
           "irreversible ticket, human has not signed off yet")
    t3.human_signed = True
    step(t3, Trigger.REVIEW_APPROVED, Actor.AGENT, "human sign-off recorded")
    step(t3, Trigger.MERGE_STARTED, Actor.CI)
    step(t3, Trigger.MERGE_COMPLETED, Actor.CI)

    print()
    print("=" * 78)
    print(f"Board: TCK-1={t1.state.value}  TCK-2={t2.state.value}  "
          f"TCK-3={t3.state.value}   ({len(EVENTS)} transitions logged)")
    print("=" * 78)


if __name__ == "__main__":
    main()
