"""Create the independent demo Git repositories omitted from the parent history."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FIXTURES = {
    "toyrepo": {
        "calc.py": '''"""Tiny calculator fixture for live agent runs."""

def add(a, b):
    return a + b

def divide(a, b):
    if b == 0:
        raise ZeroDivisionError("cannot divide by zero")
    return a / b

def percent_change(old, new):
    """Return percentage change from old to new."""
    raise NotImplementedError("TCK-101")
''',
        "test_calc.py": '''import unittest
import calc

class TestCalc(unittest.TestCase):
    def test_add(self): self.assertEqual(calc.add(2, 3), 5)
    def test_divide(self): self.assertEqual(calc.divide(6, 3), 2)
    def test_increase(self): self.assertEqual(calc.percent_change(100, 150), 50.0)
    def test_decrease(self): self.assertEqual(calc.percent_change(200, 150), -25.0)
    def test_zero_rejected(self):
        with self.assertRaises(ValueError): calc.percent_change(0, 10)
''',
    },
    "openai_demo_repo": {
        "mathx.py": '''"""Fixture for the OpenAI-compatible agent demo."""

def add_one(n):
    raise NotImplementedError("OPENAI-1")
''',
        "test_mathx.py": '''import unittest
import mathx

class TestAddOne(unittest.TestCase):
    def test_positive(self): self.assertEqual(mathx.add_one(4), 5)
    def test_negative(self): self.assertEqual(mathx.add_one(-1), 0)
''',
    },
    "webproject": {
        "test_landing.py": '''import os
import unittest
from html.parser import HTMLParser

class Page(HTMLParser):
    def __init__(self):
        super().__init__(); self.tags=[]; self.text=[]
    def handle_starttag(self, tag, attrs): self.tags.append((tag, dict(attrs)))
    def handle_data(self, data):
        if data.strip(): self.text.append(data.strip().lower())

class TestLanding(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = open("index.html", encoding="utf-8").read(); cls.p = Page(); cls.p.feed(cls.raw)
    def test_document(self):
        self.assertTrue(self.raw.lstrip().lower().startswith("<!doctype html"))
        self.assertIn("h1", [t for t, _ in self.p.tags])
        self.assertIn("footer", [t for t, _ in self.p.tags])
    def test_call_to_action(self):
        self.assertTrue(any("start" in text or "try" in text for text in self.p.text))
    def test_styles(self):
        self.assertTrue(os.path.exists("style.css")); self.assertGreater(os.path.getsize("style.css"), 300)
''',
    },
}


def git(repo: Path, *args: str) -> None:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo}: {result.stderr.strip()}")


def create(name: str, files: dict[str, str]) -> bool:
    repo = ROOT / name
    if (repo / ".git").exists():
        return False
    repo.mkdir(parents=True, exist_ok=True)
    if any(repo.iterdir()):
        raise RuntimeError(f"refusing to initialize non-empty fixture folder: {repo}")
    for relative, content in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "agent-tracker")
    git(repo, "config", "user.email", "tracker@local")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "fixture baseline")
    git(repo, "tag", "baseline")
    return True


def main() -> None:
    created = [name for name, files in FIXTURES.items() if create(name, files)]
    print("fixture repos ready" + (f": {', '.join(created)}" if created else " (already present)"))


if __name__ == "__main__":
    main()
