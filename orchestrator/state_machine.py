"""The ticket state machine. Pure logic: no I/O, no database.

Encodes section 3 of ../agent-jira-design.md. The orchestrator (or the
in-memory demo) supplies a GuardContext describing the facts a guard needs;
this module decides whether a transition is legal and returns the side
effects the caller must perform.

Kept in sync with the `allowed_transitions` seed in schema.sql — the database
enforces legality a second time, so a bug here cannot corrupt the board.
tests/test_schema_sync.py enforces that sync; edit both files together.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from enum import Enum


class State(str, Enum):
    DRAFT = "draft"
    READY = "ready"
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    VERIFYING = "verifying"
    IN_REVIEW = "in_review"
    APPROVED = "approved"
    MERGING = "merging"
    DONE = "done"
    BLOCKED = "blocked"
    ESCALATED = "escalated"
    ABANDONED = "abandoned"


TERMINAL = frozenset({State.DONE, State.ABANDONED})
# Budget-metered states: the budget guard may force any of these to BLOCKED.
ACTIVE = frozenset({State.IN_PROGRESS, State.VERIFYING, State.IN_REVIEW, State.MERGING})


class Actor(str, Enum):
    """Who may *request* a transition. The orchestrator performs all of them."""

    HUMAN = "human"
    AGENT = "agent"
    SYSTEM = "system"
    CI = "ci"  # CI / merge-queue service identities — agents hold no such credential


class Trigger(str, Enum):
    SPEC_LINT_PASSED = "spec_lint_passed"
    DISPATCHED = "dispatched"
    WORKER_SPAWNED = "worker_spawned"
    WORKER_FAILED_RETRY = "worker_failed_retry"
    WORKER_FAILED_EXHAUSTED = "worker_failed_exhausted"
    VERIFICATION_REQUESTED = "verification_requested"
    CHECKS_PASSED = "checks_passed"
    CHECKS_FAILED_RETRY = "checks_failed_retry"
    CHECKS_FAILED_EXHAUSTED = "checks_failed_exhausted"
    REVIEW_APPROVED = "review_approved"
    CHANGES_REQUESTED = "changes_requested"
    REVIEW_FLAGGED = "review_flagged"
    MERGE_STARTED = "merge_started"
    MERGE_COMPLETED = "merge_completed"
    POST_MERGE_CHECKS_FAILED = "post_merge_checks_failed"
    POST_MERGE_CHECKS_EXHAUSTED = "post_merge_checks_exhausted"
    REBASE_CONFLICT = "rebase_conflict"
    REBASE_CONFLICT_EXHAUSTED = "rebase_conflict_exhausted"
    RECOVERY_COMPLETED = "recovery_completed"
    NEEDS_HUMAN = "needs_human"
    SANDBOX_FAILED = "sandbox_failed"
    BUDGET_EXHAUSTED = "budget_exhausted"
    TRIAGE_ESCALATED = "triage_escalated"
    DEPENDENCY_RESOLVED = "dependency_resolved"
    DEPENDENCY_ABANDONED = "dependency_abandoned"
    HUMAN_RESOLVED = "human_resolved"
    HUMAN_ABANDONED = "human_abandoned"


@dataclass(frozen=True)
class GuardContext:
    """Facts a guard may consult. The caller asserts them; guards only read.

    Defaults are all False (no evidence = no transition) except
    human_signed_if_risky, which is vacuously true for non-risky tickets.
    """

    spec_lint_ok: bool = False
    blocked_by_empty: bool = False
    no_file_conflict: bool = False
    worker_slot_free: bool = False
    budget_available: bool = False
    diff_nonempty: bool = False
    checks_green: bool = False
    attempts_left: bool = False
    human_signed_if_risky: bool = True
    post_merge_checks_green: bool = False
    queue_slot_free: bool = False
    concrete_question: bool = False

    @classmethod
    def all_clear(cls, **overrides: bool) -> "GuardContext":
        """A context where every fact holds — the happy path. Override per step."""
        base = cls(**{f.name: True for f in fields(cls)})
        return replace(base, **overrides)


@dataclass(frozen=True)
class Transition:
    from_state: State
    to_state: State
    trigger: Trigger
    actor: Actor
    requires: tuple[str, ...] = ()  # GuardContext fields that must be True
    forbids: tuple[str, ...] = ()  # GuardContext fields that must be False
    side_effects: tuple[str, ...] = ()


TRANSITIONS: tuple[Transition, ...] = (
    Transition(
        State.DRAFT, State.READY, Trigger.SPEC_LINT_PASSED, Actor.SYSTEM,
        requires=("spec_lint_ok",),
        side_effects=("emit ticket.ready",),
    ),
    Transition(
        State.READY, State.QUEUED, Trigger.DISPATCHED, Actor.SYSTEM,
        requires=("blocked_by_empty", "no_file_conflict"),
        side_effects=("choose assignee + model",),
    ),
    Transition(
        State.QUEUED, State.IN_PROGRESS, Trigger.WORKER_SPAWNED, Actor.SYSTEM,
        requires=("worker_slot_free", "budget_available"),
        side_effects=("create sandbox + worktree + branch", "spawn builder with ticket as prompt"),
    ),
    Transition(
        State.QUEUED, State.BLOCKED, Trigger.SANDBOX_FAILED, Actor.SYSTEM,
        requires=(),
        side_effects=("emit error note", "release worker slot"),
    ),
    Transition(
        State.IN_PROGRESS, State.VERIFYING, Trigger.VERIFICATION_REQUESTED, Actor.AGENT,
        # An empty diff is legitimate when the requested outcome already exists.
        # CI and the independent reviewer still have to prove that claim.
        requires=("budget_available",),
        side_effects=("launch CI against branch",),
    ),
    Transition(
        State.VERIFYING, State.IN_REVIEW, Trigger.CHECKS_PASSED, Actor.CI,
        requires=("checks_green",),
        side_effects=("spawn reviewer (different model)",),
    ),
    Transition(
        State.VERIFYING, State.IN_PROGRESS, Trigger.CHECKS_FAILED_RETRY, Actor.CI,
        requires=("attempts_left",),
        side_effects=("increment attempt", "append failure output to agent context"),
    ),
    Transition(
        State.VERIFYING, State.BLOCKED, Trigger.CHECKS_FAILED_EXHAUSTED, Actor.CI,
        forbids=("attempts_left",),
        side_effects=("emit ticket.attempts_exhausted",),
    ),
    Transition(
        State.IN_REVIEW, State.APPROVED, Trigger.REVIEW_APPROVED, Actor.AGENT,
        requires=("human_signed_if_risky",),
        side_effects=("enqueue for merge",),
    ),
    Transition(
        State.IN_REVIEW, State.IN_PROGRESS, Trigger.CHANGES_REQUESTED, Actor.AGENT,
        requires=("attempts_left",),
        side_effects=("increment attempt", "append review notes to agent context"),
    ),
    Transition(
        State.IN_REVIEW, State.BLOCKED, Trigger.REVIEW_FLAGGED, Actor.AGENT,
        side_effects=("freeze sandbox", "send rejection to recovery agent"),
    ),
    Transition(
        State.APPROVED, State.MERGING, Trigger.MERGE_STARTED, Actor.CI,
        requires=("queue_slot_free",),
        side_effects=("rebase onto main", "re-run acceptance on rebased head"),
    ),
    Transition(
        State.MERGING, State.DONE, Trigger.MERGE_COMPLETED, Actor.CI,
        requires=("post_merge_checks_green",),
        side_effects=("spawn postmortem agent", "unblock dependent tickets"),
    ),
    # Transient provider failures (timeout, 429/5xx) retry on their own counter —
    # budget.attempts is reserved for work that was built and judged by CI/review.
    # The `attempts_left` guard here asserts infra-retry capacity, not attempts.
    Transition(
        State.IN_PROGRESS, State.IN_PROGRESS, Trigger.WORKER_FAILED_RETRY, Actor.SYSTEM,
        requires=("attempts_left",),
        side_effects=("increment transient-retry counter (not the work attempt)",
                      "append transient worker error"),
    ),
    Transition(
        State.IN_PROGRESS, State.BLOCKED, Trigger.WORKER_FAILED_EXHAUSTED, Actor.SYSTEM,
        forbids=("attempts_left",),
        side_effects=("emit worker attempts exhausted",),
    ),
    Transition(
        State.MERGING, State.IN_PROGRESS, Trigger.POST_MERGE_CHECKS_FAILED, Actor.CI,
        requires=("attempts_left",),
        side_effects=("roll back merge", "increment attempt", "append post-merge failures"),
    ),
    Transition(
        State.MERGING, State.BLOCKED, Trigger.POST_MERGE_CHECKS_EXHAUSTED, Actor.CI,
        forbids=("attempts_left",),
        side_effects=("roll back merge", "emit ticket.attempts_exhausted"),
    ),
    Transition(
        State.MERGING, State.IN_PROGRESS, Trigger.REBASE_CONFLICT, Actor.CI,
        requires=("attempts_left",),
        side_effects=("increment attempt", "append conflict details to agent context"),
    ),
    Transition(
        State.MERGING, State.BLOCKED, Trigger.REBASE_CONFLICT_EXHAUSTED, Actor.CI,
        forbids=("attempts_left",),
        side_effects=("freeze conflicted sandbox", "send conflict to recovery agent"),
    ),
    Transition(
        State.IN_PROGRESS, State.BLOCKED, Trigger.NEEDS_HUMAN, Actor.AGENT,
        requires=("concrete_question",),
        side_effects=("freeze sandbox", "send problem to recovery agent"),
    ),
    *(
        Transition(
            s, State.BLOCKED, Trigger.BUDGET_EXHAUSTED, Actor.SYSTEM,
            side_effects=("write auto-triage note: what was tried, where it stalled",),
        )
        for s in sorted(ACTIVE, key=lambda s: s.value)
    ),
    Transition(
        State.BLOCKED, State.VERIFYING, Trigger.RECOVERY_COMPLETED, Actor.AGENT,
        side_effects=("run deterministic checks", "spawn independent reviewer if green"),
    ),
    Transition(
        State.BLOCKED, State.ESCALATED, Trigger.TRIAGE_ESCALATED, Actor.AGENT,
        side_effects=("summarize for human (not raw transcripts)",),
    ),
    Transition(
        State.BLOCKED, State.QUEUED, Trigger.DEPENDENCY_RESOLVED, Actor.SYSTEM,
        requires=("blocked_by_empty",),
        side_effects=("optionally top up budget per policy",),
    ),
    # A dependency that was abandoned can never reach `done`, so its dependents
    # would wait at the dispatch gate forever. They go to the human instead: only
    # a human may decide to drop the dead link, respec, or abandon the dependents.
    *(
        Transition(
            s, State.ESCALATED, Trigger.DEPENDENCY_ABANDONED, Actor.SYSTEM,
            side_effects=("summarize the dead dependency for the human",),
        )
        for s in (State.DRAFT, State.READY)
    ),
    Transition(
        State.ESCALATED, State.READY, Trigger.HUMAN_RESOLVED, Actor.HUMAN,
        requires=("spec_lint_ok",),
        side_effects=("emit ticket.ready",),
    ),
    Transition(
        State.ESCALATED, State.ABANDONED, Trigger.HUMAN_ABANDONED, Actor.HUMAN,
        # performed by sweep_abandoned(): commit leftovers, tag archive/<id>,
        # remove worktree + branch, log sandbox.archived
        side_effects=("archive sandbox", "mine partial learnings anyway"),
    ),
)

_BY_KEY: dict[tuple[State, Trigger], Transition] = {}
for _t in TRANSITIONS:
    _key = (_t.from_state, _t.trigger)
    if _key in _BY_KEY:
        raise RuntimeError(f"ambiguous transition table: duplicate {_key}")
    _BY_KEY[_key] = _t


class TransitionError(Exception):
    """Base for every refusal — the ticket stays exactly where it was."""


class UnknownTransition(TransitionError):
    pass


class ActorNotAllowed(TransitionError):
    pass


class GuardFailed(TransitionError):
    def __init__(self, transition: Transition, failed: list[str]):
        self.failed = failed
        super().__init__(
            f"guard failed for {transition.from_state.value} -> "
            f"{transition.to_state.value} ({transition.trigger.value}): "
            + ", ".join(failed)
        )


@dataclass(frozen=True)
class Result:
    new_state: State
    side_effects: tuple[str, ...]
    transition: Transition


def legal_triggers(state: State) -> tuple[Trigger, ...]:
    return tuple(t.trigger for t in TRANSITIONS if t.from_state == state)


def apply(state: State, trigger: Trigger, actor: Actor, ctx: GuardContext) -> Result:
    """Validate and resolve one transition. Raises TransitionError; never mutates."""
    transition = _BY_KEY.get((state, trigger))
    if transition is None:
        raise UnknownTransition(
            f"no transition from {state.value} via {trigger.value}; "
            f"legal triggers: {[t.value for t in legal_triggers(state)]}"
        )
    if actor != transition.actor:
        raise ActorNotAllowed(
            f"{trigger.value} may only be requested by {transition.actor.value}, "
            f"not {actor.value}"
        )
    failed = [f for f in transition.requires if not getattr(ctx, f)]
    failed += [f"not {f}" for f in transition.forbids if getattr(ctx, f)]
    if failed:
        raise GuardFailed(transition, failed)
    return Result(transition.to_state, transition.side_effects, transition)
