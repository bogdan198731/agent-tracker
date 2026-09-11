"""Dashboard rendering safety, exercised by running the real page script in Node."""

import shutil
import subprocess
import unittest
from pathlib import Path


class RenderSafety(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is needed for the browser JavaScript regression tests")
    def test_dashboard_rendering(self):
        script = Path(__file__).with_name("ui_render_safety.cjs")
        result = subprocess.run([shutil.which("node"), "--test", str(script)],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
