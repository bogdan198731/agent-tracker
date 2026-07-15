"""Unit tests for marketplace dispatch (design doc 8.1)."""

import unittest

from orchestrator.marketplace import (
    Bid, SimAgent, award, expected_cost, update_reputation,
)


class Award(unittest.TestCase):
    def setUp(self):
        self.bids = [Bid("ace", 0.08, 0.9, "plan"),
                     Bid("gambler", 0.06, 0.3, "plan"),
                     Bid("plodder", 0.10, 1.0, "plan")]

    def test_cheapest_ignores_reputation(self):
        winner = award(self.bids, {"gambler": 5.0}, "cheapest")
        self.assertEqual(winner.agent_id, "gambler")

    def test_calibrated_discounts_a_serial_underbidder(self):
        # gambler's bids have historically cost 3.3x → its $0.06 is really ~$0.20.
        reps = {"ace": 1.0, "gambler": 3.3, "plodder": 1.0}
        winner = award(self.bids, reps, "calibrated")
        self.assertEqual(winner.agent_id, "ace")

    def test_calibrated_trusts_unknown_agent_at_face_value(self):
        winner = award(self.bids, {}, "calibrated")
        self.assertEqual(winner.agent_id, "gambler")  # no record yet → lowest bid wins

    def test_unknown_strategy_raises(self):
        with self.assertRaises(ValueError):
            award(self.bids, {}, "vibes")


class Reputation(unittest.TestCase):
    def test_overrun_pushes_reputation_up(self):
        rep = update_reputation(1.0, est_cost=0.06, actual_cost=0.20)
        self.assertGreater(rep, 1.0)

    def test_accurate_bid_stays_calibrated(self):
        rep = update_reputation(1.0, est_cost=0.10, actual_cost=0.10)
        self.assertEqual(rep, 1.0)

    def test_expected_cost_recovers_real_cost(self):
        # A bid of 0.06 from an agent with rep 3.33 predicts ~the real 0.20.
        self.assertAlmostEqual(expected_cost(Bid("g", 0.06, 0.3, "p"), 3.33), 0.20, places=2)


class Learning(unittest.TestCase):
    def test_calibrated_beats_cheapest_over_a_stream(self):
        agents = [SimAgent("ace", {"medium": 0.08}, 1.0),
                  SimAgent("gambler", {"medium": 0.20}, 0.3)]
        stream = [{"id": f"T{i}", "difficulty": "medium"} for i in range(5)]

        def total(strategy):
            by_id = {a.id: a for a in agents}
            reps = {a.id: 1.0 for a in agents}
            spend = 0.0
            for t in stream:
                bids = [a.bid(t) for a in agents]
                w = award(bids, reps, strategy)
                actual = by_id[w.agent_id].actual_cost(t)
                spend += actual
                reps[w.agent_id] = update_reputation(reps[w.agent_id], w.est_cost, actual)
            return spend

        self.assertLess(total("calibrated"), total("cheapest"))


if __name__ == "__main__":
    unittest.main()
