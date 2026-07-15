"""Codex CLI runner — OpenAI's coding agent as a third provider lane.

Mirrors the Claude CLI lane (agents_live): headless `codex exec` in the ticket's
worktree, billed to the machine's ChatGPT login — no API key anywhere. Codex
brings its own sandbox: the builder runs `workspace-write` (scoped to the
worktree), the reviewer/planner run `read-only`.

Model strings: `codex` uses the CLI's default model; `codex/<name>` passes
`<name>` to `-m` (e.g. `codex/gpt-5.3-codex`). Output is captured at exit (no
mid-run streaming, same as the Claude lane); the final message comes from
`--output-last-message`, token usage is scraped best-effort from the JSONL
events, and usd is 0 — subscription usage has no per-call invoice, so budget
enforcement binds on tokens and wall-clock for this lane.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

# The desktop app embeds the CLI here; a PATH install (npm) wins if present,
# and AGENT_TRACKER_CODEX_EXE overrides everything.
_SANDBOX_BIN = Path.home() / ".codex" / ".sandbox-bin" / "codex.exe"


def codex_exe() -> str:
    override = os.environ.get("AGENT_TRACKER_CODEX_EXE")
    if override:
        return override
    exe = shutil.which("codex")
    if exe:
        if exe.lower().endswith(".ps1"):        # npm shim quirk (same as claude)
            cmd = exe[:-4] + ".cmd"
            if os.path.exists(cmd):
                exe = cmd
        return exe
    if _SANDBOX_BIN.exists():
        return str(_SANDBOX_BIN)
    raise RuntimeError("codex CLI not found: not on PATH, no AGENT_TRACKER_CODEX_EXE, "
                       f"and {_SANDBOX_BIN} is absent")


def split_model(model: str | None) -> str | None:
    """'codex' -> CLI default; 'codex/<name>' -> <name> for -m."""
    if not model or "/" not in model:
        return None
    return model.split("/", 1)[1] or None


def _tokens_from_events(stdout: str) -> int:
    """Best-effort usage scrape from the JSONL event stream (schema shifts across
    CLI versions, so grab any *_tokens counters and take the largest total seen)."""
    hits = [int(n) for n in re.findall(r'"(?:total_tokens|tokens_used|input_tokens|output_tokens)"\s*:\s*(\d+)', stdout)]
    return max(hits, default=0)


def run_codex(prompt: str, cwd: str, sandbox: str = "workspace-write",
              model: str | None = None, timeout: int = 900) -> dict:
    exe = codex_exe()
    out = Path(tempfile.mkstemp(prefix="codex_last_", suffix=".txt")[1])
    argv = [exe, "exec", "--skip-git-repo-check", "--ephemeral",
            "--color", "never", "--json",
            "-s", sandbox, "-C", str(cwd), "-o", str(out), "-"]
    m = split_model(model)
    if m:
        argv += ["-m", m]
    try:
        proc = subprocess.run(argv, input=prompt, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
        text = out.read_text(encoding="utf-8", errors="replace").strip() if out.exists() else ""
        if not text:  # fall back to the last agent message in the event stream
            msgs = re.findall(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', proc.stdout or "")
            text = bytes(msgs[-1], "utf-8").decode("unicode_escape") if msgs else ""
        if not text and proc.returncode != 0:
            raise RuntimeError(f"codex exec failed (exit {proc.returncode}): "
                               f"{(proc.stderr or proc.stdout or '').strip()[:500]}")
        return {"text": text, "usd": 0.0,  # ChatGPT-plan usage: no per-call dollars
                "tokens": _tokens_from_events(proc.stdout or ""),
                "turns": 1, "is_error": proc.returncode != 0}
    finally:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass


def run_builder(ticket: dict, worktree: str, model: str | None = None) -> dict:
    from . import agents_live
    return run_codex(agents_live.builder_prompt(ticket), worktree,
                     sandbox="workspace-write", model=model)


def run_reviewer(ticket: dict, worktree: str, diff: str, model: str | None = None) -> dict:
    from . import agents_live
    res = run_codex(agents_live.reviewer_prompt(ticket, diff), worktree,
                    sandbox="read-only", model=model)
    return {**res, "verdict": agents_live.parse_verdict(res["text"]), "notes": res["text"]}
