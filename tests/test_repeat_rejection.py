"""EPIC-1-2 lessons: a repeated review finding goes to a human instead of paying for
more recovery passes, hard tickets get a strong model, and goals never require
anything an offline sandbox cannot produce."""

import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator import agents_live, blockers, planner, workers
from orchestrator import orchestrator as orch

# The real final review of EPIC-1-2 (trimmed), and an earlier wording of the same finding.
FINAL = ("## Finding: No CC0 tileset was actually added — ticket goal unmet\n"
         "What's shipped in src/assets/office-floor-tileset.png is a generated gray-noise PNG.\n"
         "EVIDENCE: src/assets/ASSETS.md:9 - \"Type: Procedurally-generated placeholder (not "
         "sourced from external CC0 tileset)\"\nVERDICT: changes")
EARLIER = ("## The tileset is not a licensed CC0 asset\nThe PNG is produced by a script.\n"
           "EVIDENCE: src/assets/ASSETS.md:4-9 - the asset notes say it is a placeholder\n"
           "VERDICT: changes")
NEW_DEFECT = ("## Collision ignores the map edge\n"
              "EVIDENCE: src/scenes/OfficeFloorScene.ts:88 - moving left at x=0 leaves the map\n"
              "VERDICT: changes")


class SameFinding(unittest.TestCase):
    def test_the_same_evidence_is_the_same_finding_whatever_the_wording(self):
        self.assertTrue(agents_live.same_finding(EARLIER, FINAL))

    def test_a_new_defect_is_not_a_repeat(self):
        self.assertFalse(agents_live.same_finding(EARLIER, NEW_DEFECT))
        self.assertFalse(agents_live.same_finding(EARLIER, EARLIER + "\n" + NEW_DEFECT))
        self.assertFalse(agents_live.same_finding(None, FINAL))

    def test_without_evidence_the_headings_decide(self):
        self.assertTrue(agents_live.same_finding("## Goal unmet\nno", "## goal  unmet\nstill no"))
        self.assertFalse(agents_live.same_finding("## Goal unmet", "## Something else"))
        self.assertFalse(agents_live.same_finding("no structure", "no structure"))


class _Cur:
    def execute(self, sql, params=None):
        pass

    def fetchone(self):
        return {"record_spend": False}


class Escalation(unittest.TestCase):
    def ticket(self, state="in_review", **execution):
        return {"id": "EPIC-1-2", "title": "office floor", "state": state, "spec": {"goal": "g"},
                "acceptance": [], "budget": {"attempts": 3}, "risk": {}, "links": {},
                "execution": {"attempt": 3, "assignee": "builder-1", **execution}}

    def advance(self, ticket, review=None):
        backend = SimpleNamespace(live=False, review=None, recover=None)
        pumped = ("done", {"verdict": "changes", "notes": review, "usd": 0, "tokens": 0})
        with mock.patch.object(orch, "BACKEND", backend), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump", return_value=pumped), \
             mock.patch.object(orch, "transition") as transition:
            orch.advance(_Cur(), ticket)
        return transition.call_args.args

    def test_the_first_rejection_goes_to_recovery_and_is_remembered(self):
        args = self.advance(self.ticket(recovery_cycles=0), EARLIER)
        self.assertEqual(args[2], "review_flagged")
        self.assertFalse(args[4]["execution"]["repeat_rejection"])
        self.assertEqual(args[4]["execution"]["last_rejection"], EARLIER)
        self.assertIn("recovery requested", args[4]["note"])

    def test_the_same_finding_after_recovery_goes_straight_to_a_human(self):
        args = self.advance(self.ticket(recovery_cycles=1, last_rejection=EARLIER), FINAL)
        self.assertTrue(args[4]["execution"]["repeat_rejection"])
        self.assertIn("a human must decide", args[4]["note"])
        blocked = self.ticket("blocked", recovery_cycles=1, repeat_rejection=True,
                              recovery_issue="Reviewer rejected the final attempt:\n" + FINAL)
        args = self.advance(blocked)
        self.assertEqual(args[2], "triage_escalated")
        self.assertIn("needs a human decision", args[4]["note"])

    def test_a_new_finding_after_recovery_gets_another_recovery_pass(self):
        args = self.advance(self.ticket(recovery_cycles=1, last_rejection=EARLIER), NEW_DEFECT)
        self.assertFalse(args[4]["execution"]["repeat_rejection"])

    def test_the_same_finding_on_the_next_normal_attempt_stops_early(self):
        # Do not pay for every configured attempt before noticing that the worker
        # did not move a concrete reviewer finding.
        args = self.advance(self.ticket(attempt=2, last_rejection=EARLIER), FINAL)
        self.assertEqual(args[2], "review_flagged")
        self.assertTrue(args[4]["execution"]["repeat_rejection"])
        self.assertIn("human must decide", args[4]["note"])

    def test_a_no_change_retry_skips_the_second_reviewer_call(self):
        t = self.ticket(attempt=2, last_rejection=EARLIER, no_change=True)
        backend = SimpleNamespace(live=False, review=None)
        with mock.patch.object(orch, "BACKEND", backend), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump") as pump, \
             mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(_Cur(), t), 1)
        pump.assert_not_called()
        args = transition.call_args.args
        self.assertEqual(args[2], "review_flagged")
        self.assertTrue(args[4]["execution"]["repeat_rejection"])

    def test_a_human_requeue_starts_with_a_clean_slate(self):
        backend = SimpleNamespace(prepare_sandbox=mock.Mock())
        queued = self.ticket("queued", last_rejection=FINAL, repeat_rejection=True)
        with mock.patch.object(orch, "BACKEND", backend), \
             mock.patch.object(orch, "transition") as transition:
            orch.advance(_Cur(), queued)
        spawned = transition.call_args.args[4]["execution"]
        self.assertEqual((spawned["last_rejection"], spawned["repeat_rejection"]), (None, False))
        self.assertIsNone(spawned["last_blocker_fingerprint"])
        self.assertFalse(spawned["repeat_blocker"])


