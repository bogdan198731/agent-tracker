"""Environment preflight gates stop before a worker can spend model budget."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import sandbox
from orchestrator import orchestrator as orch


class SandboxPreflight(unittest.TestCase):
    def test_failed_preflight_stops_before_setup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ticket = {"id": "PF-1", "spec": {"repo": str(root)}, "execution": {},
                      "acceptance": []}
            snapshot = root / "snapshot.json"
            with mock.patch.object(sandbox, "run_preflight",
                                   return_value=(False, ["$ db-ready\nrefused"])), \
                 mock.patch.object(sandbox, "run_setup") as setup, \
                 mock.patch.object(sandbox, "_snapshot_file", return_value=snapshot):
                with self.assertRaises(sandbox.PreflightFailed) as raised:
                    sandbox.prepare(ticket)
            setup.assert_not_called()
            self.assertIn("refused", str(raised.exception))


class _EventCur:
    def __init__(self):
        self.events = []

    def execute(self, sql, params=None):
        if "insert into events" not in " ".join(sql.split()):
            raise AssertionError(sql)
        self.events.append((sql, params))


class OrchestratorPreflight(unittest.TestCase):
    def test_preflight_failure_is_audited_and_never_sent_to_recovery(self):
        failure = sandbox.PreflightFailed(
            ["$ db-ready --port 25432\nconnection refused"], code="service_unavailable")
        backend = SimpleNamespace(live=True,
                                  prepare_sandbox=mock.Mock(side_effect=failure))
        ticket = {"id": "PF-1", "title": "database feature", "state": "queued",
                  "spec": {"goal": "g"}, "acceptance": [],
                  "budget": {"attempts": 3}, "risk": {}, "links": {},
                  "execution": {"attempt": 1}}
        cur = _EventCur()
        with mock.patch.object(orch, "BACKEND", backend), \
             mock.patch.object(orch.test_author, "needed", return_value=False), \
             mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(cur, ticket), 1)
        self.assertEqual(len(cur.events), 1)
        payload = json.loads(cur.events[0][1][1])
        self.assertTrue(payload["fingerprint"])
        self.assertEqual(payload["code"], "service_unavailable")
        args = transition.call_args.args
        self.assertEqual(args[2], "sandbox_failed")
        self.assertTrue(args[4]["execution"]["nonrecoverable_blocker"])
        self.assertEqual(args[4]["execution"]["failure_code"], "service_unavailable")
        self.assertIn("before agent dispatch", args[4]["note"])


if __name__ == "__main__":
    unittest.main()
