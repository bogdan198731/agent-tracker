"""The run-the-app gate: a green test suite is not proof that the app starts.

Pokemon7 passed test, build and review while showing a black screen; pokemon3's CLI
passed while exiting silently on Windows. This gate starts the built app itself."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import projects, sandbox, smoke
from tests.test_commands import _alive


def write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class WhatToRun(unittest.TestCase):
    def test_a_built_page_is_found_where_builds_put_it(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertIsNone(smoke.built_page(root, {}, {}))
            angular = write(root, "dist/office/browser/index.html", "<h1>x</h1>")
            self.assertEqual(smoke.built_page(root, {}, {}), angular)
            vite = write(root, "dist/index.html", "<h1>x</h1>")
            self.assertEqual(smoke.built_page(root, {}, {}), vite)
            custom = write(root, "site/index.html", "<h1>x</h1>")
            self.assertEqual(smoke.built_page(root, {"dirs": ["site"]}, {}), custom)
            self.assertEqual(smoke.built_page(root, {}, {"main": "site/index.html"}), custom)

    def test_declared_entries_come_before_a_bare_main(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            write(root, "dist/cli.js", "")
            write(root, "dist/index.js", "")
            package = {"main": "dist/index.js", "scripts": {"dev": "node dist/cli.js"}}
            # --silent keeps npm's banner from passing for the app's own output
            self.assertEqual(smoke.entry_command(root, {}, package),
                             (["npm", "run", "--silent", "dev"], True))
            package["scripts"]["start"] = "node dist/cli.js"
            self.assertEqual(smoke.entry_command(root, {}, package)[0],
                             ["npm", "run", "--silent", "start"])
            self.assertEqual(smoke.entry_command(root, {}, {"bin": {"game": "dist/cli.js"}}),
                             (["node", "dist/cli.js"], True))
            # a bare main may be a library index: it only has to not crash
            self.assertEqual(smoke.entry_command(root, {}, {"main": "dist/index.js"}),
                             (["node", "dist/index.js"], False))

    def test_a_project_with_nothing_to_start_passes_with_a_note(self):
        with tempfile.TemporaryDirectory() as d:
            write(Path(d), "package.json", json.dumps({"scripts": {"test": "node test.js"}}))
            ok, report = smoke.run(smoke.item(), d)
        self.assertTrue(ok)
        self.assertIn("skipped", report)


class Processes(unittest.TestCase):
    def run_code(self, folder, code, startup=15):
        spec = smoke.item(target="process", command=[sys.executable, "-c", code],
                          startup_seconds=startup)
        return smoke.run(spec, folder)

    def test_an_app_that_prints_and_exits_cleanly_passes(self):
        with tempfile.TemporaryDirectory() as d:
            ok, report = self.run_code(d, "print('Office map ready')")
        self.assertTrue(ok, report)
        self.assertIn("Office map ready", report)

    def test_a_declared_entry_that_exits_silently_did_not_start(self):
        # pokemon3: node dist/cli.js exited 0 without printing anything on Windows
        with tempfile.TemporaryDirectory() as d:
            ok, report = self.run_code(d, "pass")
        self.assertFalse(ok)
        self.assertIn("did not start", report)

    def test_a_crash_fails_with_its_exit_code_and_output(self):
        with tempfile.TemporaryDirectory() as d:
            ok, report = self.run_code(d, "import sys; print('cannot find module'); sys.exit(3)")
        self.assertFalse(ok)
        self.assertIn("exited with code 3", report)
        self.assertIn("cannot find module", report)

    def test_a_server_that_answers_on_port_passes(self):
        server = ("import http.server, os; http.server.ThreadingHTTPServer(('127.0.0.1', "
                  "int(os.environ['PORT'])), http.server.SimpleHTTPRequestHandler).serve_forever()")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            ok, report = self.run_code(d, server)
        self.assertTrue(ok, report)
        self.assertIn("answered HTTP 200", report)

    def test_a_long_running_app_passes_and_is_stopped_afterwards(self):
        code = ("import os, pathlib, time; pathlib.Path('pid.txt').write_text(str(os.getpid())); "
                "print('waiting for players', flush=True); time.sleep(120)")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            ok, report = self.run_code(d, code, startup=3)
            pid = int((Path(d) / "pid.txt").read_text())
        self.assertTrue(ok, report)
        self.assertIn("kept running", report)
        self.assertFalse(_alive(pid))


class Pages(unittest.TestCase):
    def test_page_problems_come_from_devtools_events(self):
        events = [
            ("Network.requestWillBeSent", {"requestId": "1", "request": {"url": "http://x/assets/map.json"}}),
            ("Network.loadingFailed", {"requestId": "1", "errorText": "net::ERR_FAILED"}),
            ("Network.responseReceived", {"response": {"status": 404, "url": "http://x/app.js"}}),
            ("Network.responseReceived", {"response": {"status": 404, "url": "http://x/favicon.ico"}}),
            ("Network.requestWillBeSent", {"requestId": "2", "request": {"url": "http://x/slow.js"}}),
            ("Network.loadingFailed", {"requestId": "2", "errorText": "net::ERR_ABORTED", "canceled": True}),
            ("Runtime.exceptionThrown", {"exceptionDetails": {
                "url": "http://x/index.html", "lineNumber": 41, "exception": {
                    "description": "TypeError: Cannot read properties of undefined (reading '2')\n    at AssignTileProperties"}}}),
            ("Runtime.consoleAPICalled", {"type": "error", "args": [{"value": "Failed to load game"}]}),
            ("Log.entryAdded", {"entry": {"level": "error", "source": "network", "text": "404", "url": "http://x/app.js"}}),
        ]
        self.assertEqual(smoke.page_problems(events), [
            "request failed: net::ERR_FAILED http://x/assets/map.json",
            "request failed: HTTP 404 http://x/app.js",
            "uncaught exception: TypeError: Cannot read properties of undefined (reading '2') (http://x/index.html:42)",
            "console error: Failed to load game",
        ])

    @unittest.skipUnless(smoke.find_browser(), "no Chrome, Edge or Chromium installed")
    def test_a_real_headless_browser_tells_working_pages_from_broken_ones(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            root = Path(d)
            good = write(root, "good/index.html", "<!doctype html><h1>Office floor</h1>")
            throws = write(root, "throws/index.html",
                           "<!doctype html><h1>Game</h1><script>const map = undefined; map.layers;</script>")
            missing = write(root, "missing/index.html",
                            "<!doctype html><h1>Game</h1><script src='assets/app.js'></script>")
            ok, report = smoke.check_page(good, timeout=60)
            self.assertTrue(ok, report)
            ok, report = smoke.check_page(throws, timeout=60)
            self.assertFalse(ok)
            self.assertIn("uncaught exception: TypeError", report)
            ok, report = smoke.check_page(missing, timeout=60)
            self.assertFalse(ok)
            self.assertIn("HTTP 404", report)


class Profiles(unittest.TestCase):
    def test_javascript_projects_run_the_app_after_their_checks(self):
        with tempfile.TemporaryDirectory() as d:
            write(Path(d), "package.json", json.dumps({"scripts": {"test": "vitest run", "build": "vite build"}}))
            profile = projects.detect(d)
            kinds = [item.get("run") or item["kind"] for item in profile.acceptance()]
        self.assertEqual([x["run"] for x in profile.checks], ["npm run test", "npm run build"])
        self.assertEqual(kinds[-2:], [smoke.item()["run"], "review"])
        self.assertIn("Run check:", profile.facts())

    def test_new_web_projects_get_the_gate_and_other_stacks_do_not(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNotNone(projects.detect(d, "node").smoke)
            self.assertIsNotNone(projects.detect(d, "angular").smoke)
            self.assertIsNone(projects.detect(d, "python").smoke)

    def test_operator_config_opts_in_explicitly(self):
        with tempfile.TemporaryDirectory() as d:
            config = Path(d) / projects.CONFIG_NAME

            def detect(smoke_value):
                body = {"checks": [["dotnet", "test"]]}
                if smoke_value is not ...:
                    body["smoke"] = smoke_value
                config.write_text(json.dumps(body), encoding="utf-8")
                return projects.detect(d).smoke

            self.assertIsNone(detect(...))
            self.assertIsNone(detect(False))
            self.assertEqual(detect(True)["target"], "auto")
            pinned = detect({"target": "process", "command": ["dotnet", "run"], "timeout": 60})
            self.assertEqual((pinned["target"], pinned["command"], pinned["timeout"]),
                             ("process", ["dotnet", "run"], 60))
            for bad in ({"target": "desktop"}, {"command": "dotnet run"}, {"dirs": ["../out"]}, "yes"):
                with self.assertRaises(ValueError):
                    detect(bad)


class Gate(unittest.TestCase):
    def test_a_failed_run_check_fails_acceptance_with_its_report(self):
        ticket = {"id": "SMOKE-1", "spec": {}, "acceptance": [smoke.item()]}
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(smoke, "run", return_value=(False, "uncaught exception: boom")) as run:
                green, failures = sandbox.run_acceptance(ticket, Path(d))
            run.assert_called_once()
            self.assertFalse(green)
            self.assertIn("$ start the built app", failures[0])
            self.assertIn("uncaught exception: boom", failures[0])
            with mock.patch.object(smoke, "run", return_value=(True, "loaded")):
                self.assertEqual(sandbox.run_acceptance(ticket, Path(d)), (True, []))


if __name__ == "__main__":
    unittest.main()
