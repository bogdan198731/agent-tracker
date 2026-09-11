"""The UI run-guard: a sim run is exclusive, but several live builds run at once.

Sim and live share the orchestrator's module-global backend, so a sim sweep can't
overlap a live build. Live builds, though, share one thread pool and are meant to run
concurrently — this pins that policy and the backend/pool swap that backs it, without
threads, a DB, or any agent call.
"""

import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator import orchestrator as orch
from ui import server


class RunGuard(unittest.TestCase):
    def setUp(self):
        self._b, self._p = orch.BACKEND, orch.POOL
        server._run_state["sim"] = False
        server._run_state["live"] = set()
        orch.BACKEND, orch.POOL = server._SIM_BACKEND, server._SIM_POOL

    def tearDown(self):
        server._run_state["sim"] = False
        server._run_state["live"] = set()
        orch.BACKEND, orch.POOL = self._b, self._p

    def test_live_builds_run_concurrently(self):
        self.assertTrue(server._start_live("A"))
        self.assertTrue(server._start_live("B"))          # second live build allowed
        self.assertEqual(server._run_state["live"], {"A", "B"})
        self.assertIs(orch.BACKEND, server._LIVE_BACKEND)  # swapped to real agents
        self.assertIs(orch.POOL, server._LIVE_POOL)        # ...and the concurrent pool

    def test_starting_the_same_ticket_twice_is_refused(self):
        self.assertTrue(server._start_live("A"))
        self.assertFalse(server._start_live("A"))          # already in flight

    def test_sim_is_blocked_while_live_runs_and_backend_restores(self):
        self.assertTrue(server._start_live("A"))
        self.assertFalse(server._start_sim())              # sim can't share the backend
        server._finish_live("A")
        self.assertEqual(server._run_state["live"], set())
        self.assertIs(orch.BACKEND, server._SIM_BACKEND)   # restored once nothing live
        self.assertIs(orch.POOL, server._SIM_POOL)

    def test_live_is_blocked_during_a_sim_run(self):
        self.assertTrue(server._start_sim())
        self.assertFalse(server._start_live("A"))
        self.assertFalse(server._start_sim())              # and no second sim run
        server._finish_sim()
        self.assertTrue(server._start_live("A"))           # free again afterwards

    def test_backend_stays_live_until_the_last_build_finishes(self):
        server._start_live("A")
        server._start_live("B")
        server._finish_live("A")
        self.assertIs(orch.BACKEND, server._LIVE_BACKEND)  # B still building
        server._finish_live("B")
        self.assertIs(orch.BACKEND, server._SIM_BACKEND)   # now restored

    def test_fleet_reserves_every_child_atomically(self):
        self.assertTrue(server._start_live_many(["E-1", "E-2", "E-3"]))
        self.assertEqual(server._run_state["live"], {"E-1", "E-2", "E-3"})
        # any overlap refuses the whole set — no partial reservation
        self.assertFalse(server._start_live_many(["E-3", "X-1"]))
        self.assertNotIn("X-1", server._run_state["live"])
        self.assertFalse(server._start_live("E-2"))        # single build of a child too

    def test_disjoint_fleets_run_side_by_side(self):
        self.assertTrue(server._start_live_many(["E-1", "E-2"]))
        self.assertTrue(server._start_live_many(["F-1", "F-2"]))  # second epic, no overlap
        server._finish_live_many(["E-1", "E-2"])
        self.assertIs(orch.BACKEND, server._LIVE_BACKEND)  # F still building
        server._finish_live_many(["F-1", "F-2"])
        self.assertIs(orch.BACKEND, server._SIM_BACKEND)

    def test_fleet_blocks_and_is_blocked_by_sim(self):
        self.assertTrue(server._start_sim())
        self.assertFalse(server._start_live_many(["E-1", "E-2"]))
        server._finish_sim()
        self.assertTrue(server._start_live_many(["E-1", "E-2"]))
        self.assertFalse(server._start_sim())


class HttpErrors(unittest.TestCase):
    @staticmethod
    def _handler(path="/api/ticket"):
        handler = object.__new__(server.Handler)
        handler.path = path
        handler.headers = {"Host": "localhost:8000"}
        handler._json = mock.Mock()
        return handler

    def test_json_forwards_the_http_status(self):
        handler = object.__new__(server.Handler)
        handler._send = mock.Mock()
        handler._json({"ok": False}, status=503)
        handler._send.assert_called_once_with(
            503, b'{"ok": false}', "application/json")

    def test_unexpected_post_failure_returns_500(self):
        handler = self._handler()
        with mock.patch.object(server.psycopg, "connect",
                               side_effect=RuntimeError("database unavailable")):
            handler.do_POST()
        handler._json.assert_called_once_with(
            {"ok": False, "error": "database unavailable"}, status=500)

    def test_invalid_post_returns_400(self):
        handler = self._handler()
        handler._body = mock.Mock(return_value={})
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        with mock.patch.object(server.psycopg, "connect", return_value=conn), \
             mock.patch.object(server, "create_ticket",
                               side_effect=ValueError("goal is required")):
            handler.do_POST()
        handler._json.assert_called_once_with(
            {"ok": False, "error": "goal is required"}, status=400)


class RecoveryBudgetPolicy(unittest.TestCase):
    def test_default_budget_covers_bounded_recovery_workflow(self):
        self.assertGreaterEqual(server.BUDGET["tokens"], 8_000_000)
        self.assertGreaterEqual(server.BUDGET["wall_clock_minutes"], 90)

    def test_human_resolve_raises_every_binding_budget_dimension(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"id": "T-1", "spec": {}, "execution": {}}
        with mock.patch.object(server.sandbox, "resumable", return_value=True):
            server.resolve(conn, "T-1")
        sql = "\n".join(str(call.args[0]) for call in cur.execute.call_args_list)
        self.assertIn('"tokens":999999999', sql)
        self.assertIn('"wall_clock_minutes":999999', sql)
        self.assertIn('"cost_usd_cap":99999', sql)
        conn.commit.assert_called_once_with()