class DeterministicBlocker(unittest.TestCase):
    FAILURE = "$ npm run build\nconnection refused at 127.0.0.1:25432"

    def ticket(self, *, attempt=1, **execution):
        return {"id": "T-DB", "title": "verify database", "state": "verifying",
                "spec": {"goal": "g"}, "acceptance": [],
                "budget": {"attempts": 3}, "risk": {}, "links": {},
                "execution": {"attempt": attempt, "assignee": "builder-1", **execution}}

    def advance(self, ticket):
        backend = SimpleNamespace(live=False, run_checks=None)
        with mock.patch.object(orch, "BACKEND", backend), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump",
                               return_value=("done", (False, [self.FAILURE]))), \
             mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(_Cur(), ticket), 1)
        return transition.call_args.args

    def test_first_failure_gets_one_worker_retry_and_is_fingerprinted(self):
        args = self.advance(self.ticket())
        self.assertEqual(args[2], "checks_failed_retry")
        execution = args[4]["execution"]
        self.assertEqual(execution["attempt"], 2)
        self.assertEqual(execution["last_blocker_kind"], "ci")
        self.assertTrue(execution["last_blocker_fingerprint"])
        self.assertFalse(execution["repeat_blocker"])

    def test_same_failure_after_the_retry_opens_the_circuit(self):
        saved = blockers.evidence("ci", self.FAILURE)
        args = self.advance(self.ticket(attempt=2, **saved))
        self.assertEqual(args[2], "checks_failed_exhausted")
        self.assertTrue(args[4]["execution"]["repeat_blocker"])
        self.assertIn("human action required", args[4]["note"])

    def test_open_circuit_escalates_without_a_recovery_agent(self):
        t = self.ticket(attempt=2, recovery_issue=self.FAILURE, repeat_blocker=True)
        t["state"] = "blocked"
        backend = SimpleNamespace(live=False)
        with mock.patch.object(orch, "BACKEND", backend), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "_pump") as pump, \
             mock.patch.object(orch, "transition") as transition:
            orch.advance(_Cur(), t)
        pump.assert_not_called()
        self.assertEqual(transition.call_args.args[2], "triage_escalated")

    def test_fingerprint_ignores_volatile_diagnostic_values(self):
        before = "C:\\work\\app\\build.log:41 at 2026-11-04T09:01:22Z pid 45678 refused"
        after = "C:\\work\\app\\build.log:92 at 2026-11-04T09:05:47Z pid 99881 refused"
        self.assertEqual(blockers.fingerprint(before), blockers.fingerprint(after))

    def test_fingerprint_keeps_semantic_ports_distinct(self):
        first = "connection refused at 127.0.0.1:25432"
        second = "connection refused at 127.0.0.1:5432"
        self.assertNotEqual(blockers.fingerprint(first), blockers.fingerprint(second))


class BuilderModel(unittest.TestCase):
    def model(self, difficulty, risk="low"):
        return workers.choose_builder({"id": "T-1", "spec": {"difficulty": difficulty},
                                       "risk": {"level": risk}})["model"]

    def test_difficulty_picks_the_model_and_risk_can_only_raise_it(self):
        self.assertEqual(self.model("easy"), "claude-haiku-4-5-20251001")
        self.assertEqual(self.model("medium"), "claude-sonnet-5")
        self.assertEqual(self.model("hard"), "claude-opus-5")     # EPIC-1-2 ran on Haiku
        self.assertEqual(self.model("easy", "high"), "claude-opus-5")
        self.assertEqual(self.model("hard", "low"), "claude-opus-5")
        self.assertEqual(self.model(None), "claude-sonnet-5")


class Offline(unittest.TestCase):
    def test_goals_never_require_what_an_offline_sandbox_cannot_produce(self):
        prompt = planner.decomposition_prompt("an RPG with a licensed CC0 tileset")
        self.assertIn("Agents work OFFLINE", prompt)
        self.assertIn("never make a goal require the real asset", prompt)
        ticket = {"id": "T-1", "title": "t", "acceptance": [], "execution": {},
                  "spec": {"goal": "g", "constraints": [], "non_goals": [], "files": []}}
        with mock.patch("orchestrator.context.for_prompt", return_value=""):
            self.assertIn("There is no internet access", agents_live.builder_prompt(ticket))


if __name__ == "__main__":
    unittest.main()
