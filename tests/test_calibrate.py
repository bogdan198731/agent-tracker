"""Agent calibration: measure a benchmark run, derive an honest cost profile.

Runs against the mock OpenAI endpoint (no key, $0): a correct agent passes and
gets a floored/scaled true_cost from the measured spend; a broken agent is
flagged failed so its hand-entered profile is left alone (policy in server.py).
"""

import unittest

from orchestrator import calibrate, runners
from tests.mock_openai import MockOpenAI

GOOD = {"path": "clamp.py", "content": "def clamp(n, lo, hi):\n    return max(lo, min(hi, n))\n"}
BAD = {"path": "clamp.py", "content": "def clamp(n, lo, hi):\n    return n\n"}


class DeriveCosts(unittest.TestCase):
    def test_scales_from_the_measured_easy_cost(self):
        self.assertEqual(calibrate.derive_costs(0.04),
                         {"easy": 0.04, "medium": 0.10, "hard": 0.24})

    def test_a_free_local_agent_still_bids_the_floor(self):
        self.assertEqual(calibrate.derive_costs(0.0)["easy"], calibrate.FLOOR)


class BenchTicket(unittest.TestCase):
    def test_carries_model_and_endpoint_like_a_dispatched_ticket(self):
        t = calibrate.bench_ticket("gpt-x", "gpt-4o", "http://x/v1")
        self.assertEqual(t["execution"]["model"], "gpt-4o")
        self.assertEqual(t["execution"]["endpoint"], {"base": "http://x/v1"})
        self.assertEqual(t["execution"]["assignee"], "gpt-x")
        t2 = calibrate.bench_ticket("c", "claude-sonnet-5")
        self.assertEqual(t2["execution"]["endpoint"], {})


class Benchmark(unittest.TestCase):
    def test_a_correct_agent_passes_and_is_measured(self):
        with MockOpenAI(GOOD) as base:
            res = calibrate.run("mock-good", "mock-gpt", base)
        self.assertTrue(res["passed"])
        self.assertEqual(res["usd"], 0.0)              # localhost endpoint is free
        self.assertGreater(res["tokens"], 0)           # but usage is still metered
        self.assertGreater(res["seconds"], 0)
        self.assertEqual(res["true_cost"]["easy"], calibrate.FLOOR)

    def test_a_broken_agent_is_flagged_failed(self):
        with MockOpenAI(BAD) as base:
            res = calibrate.run("mock-bad", "mock-gpt", base)
        self.assertFalse(res["passed"])                # its "fix" doesn't pass the bench

    def test_endpoint_overrides_the_global_base(self):
        # global base dead on purpose — the per-agent endpoint must carry the run
        saved = runners.OPENAI_BASE
        try:
            runners.OPENAI_BASE = "http://127.0.0.1:1/v1"
            with MockOpenAI(GOOD) as base:
                res = calibrate.run("mock-ep", "mock-gpt", base)
            self.assertTrue(res["passed"])
        finally:
            runners.OPENAI_BASE = saved


if __name__ == "__main__":
    unittest.main()