class TicketDetailRefresh(unittest.TestCase):
    def test_poll_refresh_preserves_ticket_and_transcript_scroll(self):
        html = server.INDEX_PATH.read_text(encoding="utf-8")
        self.assertIn("const keepModalScroll = preserveScroll ? modal.scrollTop : 0", html)
        self.assertIn("modal.scrollTop = keepModalScroll", html)
        self.assertIn("scrollTop: pre ? pre.scrollTop : 0", html)
        self.assertIn("else pre.scrollTop = state.scrollTop", html)

    def test_opening_another_ticket_starts_at_the_top(self):
        html = server.INDEX_PATH.read_text(encoding="utf-8")
        self.assertIn('renderDetail(await api("/api/ticket/detail?id="+encodeURIComponent(id)), false)',
                      html)


class PlannerSelectedProject(unittest.TestCase):
    def test_planner_stack_option_is_epic_only(self):
        self.assertEqual(server._stack_choice("planner", allow_planner=True), "planner")
        with self.assertRaisesRegex(ValueError, "only when planning an epic"):
            server._stack_choice("planner")

    def test_epic_form_exposes_planner_selected_new_project(self):
        html = server.INDEX_PATH.read_text(encoding="utf-8")
        self.assertIn('<option value="planner">new project — planner decides stack</option>',
                      html)


class UiTemplateGate(unittest.TestCase):
    def test_both_prompt_forms_render_selectable_visual_examples(self):
        html = server.INDEX_PATH.read_text(encoding="utf-8")
        self.assertIn('id="ep-qs"', html)
        self.assertIn('id="nt-qs"', html)
        self.assertIn('class="ui-template-option"', html)
        self.assertIn('type="radio"', html)
        self.assertIn("ui_only:true", html)

    def test_direct_ticket_keeps_and_audits_the_human_ui_choice(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"n": 4}
        out = server.create_ticket(conn, {
            "title": "Customer portal",
            "goal": "Build the customer-facing dashboard",
            "answers": [{
                "q": "Which visual direction?",
                "a": "Guided Workspace — sidebar with one primary action",
                "kind": "ui_template",
                "option_id": "guided-workspace",
            }],
        })
        self.assertEqual(out["id"], "UI-4")
        ticket_call = next(
            call for call in cur.execute.call_args_list
            if "insert into tickets" in call.args[0])
        spec = __import__("json").loads(ticket_call.args[1][2])
        self.assertEqual(spec["decisions"][0]["option_id"], "guided-workspace")
        audit_call = next(
            call for call in cur.execute.call_args_list
            if "human.ui_template_selected" in call.args[0])
        payload = __import__("json").loads(audit_call.args[1][1])
        self.assertEqual(payload["option_id"], "guided-workspace")
        conn.commit.assert_called_once_with()


class PlannerProviderFailover(unittest.TestCase):
    def test_selected_backup_stays_active_for_later_planner_calls(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = [
            {"id": "codex", "model": "codex", "reputation": {}}]
        seen = []
        failover = {
            "role": "planner",
            "from": {"agent_id": "planner-1", "model": None, "provider": "claude"},
            "to": {"agent_id": "codex", "model": "codex", "provider": "codex",
                   "endpoint": {}},
            "reason": "session limit", "remaining": [],
        }

        def fake_run(_prompt, routing, on_failover):
            seen.append(dict(routing))
            if len(seen) == 1:
                on_failover(failover)
            return "[]"

        with mock.patch.object(server.runners, "run_planner", side_effect=fake_run):
            propose, failovers = server._planner_proposer(conn)
            propose("choose stack")
            propose("decompose")

        self.assertIsNone(seen[0]["model"])
        self.assertEqual(seen[1]["model"], "codex")
        self.assertEqual(seen[1]["assignee"], "codex")
        self.assertEqual(failovers, [failover])
        self.assertEqual(cur.execute.call_args.args[1], (["planner", "builder"],))

    def test_planner_switch_is_written_to_the_event_log(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        failover = {"role": "planner", "from": {"provider": "claude"},
                    "to": {"provider": "codex"}, "reason": "session limit"}
        server._record_planner_failovers(conn, [failover])
        sql, params = cur.execute.call_args.args
        self.assertIn("provider.failover", sql)
        self.assertIsNone(params[0])
        conn.commit.assert_not_called()  # caller owns the surrounding transaction


@unittest.skipUnless(server.os.name == "nt", "native folder dialog is Windows-only")
class PickFolder(unittest.TestCase):
    def test_selected_path_comes_back(self):
        with mock.patch.object(server.subprocess, "run",
                               return_value=SimpleNamespace(stdout="D:\\my proj\\app\n")):
            self.assertEqual(server.pick_folder()["path"], "D:\\my proj\\app")

    def test_cancel_returns_none(self):
        with mock.patch.object(server.subprocess, "run",
                               return_value=SimpleNamespace(stdout="")):
            self.assertIsNone(server.pick_folder()["path"])

    def test_one_dialog_at_a_time(self):
        self.assertTrue(server._pick_lock.acquire(blocking=False))
        try:
            out = server.pick_folder()          # second caller is refused, not queued
            self.assertIsNone(out["path"])
            self.assertIn("already open", out["note"])
        finally:
            server._pick_lock.release()


if __name__ == "__main__":
    unittest.main()
