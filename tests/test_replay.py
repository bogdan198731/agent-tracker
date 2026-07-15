"""Unit tests for workforce replay (design doc 8.6)."""

import unittest

from orchestrator.replay import Behavior, FleetConfig, diff, simulate_ticket


def cfg(name, easy, medium, hard):
    return FleetConfig(name, {"easy": easy, "medium": medium, "hard": hard})


PERFECT = Behavior(ci_failures=0, review_rejections=0, build_cost_usd=0.05)


class Simulate(unittest.TestCase):
    def test_clean_ticket_ships_in_one_attempt(self):
        c = cfg("v", PERFECT, PERFECT, PERFECT)
        out = simulate_ticket({"id": "T", "difficulty": "easy"}, c)
        self.assertEqual(out.state, "done")
        self.assertEqual(out.attempts, 1)
        self.assertAlmostEqual(out.cost_usd, 0.05)

    def test_ci_retry_costs_an_extra_build(self):
        c = cfg("v", PERFECT, Behavior(1, 0, 0.05), PERFECT)
        out = simulate_ticket({"id": "T", "difficulty": "medium"}, c)
        self.assertEqual(out.state, "done")
        self.assertEqual(out.attempts, 2)
        self.assertAlmostEqual(out.cost_usd, 0.10)

    def test_too_many_rejections_escalate(self):
        # 3 rejections with max 3 attempts: never approved before attempts run out.
        c = cfg("v", PERFECT, PERFECT, Behavior(0, 3, 0.05))
        out = simulate_ticket({"id": "T", "difficulty": "hard"}, c)
        self.assertEqual(out.state, "escalated")

    def test_two_rejections_still_ship_on_the_third_attempt(self):
        # Guards against off-by-one: 2 rejections leave a third attempt that ships.
        c = cfg("v", PERFECT, PERFECT, Behavior(0, 2, 0.05))
        out = simulate_ticket({"id": "T", "difficulty": "hard"}, c)
        self.assertEqual(out.state, "done")
        self.assertEqual(out.attempts, 3)

    def test_unresolvable_escalates_immediately(self):
        c = cfg("v", Behavior(0, 0, 0.05, unresolvable=True), PERFECT, PERFECT)
        out = simulate_ticket({"id": "T", "difficulty": "easy"}, c)
        self.assertEqual(out.state, "escalated")
        self.assertEqual(out.attempts, 1)


class Diff(unittest.TestCase):
    def setUp(self):
        self.corpus = [{"id": "E", "difficulty": "easy"},
                       {"id": "H", "difficulty": "hard"}]
        self.baseline = cfg("v1", PERFECT, PERFECT, Behavior(1, 1, 0.05))

    def test_regression_blocks_rollout(self):
        # candidate over-rejects hard → escalates what used to ship.
        candidate = cfg("v2", PERFECT, PERFECT, Behavior(1, 2, 0.05))
        report = diff(self.baseline, candidate, self.corpus)
        self.assertEqual(len(report.regressions), 1)
        self.assertEqual(report.regressions[0].ticket_id, "H")
        self.assertFalse(report.rollout_ok)

    def test_clean_improvement_passes_gate(self):
        # candidate fixes hard in one attempt → strictly better.
        candidate = cfg("v2", PERFECT, PERFECT, PERFECT)
        report = diff(self.baseline, candidate, self.corpus)
        self.assertEqual(report.regressions, [])
        self.assertGreaterEqual(report.cand_pass, report.base_pass)
        self.assertTrue(report.rollout_ok)

    def test_pass_rate_is_fraction_shipped(self):
        candidate = cfg("v2", PERFECT, PERFECT, Behavior(1, 2, 0.05))
        report = diff(self.baseline, candidate, self.corpus)
        self.assertEqual(report.base_pass, 1.0)   # both ship under baseline
        self.assertEqual(report.cand_pass, 0.5)   # hard escalates under candidate

    def test_cheaper_but_regressed_still_blocks(self):
        # A config that escalates early is cheaper yet must not roll out.
        candidate = cfg("v2", PERFECT, PERFECT, Behavior(0, 0, 0.05, unresolvable=True))
        report = diff(self.baseline, candidate, self.corpus)
        self.assertLess(report.cand_cost, report.base_cost)
        self.assertFalse(report.rollout_ok)


if __name__ == "__main__":
    unittest.main()
