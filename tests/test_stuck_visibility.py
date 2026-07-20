"""'Why is my ticket stuck' must be answerable from the event log, not from a
terminal scrollback: failed spec lint and dispatcher holds are decisions, so they
land as events (ticket.lint_failed / ticket.dispatch_held), deduped per reason."""

import json
import unittest
from unittest import mock

from orchestrator import orchestrator as orch


class _Cur:
    """Answers the draft/ready sweeps' queries and records event inserts."""

    def __init__(self):
        self.events = []
        self._result = None
        self._rows = []

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        if "from lint_rules" in s:
            self._rows = []
        elif "from dispatchable" in s:
            self._result = {"ok": 1}
        elif "insert into events" in s:
            self.events.append(params)
        else:
            raise AssertionError(s)

    def fetchone(self):
        return self._result

    def fetchall(self):
        return self._rows


def _ticket(state):
    # acceptance empty + budget fields missing -> spec lint fails deterministically
    return {"id": "V-1", "state": state, "title": "t",
            "spec": {"goal": "g", "files": ["f.py"]}, "acceptance": [],
            "budget": {"attempts": 3}, "risk": {},
            "links": {"blocked_by": []}, "execution": {}}


class StuckVisibility(unittest.TestCase):
    def setUp(self):
        orch._LINT_NOTICES.clear()
        orch._HELD_NOTICES.clear()

    def test_draft_lint_failure_lands_in_the_event_log_once(self):
        cur = _Cur()
        self.assertEqual(orch.advance(cur, _ticket("draft")), 0)
        self.assertEqual(len(cur.events), 1)
        tid, payload = cur.events[0]
        self.assertEqual(tid, "V-1")
        self.assertIn("acceptance is empty", json.dumps(json.loads(payload)))
        # the same failing spec on the next sweep does not spam the log
        self.assertEqual(orch.advance(cur, _ticket("draft")), 0)
        self.assertEqual(len(cur.events), 1)

    def test_dispatch_hold_lands_in_the_event_log_once(self):
        cur = _Cur()
        t = _ticket("ready")
        with mock.patch.object(orch, "inflight_footprints", return_value=[]), \
             mock.patch.object(orch.dispatcher, "may_dispatch",
                               return_value=(False, "WIP 2/2 full")):
            self.assertEqual(orch.advance(cur, t), 0)
            self.assertEqual(orch.advance(cur, t), 0)
        self.assertEqual(len(cur.events), 1)
        self.assertEqual(json.loads(cur.events[0][1])["reason"], "WIP 2/2 full")

    def test_a_new_hold_reason_is_logged_again(self):
        cur = _Cur()
        t = _ticket("ready")
        with mock.patch.object(orch, "inflight_footprints", return_value=[]), \
             mock.patch.object(orch.dispatcher, "may_dispatch") as may:
            may.return_value = (False, "WIP 2/2 full")
            orch.advance(cur, t)
            may.return_value = (False, "conflicts with T-7 on f.py")
            orch.advance(cur, t)
        self.assertEqual([json.loads(p)["reason"] for _, p in cur.events],
                         ["WIP 2/2 full", "conflicts with T-7 on f.py"])


if __name__ == "__main__":
    unittest.main()
