"""An abandoned dependency can never reach 'done', so the dispatch gate would hold
its dependents forever. The orchestrator sweeps draft/ready dependents to the human
gate, and a human re-queue drops the dead links — nothing wedges silently."""

import json
import unittest
from unittest import mock

from orchestrator import orchestrator as orch
from ui import server


class _SweepCur:
    """Answers only the dead-dependency lookup; anything else is a test failure."""

    def __init__(self, abandoned):
        self.abandoned = abandoned
        self._rows = []

    def execute(self, sql, params=None):
        assert "state = 'abandoned'" in " ".join(sql.split()), sql
        self._rows = [{"id": i} for i in (params[0] if params else [])
                      if i in self.abandoned]

    def fetchall(self):
        return self._rows


def _ticket(state):
    return {"id": "F-2", "state": state, "title": "feature",
            "spec": {"goal": "g", "files": ["f.py"]}, "acceptance": [],
            "budget": {"attempts": 3}, "risk": {}, "execution": {},
            "links": {"blocked_by": ["F-1"], "blocks": [], "relates": []}}


class DeadDependencyLookup(unittest.TestCase):
    def test_no_links_means_no_query(self):
        cur = mock.Mock()
        self.assertEqual(orch.dead_dependencies(cur, {"links": {"blocked_by": []}}), [])
        self.assertEqual(orch.dead_dependencies(cur, {}), [])
        cur.execute.assert_not_called()

    def test_reports_only_abandoned_dependencies(self):
        cur = _SweepCur(abandoned={"T-DEAD"})
        t = {"links": {"blocked_by": ["T-DEAD", "T-OPEN"]}}
        self.assertEqual(orch.dead_dependencies(cur, t), ["T-DEAD"])


class Sweep(unittest.TestCase):
    def test_dependents_of_an_abandoned_ticket_escalate(self):
        for state in ("draft", "ready"):
            with mock.patch.object(orch, "transition") as transition:
                self.assertEqual(orch.advance(_SweepCur({"F-1"}), _ticket(state)), 1)
            args = transition.call_args.args
            self.assertEqual(args[1:4],
                             ("F-2", "dependency_abandoned", "system:dependency-sweep"))
            self.assertIn("F-1", args[4]["note"])

    def test_live_dependencies_do_not_trigger_the_sweep(self):
        t = _ticket("ready")
        cur = mock.Mock()
        cur.execute = mock.Mock()
        cur.fetchall = mock.Mock(return_value=[])       # F-1 exists but isn't abandoned
        cur.fetchone = mock.Mock(return_value=None)     # ...and F-2 isn't dispatchable yet
        with mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(cur, t), 0)   # stays ready — no escalation
        transition.assert_not_called()


class _RequeueCur:
    """Records every statement _drop_dead_dependencies issues."""

    def __init__(self, abandoned):
        self.abandoned = abandoned
        self.executed = []
        self._rows = []

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.executed.append((s, params))
        if "state = 'abandoned'" in s:
            self._rows = [{"id": i} for i in params[0] if i in self.abandoned]

    def fetchall(self):
        return self._rows


class DropDeadDependenciesOnRequeue(unittest.TestCase):
    def test_requeue_drops_only_the_abandoned_links(self):
        cur = _RequeueCur({"F-1"})
        ticket = {"id": "F-2", "links": {"blocked_by": ["F-1", "F-3"], "blocks": []}}
        self.assertEqual(server._drop_dead_dependencies(cur, ticket), ["F-1"])
        update = next(p for s, p in cur.executed
                      if s.startswith("update tickets set links"))
        self.assertEqual(json.loads(update[0])["blocked_by"], ["F-3"])
        event = next(p for s, p in cur.executed if "insert into events" in s)
        self.assertEqual(json.loads(event[1])["dropped"], ["F-1"])

    def test_open_dependencies_are_kept_untouched(self):
        cur = _RequeueCur(set())
        ticket = {"id": "F-2", "links": {"blocked_by": ["F-3"]}}
        self.assertEqual(server._drop_dead_dependencies(cur, ticket), [])
        self.assertFalse(any(s.startswith("update") for s, _ in cur.executed))

    def test_no_dependencies_means_no_queries(self):
        cur = mock.Mock()
        self.assertEqual(server._drop_dead_dependencies(cur, {"id": "X", "links": {}}), [])
        cur.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
