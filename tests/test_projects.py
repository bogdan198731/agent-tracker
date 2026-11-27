import json
import tempfile
import unittest
from pathlib import Path

from orchestrator import projects


class ProjectDetection(unittest.TestCase):
    def test_detects_astro_and_uses_npm_scripts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "package.json").write_text(json.dumps({
                "scripts": {"test": "vitest run", "build": "astro build"},
                "dependencies": {"astro": "latest"},
            }), encoding="utf-8")
            (root / "package-lock.json").write_text("{}", encoding="utf-8")
            (root / "src/pages").mkdir(parents=True)
            (root / "src/pages/index.astro").write_text("hello", encoding="utf-8")
            profile = projects.detect(root)
            self.assertEqual(profile.stack, "astro")
            self.assertEqual(profile.setup[0]["argv"][:2], ["npm", "ci"])
            self.assertEqual([x["run"] for x in profile.checks],
                             ["npm run test", "npm run build"])
            self.assertIn("src/pages/index.astro", profile.shared_files)

    def test_stack_decision_cannot_contradict_repo(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "package.json").write_text(json.dumps({
                "scripts": {"build": "astro build"},
                "dependencies": {"astro": "latest"},
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "detected as 'astro'"):
                projects.detect(root, "angular")

    def test_astro_rejects_angular_paths_and_traversal(self):
        with self.assertRaisesRegex(ValueError, "Angular path"):
            projects.validate_files(["src/app/home.component.ts"], "astro")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            projects.validate_files(["../outside.py"], "python")

    def test_explicit_config_supports_custom_stack(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / projects.CONFIG_NAME).write_text(json.dumps({
                "stack": "dotnet",
                "setup": [["dotnet", "restore"]],
                "checks": [["dotnet", "test"]],
                "shared_files": ["App.sln"],
            }), encoding="utf-8")
            profile = projects.detect(root)
            self.assertTrue(profile.configured)
            self.assertEqual(profile.checks[0]["argv"], ["dotnet", "test"])

    def test_explicit_preflight_is_a_gate_before_setup_and_checks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / projects.CONFIG_NAME).write_text(json.dumps({
                "stack": "custom",
                "preflight": [["db-ready", "--port", "25432"]],
                "setup": [["tool", "restore"]],
                "checks": [["tool", "test"]],
            }), encoding="utf-8")
            profile = projects.detect(root)
            acceptance = profile.acceptance()
            self.assertEqual(acceptance[0]["stage"], "preflight")
            self.assertEqual(acceptance[0]["argv"], ["db-ready", "--port", "25432"])
            self.assertEqual([item["stage"] for item in acceptance[:3]],
                             ["preflight", "setup", "verify"])
            self.assertIn("Preflight: db-ready --port 25432", profile.facts())

    def test_explicit_services_are_versioned_project_facts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / projects.CONFIG_NAME).write_text(json.dumps({
                "config_version": 1,
                "stack": "custom",
                "services": [{
                    "id": "database", "start": ["docker", "compose", "up", "-d"],
                    "check": {"tcp": {"host": "127.0.0.1", "port": 25432}},
                    "auto_start": True,
                }],
                "checks": [["tool", "test"]],
            }), encoding="utf-8")
            profile = projects.detect(root)
            self.assertEqual(profile.services[0].id, "database")
            self.assertIn("Services: database", profile.facts())

    def test_config_version_and_unknown_keys_fail_clearly(self):
        for patch, message in [({"config_version": 2}, "config_version"),
                               ({"previewOrigins": []}, "unrecognized key")]:
            with self.subTest(patch=patch), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                config = {"stack": "custom", "checks": [["tool", "test"]], **patch}
                (root / projects.CONFIG_NAME).write_text(json.dumps(config), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, message):
                    projects.detect(root)

    def test_unknown_project_requires_configuration(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(ValueError, projects.CONFIG_NAME):
                projects.detect(td)

    def test_empty_repo_uses_selected_new_project_stack(self):
        with tempfile.TemporaryDirectory() as td:
            profile = projects.detect(td, "astro")
            self.assertTrue(profile.is_new)
            self.assertEqual(profile.stack, "astro")
            self.assertEqual(profile.checks[0]["run"], "npm run build")
            self.assertEqual(profile.setup[0]["when_present"], "package.json")
            self.assertIn("package.json", projects.bootstrap_files(profile))

    def test_new_node_project_freezes_test_and_production_build_gates(self):
        with tempfile.TemporaryDirectory() as td:
            profile = projects.detect(td, "node")
            self.assertEqual([item["run"] for item in profile.checks],
                             ["npm run test", "npm run build"])

    def test_answer_hint_understands_common_typo(self):
        self.assertEqual(projects.hint_from_answers([{"a": "Use Anguar"}]), "angular")


if __name__ == "__main__":
    unittest.main()
