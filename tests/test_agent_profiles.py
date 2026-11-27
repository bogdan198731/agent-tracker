"""Agent types and hooks.

A type shapes the builder's instructions; a hook is one more deterministic gate on
the tickets its agent builds. Hooks travel with the ticket from dispatch, merge
into the gate only on the worker's copy, and fail exactly like acceptance checks.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import agent_profiles as ap
from orchestrator import agents_live, runners, sandbox
from orchestrator import orchestrator as orch
from ui import server

PY = f'"{sys.executable}"' if " " in sys.executable else sys.executable


class Types(unittest.TestCase):
    def test_labels_normalize_to_keys(self):
        self.assertEqual(ap.normalize_specialty("UI designer"), "ui_designer")
        self.assertEqual(ap.normalize_specialty("backend"), "backend")
        self.assertEqual(ap.normalize_specialty("sys admin"), "environment_operator")
        self.assertEqual(ap.normalize_specialty("sysadmin"), "environment_operator")
        self.assertEqual(ap.normalize_specialty(None), "generalist")

    def test_environment_operators_are_pin_only(self):
        self.assertEqual(ap.agent_role("environment_operator"), "operator")
        self.assertEqual(ap.agent_role("devops"), "builder")

    def test_unknown_type_is_refused(self):
        with self.assertRaises(ValueError):
            ap.normalize_specialty("wizard")

    def test_builder_prompt_carries_the_agents_discipline(self):
        ticket = {"id": "T-1", "title": "Leaderboard", "acceptance": [],
                  "spec": {"goal": "g", "constraints": [], "non_goals": [], "files": []},
                  "execution": {"specialty": "ui_designer", "feedback": []}}
        with mock.patch("orchestrator.context.for_prompt", return_value=""):
            designer = agents_live.builder_prompt(ticket)
            ticket["execution"]["specialty"] = "generalist"
            generalist = agents_live.builder_prompt(ticket)
        self.assertIn("## Your role on this fleet", designer)
        self.assertIn("accessible contrast", designer)
        self.assertNotIn("## Your role on this fleet", generalist)

    def test_catalog_is_what_the_admin_screen_offers(self):
        catalog = ap.catalog()
        self.assertIn({"id": "backend", "label": "Backend developer",
                       "description": ap.SPECIALTIES["backend"][1]}, catalog["specialties"])
        self.assertIn({"id": "environment_operator", "label": "Environment operator",
                       "description": ap.SPECIALTIES["environment_operator"][1]},
                      catalog["specialties"])
        self.assertEqual([t["id"] for t in catalog["hook_triggers"]], ["before_work", "after_build"])

    def test_environment_operator_prompt_keeps_host_changes_gated(self):
        ticket = {"id": "OPS-1", "title": "Start project services", "acceptance": [],
                  "spec": {"goal": "start Docker services", "files": []},
                  "execution": {"specialty": "environment_operator", "feedback": []}}
        with mock.patch("orchestrator.context.for_prompt", return_value=""):
            prompt = agents_live.builder_prompt(ticket)
        self.assertIn("runtime prerequisites", prompt)
        self.assertIn("operator-configured Before work hooks", prompt)
        self.assertIn("without a human gate", prompt)


class HookValidation(unittest.TestCase):
    def test_a_command_line_becomes_argv(self):
        hook = ap.make_hook("after_build", "npm run lint -- --max-warnings 0", "120")
        self.assertEqual(hook["argv"], ["npm", "run", "lint", "--", "--max-warnings", "0"])
        self.assertEqual((hook["when"], hook["timeout"]), ("after_build", 120))

    def test_shell_operators_are_refused(self):
        for run in ("npm ci && npm test", "npm test | tee out.txt", "npm test > out.txt"):
            with self.assertRaisesRegex(ValueError, "without a shell"):
                ap.make_hook("after_build", run)

    def test_bad_input_is_refused(self):
        with self.assertRaises(ValueError):
            ap.make_hook("after_merge", "npm test")        # unknown trigger
        with self.assertRaises(ValueError):
            ap.make_hook("before_work", "   ")             # no command
        with self.assertRaises(ValueError):
            ap.make_hook("before_work", "npm ci", "soon")  # bad timeout

    def test_timeouts_are_clamped(self):
        self.assertEqual(ap.make_hook("before_work", "npm ci", 1)["timeout"], 10)
        self.assertEqual(ap.make_hook("before_work", "npm ci", 99999)["timeout"], ap.MAX_HOOK_TIMEOUT)


def ticket_with_hooks(hooks, acceptance=None):
    return {"id": "T-1", "title": "t", "spec": {"goal": "g"},
            "acceptance": list(acceptance or []),
            "execution": {"assignee": "designer-1", "hooks": hooks}}


class HooksAreGates(unittest.TestCase):
    def test_hooks_merge_into_the_workers_copy_only(self):
        stored = ticket_with_hooks([ap.make_hook("before_work", "npm ci"),
                                    ap.make_hook("after_build", "npm run lint")],
                                   acceptance=[{"kind": "command", "run": "npm test"}])
        job = ap.apply_hooks(dict(stored))
        self.assertEqual(len(stored["acceptance"]), 1, "the stored contract was rewritten")
        setup, verify = job["acceptance"][1:]
        self.assertEqual((setup["kind"], setup["stage"]), ("setup", "setup"))
        self.assertEqual((verify["kind"], verify["stage"]), ("command", "verify"))
        self.assertEqual(verify["source"], "hook:designer-1")

    def test_a_failing_after_build_hook_fails_the_gate(self):
        with tempfile.TemporaryDirectory() as d:
            hook = ap.make_hook("after_build", f'{PY} -c "import sys; sys.exit(3)"')
            job = ap.apply_hooks(ticket_with_hooks([hook]))
            green, failures = sandbox.run_acceptance(job, Path(d))
        self.assertFalse(green)
        self.assertIn("sys.exit(3)", failures[0])

    def test_a_before_work_hook_runs_as_setup(self):
        with tempfile.TemporaryDirectory() as d:
            hook = ap.make_hook("before_work", f"{PY} -c \"open('ready.txt','w').write('ok')\"")
            job = ap.apply_hooks(ticket_with_hooks([hook]))
            green, _ = sandbox.run_setup(job, Path(d))
            self.assertTrue(green)
            self.assertTrue((Path(d) / "ready.txt").exists())

    def test_agents_may_reproduce_their_after_build_hooks(self):
        job = ap.apply_hooks(ticket_with_hooks([ap.make_hook("after_build", "npm run lint")]))
        self.assertIn("Bash(npm run lint*)", agents_live.worker_tools(job))

    def test_verification_checks_include_the_agents_hooks(self):
        hook = ap.make_hook("after_build", "npm run lint")
        t = {**ticket_with_hooks([hook]), "state": "verifying", "budget": {"attempts": 3},
             "risk": {}, "links": {"blocked_by": []}}
        seen = []
        backend = SimpleNamespace(live=True, run_checks=lambda job: seen.append(job) or (True, []))
        with mock.patch.object(orch, "BACKEND", backend), \
             mock.patch.object(orch, "stop_requested", return_value=False), \
             mock.patch.object(orch, "transition"):
            orch.advance(object(), t)
        self.assertEqual(seen[0]["acceptance"][-1]["run"], "npm run lint")
        self.assertEqual(t["acceptance"], [])


class _RosterCur:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def execute(self, sql, params=None):
        self.sql.append(" ".join(sql.split()))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


DESIGNER = {"id": "designer-1", "model": "claude-sonnet-5", "specialty": "ui_designer",
            "hooks": [{"id": "h1", "when": "after_build", "run": "npm run lint", "argv": ["npm", "run", "lint"]}],
            "reputation": {"rep": 1.0, "optimism": 1.0, "true_cost": {"medium": 0.5}}}


class Dispatch(unittest.TestCase):
    def test_auction_winner_brings_its_type_and_hooks(self):
        t = {"id": "T-1", "spec": {"difficulty": "medium"}}
        routing = orch.run_auction(_RosterCur([DESIGNER]), t)
        self.assertEqual(routing["specialty"], "ui_designer")
        self.assertEqual(routing["hooks"][0]["run"], "npm run lint")

    def test_a_pinned_agent_brings_its_type_and_hooks(self):
        t = {"id": "T-1", "spec": {"agent": "designer-1"}}
        routing = orch.pinned_routing(_RosterCur([DESIGNER]), t)
        self.assertEqual((routing["assignee"], routing["specialty"]), ("designer-1", "ui_designer"))
        self.assertEqual(len(routing["hooks"]), 1)

    def test_failover_to_a_registered_agent_swaps_type_and_hooks(self):
        route = {"agent_id": "designer-1", "model": "claude-sonnet-5", "specialty": "ui_designer",
                 "hooks": DESIGNER["hooks"]}
        routed = runners._ticket_for_route({"execution": {"specialty": "backend"}}, route)
        self.assertEqual(routed["execution"]["specialty"], "ui_designer")
        result = runners._with_failover({"text": ""}, "builder", {"model": "codex"}, route,
                                        RuntimeError("429"), [], [])
        self.assertEqual(result["provider_failover"]["to"]["hooks"], DESIGNER["hooks"])

    def test_failover_to_an_unregistered_route_keeps_the_gates(self):
        route = {"agent_id": "codex-fallback", "model": "codex"}
        routed = runners._ticket_for_route({"execution": {"specialty": "backend"}}, route)
        self.assertEqual(routed["execution"]["specialty"], "backend")
        result = runners._with_failover({"text": ""}, "builder", {"model": "claude"}, route,
                                        RuntimeError("429"), [], [])
        self.assertNotIn("hooks", result["provider_failover"]["to"])


class _AgentCur:
    def __init__(self, row=None, rowcount=1):
        self.row, self.rowcount, self.calls = row, rowcount, []

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.row

    def events(self):
        return [(params[0], json.loads(params[1])) for sql, params in self.calls
                if sql.startswith("insert into events")]


def _conn(cur):
    conn = mock.MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    return conn


class AdminApi(unittest.TestCase):
    def test_registering_an_agent_records_its_type(self):
        cur = _AgentCur()
        server.create_agent(_conn(cur), {"id": "designer-1", "model": "claude-sonnet-5",
                                         "specialty": "UI designer"})
        insert = next(p for s, p in cur.calls if s.startswith("insert into agents"))
        self.assertEqual(insert[-1], "ui_designer")
        self.assertEqual(cur.events()[0][0], "agent.registered")

    def test_registering_an_environment_operator_excludes_it_from_builder_auctions(self):
        cur = _AgentCur()
        server.create_agent(_conn(cur), {"id": "environment-1", "model": "codex",
                                         "specialty": "sys admin"})
        insert = next(p for s, p in cur.calls if s.startswith("insert into agents"))
        self.assertEqual((insert[1], insert[-1]), ("operator", "environment_operator"))
        self.assertEqual(cur.events()[0][1]["role"], "operator")

    def test_an_unknown_type_is_a_bad_request(self):
        with self.assertRaises(ValueError):
            server.create_agent(_conn(_AgentCur()), {"id": "x", "model": "m", "specialty": "wizard"})

    def test_adding_a_hook_appends_and_audits(self):
        cur = _AgentCur(row={"id": "designer-1", "specialty": "ui_designer", "hooks": []})
        out = server.add_agent_hook(_conn(cur), {"agent": "designer-1", "when": "after_build",
                                                 "run": "npm run lint"})
        update = next(p for s, p in cur.calls if s.startswith("update agents set hooks"))
        self.assertEqual(json.loads(update[0])[0]["run"], "npm run lint")
        kind, payload = cur.events()[0]
        self.assertEqual((kind, payload["agent"], payload["hook"]["id"]),
                         ("agent.hook_added", "designer-1", out["hook"]["id"]))

    def test_the_hook_cap_is_enforced(self):
        full = [ap.make_hook("after_build", "npm test") for _ in range(ap.MAX_HOOKS_PER_AGENT)]
        cur = _AgentCur(row={"id": "a", "specialty": "generalist", "hooks": full})
        with self.assertRaisesRegex(ValueError, "remove one first"):
            server.add_agent_hook(_conn(cur), {"agent": "a", "when": "after_build", "run": "npm test"})

    def test_removing_a_hook_audits_what_was_removed(self):
        hook = ap.make_hook("before_work", "npm ci")
        cur = _AgentCur(row={"id": "a", "specialty": "generalist", "hooks": [hook]})
        server.delete_agent_hook(_conn(cur), "a", hook["id"])
        kind, payload = cur.events()[0]
        self.assertEqual((kind, payload["hook"]["run"]), ("agent.hook_removed", "npm ci"))
        with self.assertRaises(ValueError):
            server.delete_agent_hook(_conn(_AgentCur(row={"id": "a", "specialty": "g", "hooks": []})),
                                     "a", "nope")

    def test_type_changes_are_audited_only_when_they_change(self):
        cur = _AgentCur(row={"id": "a", "role": "builder", "specialty": "backend", "hooks": []})
        server.update_agent(_conn(cur), {"id": "a", "specialty": "backend"})
        self.assertEqual(cur.events(), [])
        server.update_agent(_conn(cur), {"id": "a", "specialty": "environment_operator"})
        self.assertEqual(cur.events()[0], ("agent.type_changed",
                                           {"agent": "a", "from": "backend",
                                            "to": "environment_operator", "role": "operator"}))
        update = next(p for s, p in cur.calls if s.startswith("update agents set role"))
        self.assertEqual(update, ("operator", "environment_operator", "a"))

    def test_unknown_agent_is_a_bad_request(self):
        with self.assertRaises(ValueError):
            server.add_agent_hook(_conn(_AgentCur(row=None)),
                                  {"agent": "ghost", "when": "after_build", "run": "npm test"})


class Schema(unittest.TestCase):
    def test_fresh_and_migrated_databases_get_the_columns(self):
        from orchestrator import migrate
        schema = (Path(__file__).resolve().parent.parent / "schema.sql").read_text(encoding="utf-8")
        for text in (schema, migrate.DDL):
            self.assertRegex(text, r"specialty\s+text not null default 'generalist'")
            self.assertRegex(text, r"hooks\s+jsonb not null default '\[\]'::jsonb")


if __name__ == "__main__":
    unittest.main()
