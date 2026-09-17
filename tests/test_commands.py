import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import sandbox
from orchestrator.commands import command_env, resolve_argv, run_bounded


def _alive(pid: int) -> bool:
    if os.name == "nt":
        listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                                 capture_output=True, text=True).stdout
        return str(pid) in listing.split()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class BoundedCommands(unittest.TestCase):
    def test_checks_run_non_interactive(self):
        probe = "import os, sys; print(os.environ.get('CI'), repr(sys.stdin.read()))"
        result = run_bounded([sys.executable, "-c", probe], cwd=None, timeout=60, env=command_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["1", "''"])   # CI set, stdin closed

    def test_timeout_kills_grandchildren_that_hold_the_output_open(self):
        # npm -> node -> vitest: the grandchild keeps stdout open after its parent dies,
        # which made subprocess.run wait on Windows long past its timeout.
        grandchild = "import os, time; print(os.getpid(), flush=True); time.sleep(120)"
        parent = ("import subprocess, sys, time; "
                  f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]); time.sleep(120)")
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            run_bounded([sys.executable, "-c", parent], cwd=None, timeout=3)
        self.assertLess(time.monotonic() - started, 30)
        out = caught.exception.stdout
        pid = int((out.decode() if isinstance(out, bytes) else out).split()[0])
        deadline = time.monotonic() + 10
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(_alive(pid))

    def test_a_check_that_never_exits_fails_the_gate_instead_of_wedging_it(self):
        ticket = {"id": "WATCH-1", "spec": {}, "acceptance": [{
            "kind": "command", "stage": "verify", "run": "a test runner in watch mode",
            "argv": [sys.executable, "-c", "import time; time.sleep(120)"], "timeout": 1}]}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            green, failures = sandbox.run_acceptance(ticket, Path(d))
        self.assertFalse(green)
        self.assertIn("timed out after 1s", failures[0])
        self.assertIn("no watch mode", failures[0])


class ResolveArgv(unittest.TestCase):
    def test_resolves_windows_command_shim_without_a_shell(self):
        shim = r"C:\Program Files\nodejs\npm.CMD"
        with mock.patch("orchestrator.commands.shutil.which", return_value=shim):
            self.assertEqual(resolve_argv(["npm", "install"]), [shim, "install"])

    def test_prefers_project_local_wrapper(self):
        with tempfile.TemporaryDirectory() as td:
            wrapper = Path(td) / ("gradlew.bat" if os.name == "nt" else "gradlew")
            wrapper.write_text("wrapper", encoding="utf-8")
            with mock.patch("orchestrator.commands.shutil.which") as which:
                resolved = resolve_argv([wrapper.name, "test"], td)
            self.assertEqual(resolved, [str(wrapper.resolve()), "test"])
            which.assert_not_called()

    def test_missing_command_has_actionable_error(self):
        with mock.patch("orchestrator.commands.shutil.which", return_value=None):
            with self.assertRaisesRegex(FileNotFoundError, "missing-tool"):
                resolve_argv(["missing-tool", "test"])

    def test_packaged_runtime_is_the_python_fallback(self):
        with mock.patch("orchestrator.commands.shutil.which", return_value=None):
            self.assertEqual(resolve_argv(["python", "-V"]), [sys.executable, "-V"])


if __name__ == "__main__":
    unittest.main()
