import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.commands import resolve_argv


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
