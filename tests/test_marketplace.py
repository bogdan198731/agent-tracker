"""Unit tests for marketplace dispatch (design doc 8.1)."""

import json
import unittest

from orchestrator import orchestrator as orch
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


class _RepCur:
    """Fake cursor for update_agent_reputation: canned spend + reputation rows."""

    def __init__(self, spent, rep):
        self.spent, self.rep = spent, rep
        self.spend_query = None
        self.updates = []
        self._result = None

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        if "from spend_ledger" in s:
            self.spend_query = s
            self._result = {"spent": self.spent}
        elif s.startswith("select reputation"):
            self._result = {"reputation": self.rep}
        elif s.startswith("update agents"):
            self.updates.append(params)

    def fetchone(self):
        return self._result


class ReputationWindow(unittest.TestCase):
    """The winner's actual/bid ratio must use record_spend()'s enforcement window:
    a human-resolved requeue runs a fresh auction, so the new winner must not be
    branded with spend from a previous run it did not perform."""

    def test_reputation_learns_from_the_current_run_window_only(self):
        cur = _RepCur(spent=2.0, rep={"rep": 1.0})
        t = {"id": "M-1", "execution": {"assignee": "b1", "bid_est": 1.0}}
        orch.update_agent_reputation(cur, t)
        # the spend query is windowed to work since the latest human requeue
        self.assertIn("human_resolved", cur.spend_query)
        self.assertIn("recorded_at", cur.spend_query)
        # ...and the update applies the standard actual/bid learning rule
        new_rep = json.loads(cur.updates[0][0])["rep"]
        self.assertEqual(new_rep, update_reputation(1.0, 1.0, 2.0))

    def test_no_bid_no_update(self):
        cur = _RepCur(spent=2.0, rep={"rep": 1.0})
        orch.update_agent_reputation(cur, {"id": "M-1", "execution": {"assignee": "b1"}})
        self.assertIsNone(cur.spend_query)
        self.assertEqual(cur.updates, [])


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
