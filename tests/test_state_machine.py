"""Unit tests for the pure state machine. Run from the project root:

    python -m unittest discover -v
"""

import unittest

from orchestrator.state_machine import (
    ACTIVE, TERMINAL, TRANSITIONS,
    Actor, ActorNotAllowed, GuardContext, GuardFailed, State, Trigger,
    UnknownTransition, apply, legal_triggers,
)

ALL_CLEAR = GuardContext.all_clear()


class HappyPath(unittest.TestCase):
    def test_full_lifecycle(self):
        route = [
            (Trigger.SPEC_LINT_PASSED, Actor.SYSTEM, State.READY),
            (Trigger.DISPATCHED, Actor.SYSTEM, State.QUEUED),
            (Trigger.WORKER_SPAWNED, Actor.SYSTEM, State.IN_PROGRESS),
            (Trigger.VERIFICATION_REQUESTED, Actor.AGENT, State.VERIFYING),
            (Trigger.CHECKS_PASSED, Actor.CI, State.IN_REVIEW),
            (Trigger.REVIEW_APPROVED, Actor.AGENT, State.APPROVED),
            (Trigger.MERGE_STARTED, Actor.CI, State.MERGING),
            (Trigger.MERGE_COMPLETED, Actor.CI, State.DONE),
        ]
        state = State.DRAFT
        for trigger, actor, expected in route:
            state = apply(state, trigger, actor, ALL_CLEAR).new_state
            self.assertEqual(state, expected)


class Legality(unittest.TestCase):
    def test_unknown_transition_refused(self):
        with self.assertRaises(UnknownTransition):
            apply(State.DRAFT, Trigger.MERGE_COMPLETED, Actor.CI, ALL_CLEAR)

    def test_no_state_skipping(self):
        with self.assertRaises(UnknownTransition):
            apply(State.READY, Trigger.VERIFICATION_REQUESTED, Actor.AGENT, ALL_CLEAR)

    def test_terminal_states_have_no_exits(self):
        for state in TERMINAL:
            self.assertEqual(legal_triggers(state), ())

    def test_table_matches_design_doc(self):
        # 14 single transitions + budget_exhausted from each of the 4 active states
        # + blocked handling (2) + escalated handling (2) - see design doc section 3 -
        # + sandbox_failed (queued -> blocked: prepare crashed, don't wedge the queue).
        self.assertEqual(len(TRANSITIONS), 23)

    def test_sandbox_failure_escapes_queued(self):
        res = apply(State.QUEUED, Trigger.SANDBOX_FAILED, Actor.SYSTEM, ALL_CLEAR)
        self.assertEqual(res.new_state, State.BLOCKED)


class ActorEnforcement(unittest.TestCase):
    def test_agent_cannot_declare_checks_passed(self):
        with self.assertRaises(ActorNotAllowed):
            apply(State.VERIFYING, Trigger.CHECKS_PASSED, Actor.AGENT, ALL_CLEAR)

    def test_agent_cannot_complete_merge(self):
        with self.assertRaises(ActorNotAllowed):
            apply(State.MERGING, Trigger.MERGE_COMPLETED, Actor.AGENT, ALL_CLEAR)

    def test_system_cannot_resolve_escalation(self):
        with self.assertRaises(ActorNotAllowed):
            apply(State.ESCALATED, Trigger.HUMAN_RESOLVED, Actor.SYSTEM, ALL_CLEAR)

    def test_verified_states_reachable_only_via_ci(self):
        for t in TRANSITIONS:
            if t.to_state in (State.IN_REVIEW, State.DONE):
                self.assertEqual(t.actor, Actor.CI,
                                 f"{t.trigger.value} must be CI-only")


class Guards(unittest.TestCase):
    def test_retry_requires_attempts_left(self):
        ctx = GuardContext.all_clear(attempts_left=False)
        with self.assertRaises(GuardFailed):
            apply(State.VERIFYING, Trigger.CHECKS_FAILED_RETRY, Actor.CI, ctx)
        # ... and the exhausted route opens up exactly then.
        result = apply(State.VERIFYING, Trigger.CHECKS_FAILED_EXHAUSTED, Actor.CI, ctx)
        self.assertEqual(result.new_state, State.BLOCKED)

    def test_exhausted_route_closed_while_attempts_remain(self):
        with self.assertRaises(GuardFailed):
            apply(State.VERIFYING, Trigger.CHECKS_FAILED_EXHAUSTED, Actor.CI, ALL_CLEAR)

    def test_risky_ticket_needs_human_signoff(self):
        ctx = GuardContext.all_clear(human_signed_if_risky=False)
        with self.assertRaises(GuardFailed):
            apply(State.IN_REVIEW, Trigger.REVIEW_APPROVED, Actor.AGENT, ctx)

    def test_escalation_needs_a_concrete_question(self):
        ctx = GuardContext.all_clear(concrete_question=False)
        with self.assertRaises(GuardFailed):
            apply(State.IN_PROGRESS, Trigger.NEEDS_HUMAN, Actor.AGENT, ctx)

    def test_dispatch_blocked_by_open_dependencies(self):
        ctx = GuardContext.all_clear(blocked_by_empty=False)
        with self.assertRaises(GuardFailed):
            apply(State.READY, Trigger.DISPATCHED, Actor.SYSTEM, ctx)

    def test_guard_failure_names_the_missing_fact(self):
        ctx = GuardContext.all_clear(diff_nonempty=False)
        with self.assertRaises(GuardFailed) as caught:
            apply(State.IN_PROGRESS, Trigger.VERIFICATION_REQUESTED, Actor.AGENT, ctx)
        self.assertIn("diff_nonempty", str(caught.exception))


class BudgetGuard(unittest.TestCase):
    def test_every_active_state_can_be_blocked(self):
        for state in ACTIVE:
            result = apply(state, Trigger.BUDGET_EXHAUSTED, Actor.SYSTEM, ALL_CLEAR)
            self.assertEqual(result.new_state, State.BLOCKED)

    def test_recovery_paths_from_blocked(self):
        self.assertEqual(
            apply(State.BLOCKED, Trigger.DEPENDENCY_RESOLVED, Actor.SYSTEM,
                  ALL_CLEAR).new_state,
            State.QUEUED)
        self.assertEqual(
            apply(State.BLOCKED, Trigger.TRIAGE_ESCALATED, Actor.AGENT,
                  ALL_CLEAR).new_state,
            State.ESCALATED)


class EscalationLoop(unittest.TestCase):
    def test_human_reentry_relints_the_spec(self):
        ctx = GuardContext.all_clear(spec_lint_ok=False)
        with self.assertRaises(GuardFailed):
            apply(State.ESCALATED, Trigger.HUMAN_RESOLVED, Actor.HUMAN, ctx)
        result = apply(State.ESCALATED, Trigger.HUMAN_RESOLVED, Actor.HUMAN, ALL_CLEAR)
        self.assertEqual(result.new_state, State.READY)

    def test_abandon_is_terminal_and_human_only(self):
        result = apply(State.ESCALATED, Trigger.HUMAN_ABANDONED, Actor.HUMAN, ALL_CLEAR)
        self.assertEqual(result.new_state, State.ABANDONED)
        self.assertEqual(legal_triggers(State.ABANDONED), ())


if __name__ == "__main__":
    unittest.main()
