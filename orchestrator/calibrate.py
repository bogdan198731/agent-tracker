"""Agent calibration: measure a new agent instead of trusting its paperwork.

A freshly registered agent has a hand-entered cost profile, so the auction is
guessing until reputation catches up. Calibration runs one small, fixed benchmark
build (implement clamp() against a failing test) in a scratch dir against the
agent's real endpoint, grades the result, and derives a true_cost profile from
the *measured* spend — the auction is honest from the agent's first bid.

The benchmark goes through runners.run_builder, i.e. the exact code path a real
ticket takes (Claude CLI or the OpenAI-compatible loop, per-agent endpoint and
key resolution included). Calibrating a real endpoint spends a little real money;
a local endpoint is free.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

from . import runners, sandbox
from .commands import command_env, resolve_argv

STUB = "def clamp(n, lo, hi):\n    raise NotImplementedError\n"
TEST = (
    "import unittest\nimport clamp\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_low(self):\n        self.assertEqual(clamp.clamp(-5, 0, 10), 0)\n"
    "    def test_high(self):\n        self.assertEqual(clamp.clamp(99, 0, 10), 10)\n"
    "    def test_mid(self):\n        self.assertEqual(clamp.clamp(7, 0, 10), 7)\n"
)

# relative difficulty multipliers applied to the measured easy-tier cost — a
# coarse heuristic (like PRICE_PER_MTOK); reputation refines it from real tickets
MEDIUM_X, HARD_X = 2.5, 6.0
FLOOR = 0.01  # a free local agent still bids a nominal amount so auction math stays sane


def bench_ticket(agent_id: str, model: str, base: str | None = None) -> dict:
    """The fixed benchmark, shaped exactly like a dispatched ticket (endpoint
    carried the same way the auction carries a winner's base URL)."""
    return {
        "id": f"CAL-{agent_id}", "title": "calibration benchmark: implement clamp",
        "spec": {"goal": "clamp(n, lo, hi) returns n bounded to the [lo, hi] range",
                 "files": ["clamp.py"], "difficulty": "easy",
                 "constraints": [], "non_goals": []},
        "acceptance": [{"kind": "command", "run": "python -m unittest discover -q",
                        "argv": ["python", "-m", "unittest", "discover", "-q"],
                        "expect": "exit 0"}],
        "execution": {"model": model, "attempt": 1, "assignee": agent_id,
                      "endpoint": {"base": base} if base else {}},
    }


def derive_costs(usd: float) -> dict:
    easy = round(max(float(usd), FLOOR), 4)
    return {"easy": easy, "medium": round(easy * MEDIUM_X, 4),
            "hard": round(easy * HARD_X, 4)}


def run(agent_id: str, model: str, base: str | None = None) -> dict:
    """Run the benchmark and return the measurement:
    {passed, usd, tokens, turns, seconds, true_cost}.

    The bench dir lives under our sandboxes/, NOT the system temp dir — the
    Codex CLI's Windows sandbox denies %TEMP% wholesale (can't even list it),
    which silently failed every calibration of a codex agent."""
    wt = sandbox.SANDBOXES / f"cal-{agent_id.lower()}"
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    wt.mkdir(parents=True)
    try:
        (wt / "clamp.py").write_text(STUB, encoding="utf-8")
        (wt / "test_clamp.py").write_text(TEST, encoding="utf-8")

        t0 = time.monotonic()
        res = runners.run_builder(bench_ticket(agent_id, model, base), str(wt.resolve()))
        seconds = round(time.monotonic() - t0, 2)

        graded = subprocess.run(
            resolve_argv(["python", "-m", "unittest", "discover", "-q"], wt),
            cwd=wt, capture_output=True, text=True, timeout=120,
            env=command_env())
    finally:
        shutil.rmtree(wt, ignore_errors=True)
    passed = graded.returncode == 0
    return {"passed": passed, "usd": round(float(res["usd"]), 4),
            "tokens": int(res["tokens"]), "turns": int(res.get("turns") or 0),
            "seconds": seconds, "true_cost": derive_costs(res["usd"])}
