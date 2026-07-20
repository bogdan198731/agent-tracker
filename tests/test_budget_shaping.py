"""The ticket budget shapes execution instead of only auditing it afterwards:
each model step's timeout fits the REMAINING wall-clock budget, and the OpenAI
loop also stops at turn boundaries when the remaining token budget is gone."""

import unittest
from unittest import mock

from orchestrator import agents_live, runners
from orchestrator import orchestrator as orch


class StepTimeout(unittest.TestCase):
    def _ticket(self, seconds=None):
        execution = {} if seconds is None else {"budget_remaining": {"seconds": seconds}}
        return {"id": "T-1", "execution": execution}

    def test_without_attachment_the_default_holds(self):
        self.assertEqual(agents_live.step_timeout(self._ticket(), 600), 600)

    def test_shrinks_to_the_remaining_budget(self):
        self.assertEqual(agents_live.step_timeout(self._ticket(seconds=120), 600), 120)

    def test_never_below_the_floor(self):
        # a guaranteed-timeout call would only burn tokens; overshoot is bounded
        self.assertEqual(agents_live.step_timeout(self._ticket(seconds=5), 600),
                         agents_live.MIN_STEP_SECONDS)

    def test_never_above_the_step_default(self):
        self.assertEqual(agents_live.step_timeout(self._ticket(seconds=99999), 600), 600)


class _BudgetCur:
    def __init__(self, secs, toks):
        self._row = {"secs": secs, "toks": toks}
        self.query = None

    def execute(self, sql, params=None):
        self.query = " ".join(sql.split())

    def fetchone(self):
        return self._row


class RemainingBudget(unittest.TestCase):
    def test_windowed_like_record_spend(self):
        cur = _BudgetCur(secs=540, toks=400)
        t = {"id": "T-1", "budget": {"wall_clock_minutes": 10, "tokens": 1000}}
        self.assertEqual(orch.remaining_budget(cur, t),
                         {"seconds": 60, "tokens": 600})
        # the same enforcement window as record_spend: since the last requeue
        self.assertIn("human_resolved", cur.query)
        self.assertIn("recorded_at", cur.query)

    def test_never_negative(self):
        cur = _BudgetCur(secs=9999, toks=9999)
        t = {"id": "T-1", "budget": {"wall_clock_minutes": 1, "tokens": 10}}
        self.assertEqual(orch.remaining_budget(cur, t), {"seconds": 0, "tokens": 0})

    def test_attach_never_mutates_the_db_row(self):
        cur = _BudgetCur(secs=0, toks=0)
        original = {"attempt": 1}
        job = {"id": "T-1", "budget": {"wall_clock_minutes": 1, "tokens": 10},
               "execution": original}
        orch.attach_remaining_budget(cur, job)
        self.assertIn("budget_remaining", job["execution"])
        self.assertNotIn("budget_remaining", original)   # copy, not alias


class _RecordingPool:
    def __init__(self):
        self.submitted = []
        self._status = "absent"

    def status(self, key):
        return self._status

    def submit(self, key, fn, *args):
        self.submitted.append((key, args))
        self._status = "running"


class PumpPrepare(unittest.TestCase):
    def test_prepare_runs_once_on_the_pool_copy(self):
        t = {"id": "T-1", "execution": {"attempt": 2}}
        pool = _RecordingPool()
        prepare = mock.Mock(side_effect=lambda jt: jt.__setitem__("prepared", True))
        with mock.patch.object(orch, "POOL", pool):
            self.assertEqual(orch._pump(t, "build", lambda x: x, prepare=prepare),
                             ("running", None))
            orch._pump(t, "build", lambda x: x, prepare=prepare)  # already submitted
        prepare.assert_called_once()
        (key, args), = pool.submitted
        self.assertEqual(key, ("T-1", 2, "build"))
        self.assertTrue(args[0]["prepared"])
        self.assertNotIn("prepared", t)                  # the DB row copy is intact


class OpenAiLoopBudget(unittest.TestCase):
    def test_exhausted_token_budget_stops_before_any_model_call(self):
        with mock.patch.object(runners, "_chat") as chat:
            res = runners._openai_agent("go", ".", "gpt-x", read_only=True,
                                        max_turns=3, budget={"tokens": 0})
        chat.assert_not_called()
        self.assertIn("token budget", res["text"])
        self.assertEqual(res["usd"], 0.0)

    def test_without_budget_the_loop_runs(self):
        reply = {"choices": [{"message": {"content": "done", "tool_calls": []}}],
                 "usage": {"total_tokens": 7}}
        with mock.patch.object(runners, "_chat", return_value=reply):
            res = runners._openai_agent("go", ".", "gpt-x", read_only=True, max_turns=3)
        self.assertEqual(res["text"], "done")
        self.assertEqual(res["tokens"], 7)


if __name__ == "__main__":
    unittest.main()
