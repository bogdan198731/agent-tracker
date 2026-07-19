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
        # Recovery adds blocked -> verifying and an exhausted merge-conflict route.
        # dependency_abandoned adds draft/ready -> escalated (dead-dependency sweep).
        self.assertEqual(len(TRANSITIONS), 31)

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

    def test_no_diff_can_still_enter_verification(self):
        ctx = GuardContext.all_clear(diff_nonempty=False)
        result = apply(State.IN_PROGRESS, Trigger.VERIFICATION_REQUESTED, Actor.AGENT, ctx)
        self.assertEqual(result.new_state, State.VERIFYING)

    def test_transient_worker_failure_has_bounded_retry(self):
        retry = apply(State.IN_PROGRESS, Trigger.WORKER_FAILED_RETRY, Actor.SYSTEM,
                      GuardContext.all_clear(attempts_left=True))
        self.assertEqual(retry.new_state, State.IN_PROGRESS)
        exhausted = apply(State.IN_PROGRESS, Trigger.WORKER_FAILED_EXHAUSTED, Actor.SYSTEM,
                          GuardContext.all_clear(attempts_left=False))
        self.assertEqual(exhausted.new_state, State.BLOCKED)

    def test_final_rejection_gets_recovery_before_human_escalation(self):
        blocked = apply(State.IN_REVIEW, Trigger.REVIEW_FLAGGED, Actor.AGENT, ALL_CLEAR)
        self.assertEqual(blocked.new_state, State.BLOCKED)
        retry = apply(State.BLOCKED, Trigger.RECOVERY_COMPLETED, Actor.AGENT, ALL_CLEAR)
        self.assertEqual(retry.new_state, State.VERIFYING)

    def test_builder_human_request_gets_recovery_first(self):
        blocked = apply(State.IN_PROGRESS, Trigger.NEEDS_HUMAN, Actor.AGENT, ALL_CLEAR)
        self.assertEqual(blocked.new_state, State.BLOCKED)

    def test_exhausted_merge_conflict_gets_recovery(self):
        ctx = GuardContext.all_clear(attempts_left=False)
        blocked = apply(State.MERGING, Trigger.REBASE_CONFLICT_EXHAUSTED, Actor.CI, ctx)
        self.assertEqual(blocked.new_state, State.BLOCKED)

    def test_red_post_merge_retries_or_blocks_but_never_finishes(self):
        retry = apply(State.MERGING, Trigger.POST_MERGE_CHECKS_FAILED, Actor.CI,
                      GuardContext.all_clear(attempts_left=True))
        self.assertEqual(retry.new_state, State.IN_PROGRESS)
        exhausted = apply(State.MERGING, Trigger.POST_MERGE_CHECKS_EXHAUSTED, Actor.CI,
                          GuardContext.all_clear(attempts_left=False))
        self.assertEqual(exhausted.new_state, State.BLOCKED)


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

    def test_dead_dependency_escalates_the_dependent(self):
        # An abandoned dependency can never reach 'done'; its draft/ready dependents
        # go to the human gate instead of waiting at the dispatch gate forever.
        for state in (State.DRAFT, State.READY):
            result = apply(state, Trigger.DEPENDENCY_ABANDONED, Actor.SYSTEM, ALL_CLEAR)
            self.assertEqual(result.new_state, State.ESCALATED)

    def test_only_the_system_may_declare_a_dependency_dead(self):
        with self.assertRaises(ActorNotAllowed):
            apply(State.READY, Trigger.DEPENDENCY_ABANDONED, Actor.AGENT, ALL_CLEAR)


if __name__ == "__main__":
    unittest.main()
