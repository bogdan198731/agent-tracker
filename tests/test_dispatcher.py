"""Unit tests for conflict-aware, WIP-limited dispatch."""

import unittest

from orchestrator.dispatcher import footprint, may_dispatch


class Footprint(unittest.TestCase):
    def test_reads_spec_files(self):
        self.assertEqual(footprint({"spec": {"files": ["a.py", "b.py"]}}), {"a.py", "b.py"})

    def test_missing_is_empty(self):
        self.assertEqual(footprint({}), set())

    def test_shared_integration_files_are_reserved(self):
        ticket = {"spec": {"files": ["src/card.astro"],
                           "shared_files": ["src/pages/index.astro"]}}
        self.assertEqual(footprint(ticket),
                         {"src/card.astro", "src/pages/index.astro"})
        self.assertEqual(footprint({"spec": {}}), set())


class WipLimit(unittest.TestCase):
    def test_blocks_at_limit(self):
        inflight = [("T1", {"a"}), ("T2", {"b"})]
        ok, why = may_dispatch({"c"}, inflight, wip_limit=2)
        self.assertFalse(ok)
        self.assertIn("WIP", why)

    def test_allows_under_limit(self):
        ok, _ = may_dispatch({"c"}, [("T1", {"a"})], wip_limit=2)
        self.assertTrue(ok)

    def test_empty_fleet_dispatches(self):
        ok, why = may_dispatch({"a"}, [], wip_limit=3)
        self.assertTrue(ok)
        self.assertEqual(why, "clear")


class ConflictDetection(unittest.TestCase):
    def test_overlap_is_held(self):
        ok, why = may_dispatch({"auth.py"}, [("T1", {"auth.py", "session.py"})], wip_limit=5)
        self.assertFalse(ok)
        self.assertIn("conflicts with T1", why)
        self.assertIn("auth.py", why)

    def test_disjoint_runs_parallel(self):
        ok, _ = may_dispatch({"billing.py"}, [("T1", {"auth.py"})], wip_limit=5)
        self.assertTrue(ok)

    def test_conflict_beats_available_slot(self):
        # A slot is free (1 < 5) but the file clash still holds the ticket.
        ok, why = may_dispatch({"x"}, [("T1", {"x"})], wip_limit=5)
        self.assertFalse(ok)
        self.assertIn("conflicts", why)


class UnknownFootprint(unittest.TestCase):
    def test_unknown_needs_exclusive(self):
        ok, why = may_dispatch(set(), [("T1", {"a"})], wip_limit=5)
        self.assertFalse(ok)
        self.assertIn("exclusive", why)

    def test_unknown_runs_when_fleet_idle(self):
        ok, why = may_dispatch(set(), [], wip_limit=5)
        self.assertTrue(ok)
        self.assertIn("exclusive", why)


if __name__ == "__main__":
    unittest.main()
