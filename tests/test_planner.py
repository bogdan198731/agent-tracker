"""The planner agent: decomposition parsing, validation, and dependency linking.

The decomposition is an LLM call, but the insertion harness is a pure function —
so these exercise it with a deterministic `propose_fn` (no model, no API key).
A live model is exercised separately against the mock endpoint in test_runners.
"""

import json
import tempfile
import unittest
from pathlib import Path

from orchestrator import planner, smoke


class ParsePlan(unittest.TestCase):
    def test_pulls_array_out_of_fenced_prose(self):
        text = 'Sure! Here is the plan:\n```json\n[{"title":"a","goal":"do a"}]\n```\nHope it helps.'
        self.assertEqual(planner.parse_plan(text), [{"title": "a", "goal": "do a"}])

    def test_rejects_no_array(self):
        with self.assertRaises(ValueError):
            planner.parse_plan("I cannot help with that.")

    def test_rejects_empty_array(self):
        with self.assertRaises(ValueError):
            planner.parse_plan("[]")


class BuildTickets(unittest.TestCase):
    def _plan(self, repo=None):
        return planner.build_tickets("EPIC-1", planner.parse_plan(planner.sim_propose("")), repo)

    def test_ids_are_stable_and_parented(self):
        t = self._plan()
        self.assertEqual([x["id"] for x in t], ["EPIC-1-1", "EPIC-1-2", "EPIC-1-3"])
        self.assertTrue(all(x["parent_id"] == "EPIC-1" for x in t))

    def test_dependencies_resolve_titles_to_ids(self):
        t = self._plan()
        add, sub, cli = t
        self.assertEqual(add["blocked_by"], [])         # independent modules
        self.assertEqual(sub["blocked_by"], [])
        self.assertEqual(cli["blocked_by"], ["EPIC-1-1", "EPIC-1-2"])  # cli waits on both

    def test_footprints_are_disjoint(self):
        foots = [set(x["spec"]["files"]) for x in self._plan()]
        for i in range(len(foots)):
            for j in range(i + 1, len(foots)):
                self.assertEqual(foots[i] & foots[j], set())  # can run in parallel

    def test_acceptance_gate_depends_on_detected_repo(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
            planned = self._plan(repo=td)
            cmd_git = planned[0]["acceptance"][0]["run"]
            self.assertEqual(cmd_git, "python -m unittest discover -q")
            self.assertEqual(planned[0]["spec"]["stack"], "python")
            self.assertIn("repo", planned[0]["spec"])
        self.assertEqual(self._plan(repo=None)[0]["acceptance"],
                         [{"kind": "review", "approver": "agent:reviewer"}])
        self.assertNotIn("repo", self._plan(repo=None)[0]["spec"])

    def test_unknown_difficulty_falls_back_to_medium(self):
        t = planner.build_tickets("E-9", [{"title": "x", "goal": "g", "difficulty": "trivial"}])
        self.assertEqual(t[0]["spec"]["difficulty"], "medium")

    def test_a_ticket_without_a_goal_is_rejected(self):
        with self.assertRaises(ValueError):
            planner.build_tickets("E-9", [{"title": "x", "goal": "  "}])

    def test_self_and_dangling_dependencies_are_dropped(self):
        proposed = [{"title": "x", "goal": "g", "blocked_by": ["x", "ghost"]}]
        self.assertEqual(planner.build_tickets("E-9", proposed)[0]["blocked_by"], [])


class Interview(unittest.TestCase):
    def test_parse_tolerates_fences_and_junk_entries(self):
        text = 'Here:\n```json\n[{"q":" Language? ","why":"w","suggest":"s"},{"nope":1},{"q":""}]\n```'
        self.assertEqual(planner.parse_questions(text),
                         [{"q": "Language?", "why": "w", "suggest": "s"}])

    def test_empty_array_is_a_valid_no_questions_answer(self):
        self.assertEqual(planner.parse_questions("[]"), [])

    def test_no_array_at_all_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "I have no questions"):
            planner.parse_questions("I have no questions.")

    def test_empty_response_error_is_diagnostic(self):
        with self.assertRaisesRegex(ValueError, "empty response"):
            planner.parse_questions("")

    def test_ui_question_keeps_two_to_three_selectable_templates(self):
        text = json.dumps([{
            "q": "Which visual direction should the dashboard use?",
            "why": "binds the layout before tickets are created",
            "suggest": "ops-console",
            "kind": "ui_template",
            "options": [
                {"id": "ops-console", "name": "Ops Console",
                 "description": "Dense metrics above a live execution table.",
                 "layout": "dashboard"},
                {"id": "guided-workspace", "name": "Guided Workspace",
                 "description": "A calm sidebar flow with one primary action.",
                 "layout": "sidebar"},
                {"id": "visual-cards", "name": "Visual Cards",
                 "description": "Large status cards optimized for quick scanning.",
                 "layout": "cards"},
            ],
        }])
        question = planner.parse_questions(text)[0]
        self.assertEqual(question["kind"], planner.UI_TEMPLATE_KIND)
        self.assertEqual(question["suggest"], "ops-console")
        self.assertEqual(len(question["options"]), 3)
        self.assertEqual(question["options"][1]["layout"], "sidebar")

    def test_malformed_ui_choice_cannot_bypass_the_human_gate(self):
        text = json.dumps([{
            "q": "Which UI?", "why": "layout", "suggest": "only",
            "kind": "ui_template",
            "options": [{"id": "only", "name": "Only",
                         "description": "There is no real choice.", "layout": "cards"}],
        }])
        with self.assertRaisesRegex(ValueError, "2 or 3 options"):
            planner.parse_questions(text)

    def test_ui_only_interview_asks_for_no_other_decisions(self):
        prompt = planner.interview_prompt("build a customer portal", 1, ui_only=True)
        self.assertIn("user-facing visual UI", prompt)
        self.assertIn("Do not ask any other questions", prompt)
        self.assertIn("exactly 2 or 3", prompt)

    def test_ui_selection_metadata_is_preserved_as_a_binding_decision(self):
        answers = planner.normalize_answers([
            {"q": "Which UI?", "a": "Ops Console — dense and live",
             "kind": "ui_template", "option_id": "Ops Console"},
            {"q": "Database?", "a": "  "},
        ])
        self.assertEqual(answers, [{
            "q": "Which UI?", "a": "Ops Console — dense and live",
            "kind": "ui_template", "option_id": "ops-console",
        }])

    def test_interview_uses_the_injected_proposer(self):
        seen = {}

        def spy(prompt):
            seen["prompt"] = prompt
            return planner.sim_interview(prompt)

        qs = planner.interview("build a todo app", spy, max_questions=3)
        self.assertIn("clarifying questions", seen["prompt"])
        self.assertIn("at most 3", seen["prompt"])
        self.assertIn("build a todo app", seen["prompt"])
        self.assertEqual(len(qs), 2)
        self.assertTrue(all(q["q"] for q in qs))

    def test_answers_become_binding_decisions_in_the_plan_prompt(self):
        answers = [{"q": "Which language?", "a": "Go 1.22"},
                   {"q": "Database?", "a": "   "}]          # blank answers are dropped
        p = planner.decomposition_prompt("build x", answers=answers)
        self.assertIn("Decisions (binding", p)
        self.assertIn("Go 1.22", p)
        self.assertNotIn("Database?", p)
        self.assertNotIn("Decisions", planner.decomposition_prompt("build x"))

    def test_plan_passes_answers_through(self):
        seen = {}

        def spy(prompt):
            seen["prompt"] = prompt
            return planner.sim_propose(prompt)

        planner.plan("EPIC-9", "build x", spy,
                     answers=[{"q": "Lang?", "a": "Rust"}])
        self.assertIn("Rust", seen["prompt"])

    def test_plan_includes_verified_project_facts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "package.json").write_text(json.dumps({
                "scripts": {"build": "astro build"},
                "dependencies": {"astro": "latest"},
            }), encoding="utf-8")
            seen = {}

            def spy(prompt):
                seen["prompt"] = prompt
                return planner.sim_propose(prompt)

            planner.plan("EPIC-10", "build x", spy, repo=td,
                         answers=[{"q": "Framework?", "a": "Astro"}])
            self.assertIn("Verified project facts", seen["prompt"])
            self.assertIn("Stack: astro", seen["prompt"])


