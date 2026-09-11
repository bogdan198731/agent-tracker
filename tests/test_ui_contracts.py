"""UI decisions remain executable contracts, including provider-free drafts."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest import mock

from orchestrator import agents_live, context, planner, rails, runners
from orchestrator import orchestrator as orch
from ui import server


CHOICE = {"q": "Which visual direction?", "a": "Guided sidebar with one primary action",
          "kind": "ui_template", "option_id": "guided"}


class TicketDecisions(unittest.TestCase):
    def create(self, **data):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"n": 9001}
        out = server.create_ticket(conn, {"title": "Portal", "goal": "Build a portal", **data})
        params = next(c.args[1] for c in cur.execute.call_args_list
                      if "insert into tickets" in c.args[0])
        ticket = {"id": out["id"], "title": params[1], "state": "draft",
                  "spec": json.loads(params[2]), "acceptance": json.loads(params[3]),
                  "budget": json.loads(params[4]), "risk": json.loads(params[5]),
                  "execution": {}, "links": {"blocked_by": []}}
        return conn, cur, out, ticket

    def assert_worker_decisions(self, ticket):
        with mock.patch.object(context, "for_prompt", return_value=""):
            prompts = [agents_live.builder_prompt(ticket),
                       agents_live.reviewer_prompt(ticket, "+portal"),
                       agents_live.recovery_prompt(ticket, "Layout check failed")]
        for prompt in prompts:
            self.assertIn("Human decisions (binding)", prompt)
            self.assertIn(CHOICE["q"], prompt)
            self.assertIn(CHOICE["a"], prompt)

    def test_saved_direct_decision_reaches_every_worker_role(self):
        _, _, _, ticket = self.create(answers=[CHOICE])
        self.assert_worker_decisions(ticket)

    def test_epic_children_keep_binding_decisions_without_project_context(self):
        tickets = planner.plan("EP-UI", "Build a portal", planner.sim_propose, answers=[CHOICE])
        for ticket in tickets:
            self.assertEqual(ticket["spec"]["decisions"], [CHOICE])
            self.assert_worker_decisions({**ticket, "execution": {}})

    def test_pending_decision_saves_but_cannot_advance_until_human_resolves_it(self):
        conn, cur, out, ticket = self.create(ui_review_pending=True)
        self.assertTrue(out["ui_review_pending"])
        self.assertTrue(any("ticket.ui_review_pending" in c.args[0]
                            for c in cur.execute.call_args_list))
        self.assertTrue(any("UI review pending" in p for p in rails.spec_lint(ticket)))
        with mock.patch.object(orch, "load_lint_rules", return_value=[]), \
             mock.patch.object(orch, "_LINT_NOTICES", set()), \
             mock.patch.object(orch, "transition") as transition:
            self.assertEqual(orch.advance(cur, ticket), 0)
            transition.assert_not_called()
            self.assertTrue(any("ticket.lint_failed" in c.args[0]
                                for c in cur.execute.call_args_list))
            cur.fetchone.return_value = ticket
            server.update_ticket(conn, {"id": ticket["id"], "ui_direction": "No visual UI changes"})
            params = next(c.args[1] for c in cur.execute.call_args_list
                          if "update tickets set spec" in c.args[0])
            ticket["spec"] = json.loads(params[0])
            self.assertNotIn("ui_review_pending", ticket["spec"])
            self.assertEqual(ticket["spec"]["decisions"][0]["a"], "No visual UI changes")
            self.assertEqual(rails.spec_lint(ticket), [])
            orch.advance(cur, ticket)
            transition.assert_called_once_with(cur, ticket["id"], "spec_lint_passed", "system:spec-lint")
        self.assertTrue(any("human.ui_template_selected" in c.args[0]
                            for c in cur.execute.call_args_list))

    def test_empty_direction_leaves_the_draft_held(self):
        conn, cur, _, ticket = self.create(ui_review_pending=True)
        cur.reset_mock()
        cur.fetchone.return_value = ticket
        out = server.update_ticket(conn, {"id": ticket["id"], "ui_direction": "  "})
        self.assertEqual(out["changed"], [])
        self.assertFalse(any("update tickets" in c.args[0] for c in cur.execute.call_args_list))
        self.assertTrue(rails.spec_lint(ticket))

    def test_manual_decision_cannot_edit_an_active_contract(self):
        conn, cur, _, ticket = self.create(ui_review_pending=True)
        cur.reset_mock()
        ticket["state"] = "in_progress"
        cur.fetchone.return_value = ticket
        with self.assertRaisesRegex(ValueError, "edits are allowed only"):
            server.update_ticket(conn, {"id": ticket["id"], "ui_direction": "Sidebar"})
        self.assertFalse(any("insert into events" in c.args[0] for c in cur.execute.call_args_list))


class PlannerCredentials(unittest.TestCase):
    def test_http_planner_credentials_follow_the_selected_provider(self):
        payload = {"choices": [{"message": {"content": "[]"}}], "usage": {"total_tokens": 2}}
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        ollama = {"agent_id": "local", "model": "ollama/test-model",
                  "endpoint": {"base": "http://ollama.internal:11434/v1"}}
        for route, failover, expected_key in (
            (ollama, False, None), (ollama, True, None),
            ({"agent_id": "api", "model": "gpt-test",
              "endpoint": {"base": "https://api.example.test/v1"}}, False, "Bearer TEST_ONLY_KEY"),
        ):
            with self.subTest(model=route["model"], failover=failover):
                routing = ({"model": "claude-test", "provider_fallbacks": [route]} if failover
                           else {"assignee": route["agent_id"], **route})
                with mock.patch.dict(os.environ, {"AGENT_TRACKER_FALLBACK_MODEL": ""}), \
                     mock.patch.object(runners, "_resolve_key", return_value="TEST_ONLY_KEY") as resolve, \
                     mock.patch.object(runners.agents_live, "run_claude", side_effect=RuntimeError("rate limit")), \
                     mock.patch.object(runners.urllib.request, "urlopen", return_value=response) as send:
                    self.assertEqual(runners.run_planner("clarifying questions", routing), "[]")
                request = send.call_args.args[0]
                self.assertEqual(request.get_header("Authorization"), expected_key)
                self.assertEqual(request.full_url, route["endpoint"]["base"] + "/chat/completions")
                self.assertEqual(json.loads(request.data)["model"], route["model"].removeprefix("ollama/"))
                if expected_key is None:
                    resolve.assert_not_called()
                else:
                    resolve.assert_called_once_with("api")


class DraftForm(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is needed for the browser JavaScript regression tests")
    def test_draft_creation_workflows(self):
        script = Path(__file__).with_name("ui_ticket_creation.cjs")
        result = subprocess.run([shutil.which("node"), "--test", str(script)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
