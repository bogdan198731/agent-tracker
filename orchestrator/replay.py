"""Workforce replay (design doc section 8.6) — regression testing for the fleet.

Because a ticket's input is its spec and its lifecycle is a deterministic walk of
the state machine, a corpus of tickets can be replayed against a candidate fleet
configuration (a new prompt / model / reviewer) and the outcomes diffed against a
baseline. Run it before rolling out any workforce change, exactly like tests before
a deploy.

This drives the REAL state_machine.apply(), so the transition legality a replay
exercises is the same the production loop enforces. A FleetConfig models simulated
worker behavior by ticket difficulty; a fuller build would replay recorded live
transcripts, but the outcome record and the diff are identical either way.
"""

from __future__ import annotations

from dataclasses import dataclass

from .state_machine import Actor, GuardContext, State, Trigger, apply

MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class Behavior:
    """How the fleet handles a difficulty band."""
    ci_failures: int          # CI attempts that fail before green
    review_rejections: int    # review rounds that request changes before approve
    build_cost_usd: float
    unresolvable: bool = False  # builder can't do it → escalates


@dataclass(frozen=True)
class FleetConfig:
    name: str
    profile: dict[str, Behavior]

    def behavior(self, difficulty: str) -> Behavior:
        return self.profile[difficulty]


@dataclass(frozen=True)
class Outcome:
    ticket_id: str
    difficulty: str
    state: str            # 'done' | 'escalated'
    attempts: int
    cost_usd: float

    @property
    def shipped(self) -> bool:
        return self.state == "done"


def simulate_ticket(ticket: dict, config: FleetConfig,
                    max_attempts: int = MAX_ATTEMPTS) -> Outcome:
    """Walk one ticket through the real state machine under a fleet config."""
    beh = config.behavior(ticket["difficulty"])
    tid = ticket["id"]
    state = State.DRAFT
    attempt = 1
    cost = 0.0
    ci_left = beh.ci_failures
    review_left = beh.review_rejections

    def go(trigger: Trigger, actor: Actor, **facts) -> None:
        nonlocal state
        state = apply(state, trigger, actor, GuardContext.all_clear(**facts)).new_state

    go(Trigger.SPEC_LINT_PASSED, Actor.SYSTEM)
    go(Trigger.DISPATCHED, Actor.SYSTEM)
    go(Trigger.WORKER_SPAWNED, Actor.SYSTEM)

    while True:
        cost += beh.build_cost_usd
        if beh.unresolvable:
            go(Trigger.NEEDS_HUMAN, Actor.AGENT, concrete_question=True)
            return Outcome(tid, ticket["difficulty"], "escalated", attempt, round(cost, 4))

        go(Trigger.VERIFICATION_REQUESTED, Actor.AGENT, diff_nonempty=True)

        if ci_left > 0:                       # CI gate red this attempt
            ci_left -= 1
            if attempt < max_attempts:
                attempt += 1
                go(Trigger.CHECKS_FAILED_RETRY, Actor.CI, attempts_left=True)
                continue
            go(Trigger.CHECKS_FAILED_EXHAUSTED, Actor.CI, attempts_left=False)
            go(Trigger.TRIAGE_ESCALATED, Actor.AGENT)
            return Outcome(tid, ticket["difficulty"], "escalated", attempt, round(cost, 4))

        go(Trigger.CHECKS_PASSED, Actor.CI, checks_green=True)

        if review_left > 0:                   # reviewer requests changes
            review_left -= 1
            if attempt < max_attempts:
                attempt += 1
                go(Trigger.CHANGES_REQUESTED, Actor.AGENT, attempts_left=True)
                continue
            go(Trigger.REVIEW_FLAGGED, Actor.AGENT)
            return Outcome(tid, ticket["difficulty"], "escalated", attempt, round(cost, 4))

        go(Trigger.REVIEW_APPROVED, Actor.AGENT)
        go(Trigger.MERGE_STARTED, Actor.CI, queue_slot_free=True)
        go(Trigger.MERGE_COMPLETED, Actor.CI, post_merge_checks_green=True)
        return Outcome(tid, ticket["difficulty"], "done", attempt, round(cost, 4))


def replay_corpus(corpus: list[dict], config: FleetConfig) -> list[Outcome]:
    return [simulate_ticket(t, config) for t in corpus]


@dataclass(frozen=True)
class TicketDelta:
    ticket_id: str
    kind: str             # 'regression' | 'improvement' | 'attempts' | 'cost' | 'same'
    detail: str


@dataclass
class ReplayReport:
    baseline: FleetConfig
    candidate: FleetConfig
    deltas: list[TicketDelta]
    base_pass: float
    cand_pass: float
    base_cost: float
    cand_cost: float

    @property
    def regressions(self) -> list[TicketDelta]:
        return [d for d in self.deltas if d.kind == "regression"]

    @property
    def improvements(self) -> list[TicketDelta]:
        return [d for d in self.deltas if d.kind == "improvement"]

    @property
    def rollout_ok(self) -> bool:
        """The gate: never ship a config that escalates a ticket the baseline shipped,
        or that drops the overall pass rate."""
        return not self.regressions and self.cand_pass >= self.base_pass


def diff(baseline: FleetConfig, candidate: FleetConfig,
         corpus: list[dict]) -> ReplayReport:
    base = {o.ticket_id: o for o in replay_corpus(corpus, baseline)}
    cand = {o.ticket_id: o for o in replay_corpus(corpus, candidate)}
    deltas: list[TicketDelta] = []
    for tid in base:
        b, c = base[tid], cand[tid]
        if b.shipped and not c.shipped:
            deltas.append(TicketDelta(tid, "regression",
                                      f"{b.state} -> {c.state} (no longer ships)"))
        elif not b.shipped and c.shipped:
            deltas.append(TicketDelta(tid, "improvement",
                                      f"{b.state} -> {c.state} (now ships)"))
        elif c.attempts != b.attempts:
            better = c.attempts < b.attempts
            deltas.append(TicketDelta(
                tid, "improvement" if better else "attempts",
                f"attempts {b.attempts} -> {c.attempts}, cost ${b.cost_usd:.2f} -> ${c.cost_usd:.2f}"))
        elif c.cost_usd != b.cost_usd:
            deltas.append(TicketDelta(tid, "cost",
                                      f"cost ${b.cost_usd:.2f} -> ${c.cost_usd:.2f}"))
        else:
            deltas.append(TicketDelta(tid, "same", "unchanged"))

    n = len(corpus)
    base_pass = sum(o.shipped for o in base.values()) / n
    cand_pass = sum(o.shipped for o in cand.values()) / n
    base_cost = sum(o.cost_usd for o in base.values())
    cand_cost = sum(o.cost_usd for o in cand.values())
    return ReplayReport(baseline, candidate, deltas,
                        base_pass, cand_pass, round(base_cost, 4), round(cand_cost, 4))