class PlannerStackSelection(unittest.TestCase):
    def test_parses_supported_stack_from_fenced_response(self):
        self.assertEqual(
            planner.parse_stack_decision('```json\n{"stack":"node","reason":"browser game"}\n```'),
            "node",
        )

    def test_rejects_unsupported_stack(self):
        with self.assertRaisesRegex(ValueError, "unsupported project stack"):
            planner.parse_stack_decision('{"stack":"dotnet","reason":"x"}')

    def test_new_project_can_let_planner_choose_stack(self):
        with tempfile.TemporaryDirectory() as td:
            replies = iter([
                '{"stack":"node","reason":"TypeScript browser game"}',
                json.dumps([
                    {"title": "scaffold", "goal": "create the Node scaffold",
                     "files": ["package.json", "src/index.ts"], "blocked_by": []},
                    {"title": "game", "goal": "implement the game",
                     "files": ["src/game.ts"], "blocked_by": ["scaffold"]},
                ]),
            ])
            prompts = []

            def propose(prompt):
                prompts.append(prompt)
                return next(replies)

            tickets = planner.plan("AUTO-1", "build a browser Snake game", propose,
                                   repo=td, stack_hint=planner.PLANNER_STACK)
            self.assertEqual(len(prompts), 2)
            self.assertIn("choosing the implementation stack", prompts[0])
            self.assertEqual(tickets[0]["spec"]["stack"], "node")
            # tests and build, then the app itself must start (orchestrator/smoke.py)
            self.assertEqual([x["run"] for x in tickets[0]["acceptance"]
                              if x.get("stage") == "verify"],
                             ["npm run test", "npm run build", smoke.item()["run"]])
            self.assertEqual(tickets[1]["blocked_by"], ["AUTO-1-1"])

    def test_planner_selected_stack_requires_target_folder(self):
        with self.assertRaisesRegex(ValueError, "require a target folder"):
            planner.plan("AUTO-2", "build x", lambda _: '{}',
                         stack_hint=planner.PLANNER_STACK)


class PlanEndToEnd(unittest.TestCase):
    def test_plan_uses_the_injected_proposer(self):
        seen = {}

        def spy(prompt):
            seen["prompt"] = prompt
            return planner.sim_propose(prompt)

        out = planner.plan("EPIC-2", "build a calculator", spy, repo=None, max_tickets=4)
        self.assertIn("Decompose the epic", seen["prompt"])
        self.assertIn("at most 4", seen["prompt"])
        self.assertEqual(len(out), 3)
        self.assertEqual(out[-1]["blocked_by"], ["EPIC-2-1", "EPIC-2-2"])

    def test_sim_propose_is_valid_json(self):
        self.assertIsInstance(json.loads(planner.sim_propose("")), list)

    def test_new_project_gets_scaffold_dependency_wave(self):
        with tempfile.TemporaryDirectory() as td:
            proposed = [
                {"title": "scaffold", "goal": "create Astro scaffold",
                 "files": ["package.json", "astro.config.mjs"], "blocked_by": []},
                {"title": "hero", "goal": "create hero",
                 "files": ["src/components/Hero.astro"], "blocked_by": []},
            ]
            profile = planner.projects.detect(td, "astro")
            tickets = planner.build_tickets("NEW-1", proposed, td, profile)
            self.assertEqual(tickets[1]["blocked_by"], ["NEW-1-1"])
            self.assertEqual(tickets[0]["acceptance"][0]["when_present"], "package.json")

    def test_new_project_without_scaffold_ticket_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            profile = planner.projects.detect(td, "astro")
            with self.assertRaisesRegex(ValueError, "scaffold ticket"):
                planner.build_tickets("NEW-2", [
                    {"title": "hero", "goal": "create hero",
                     "files": ["src/components/Hero.astro"], "blocked_by": []},
                ], td, profile)


if __name__ == "__main__":
    unittest.main()
