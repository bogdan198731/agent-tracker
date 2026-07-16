"""Real agent invocation via the Claude Code CLI (`claude -p`, headless mode).

Uses the locally authenticated Claude Code install — no API key handling here.
Each call returns the result text plus what the budget guard needs (cost, turns).
The CLI is the same engine the Agent SDK drives; swap this module for the SDK
(see workers.spawn_real_builder) when you want streaming or in-process hooks.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time

BUILDER_TOOLS = "Read,Edit,Write,Glob,Grep,Bash(python -m unittest*)"
REVIEWER_TOOLS = "Read,Glob,Grep"  # adversarial reviewer: look, don't touch


def _claude_argv() -> list[str]:
    exe = shutil.which("claude")
    if exe is None:
        raise RuntimeError("claude CLI not found on PATH")
    # npm installs shims; subprocess can exec .exe directly but .cmd/.ps1
    # need a shell host. Prefer the .cmd next to a .ps1 shim.
    if exe.lower().endswith(".ps1"):
        cmd = exe[:-4] + ".cmd"
        if os.path.exists(cmd):
            exe = cmd
    if exe.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe]
    return [exe]


def run_claude(prompt: str, cwd: str, allowed_tools: str,
               model: str | None = None, max_turns: int = 25,
               timeout: int = 600) -> dict:
    argv = _claude_argv() + [
        "-p",
        "--output-format", "json",
        "--permission-mode", "acceptEdits",
        "--max-turns", str(max_turns),
        "--allowedTools", allowed_tools,
    ]
    if model:
        argv += ["--model", model]
    started = time.monotonic()
    proc = subprocess.run(
        argv, input=prompt, cwd=cwd, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )
    if not proc.stdout.strip():
        raise RuntimeError(f"claude produced no output (exit {proc.returncode}): "
                           f"{proc.stderr.strip()[:500]}")
    data = json.loads(proc.stdout)
    if proc.returncode != 0 or data.get("is_error"):
        raise RuntimeError(f"claude failed (exit {proc.returncode}): "
                           f"{(data.get('result') or proc.stderr).strip()[:500]}")
    usage = data.get("usage") or {}
    return {
        "text": data.get("result", "") or "",
        "usd": float(data.get("total_cost_usd") or 0.0),
        "tokens": int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0),
        "turns": data.get("num_turns", 0),
        "is_error": False,
        "seconds": time.monotonic() - started,
    }


def builder_prompt(ticket: dict) -> str:
    """The ticket, rendered as the builder's whole world (provider-agnostic)."""
    from . import context, sandbox, workers  # render_prompt: the ticket IS the prompt

    prompt = workers.render_prompt(ticket) + (
        "\n\n## Harness rules\n"
        "- You are in this ticket's sandbox worktree; work only here.\n"
        "- Make the acceptance checks pass. Do not commit — the harness commits.\n"
        "- Do not touch anything listed under non-goals.\n"
        "- Never edit CONTEXT.md — the fleet maintains it.\n"
        "- Stay inside this ticket's file footprint (the `files` list). Shared files "
        "(entry points, wiring, configs) belong to the ticket that lists them — other "
        "tickets merge in parallel, and out-of-footprint edits cause merge conflicts.\n"
    )
    ctx = context.for_prompt(sandbox.repo_for(ticket))
    if ctx:  # the project's living memory: decisions, module map, known issues
        prompt += "\n## Project context (CONTEXT.md, maintained by the fleet)\n" + ctx + "\n"
    feedback = ticket["execution"].get("feedback", [])
    if feedback:
        prompt += "\n## Feedback from previous attempt (fix this)\n" + feedback[-1]
    return prompt


def reviewer_prompt(ticket: dict, diff: str) -> str:
    spec = ticket["spec"]
    no_change = not diff.strip() or "no textual changes detected" in diff.lower()
    return (
        "You are the review gate in an agent-run issue tracker. A different agent "
        "wrote the diff below. The deterministic CI gate has ALREADY run the "
        "acceptance checks and they PASS. Your job is only what CI cannot see: "
        "logic errors against the goal, constraint violations, non-goal violations, "
        "security defects. You are scored on calibration: a confirmed real defect "
        "raises your reputation; requesting changes for style, taste, docstrings, "
        "robustness beyond the spec, or optional improvements LOWERS it. If the "
        "diff satisfies the goal within its constraints, approve.\n\n"
        "## Required review procedure\n"
        "- The diff is only an incremental change locator, not the whole application.\n"
        "- Before reporting a missing behavior, use your read-only tools to search the "
        "CURRENT working tree, including inherited files, global styles, configuration, "
        "and existing components. Never infer absence merely because code is absent from "
        "the diff.\n"
        "- A blocking finding must be verified in the current working tree. Do not block "
        "on speculative language such as 'likely', 'if', or 'not shown'.\n"
        "- For every blocking finding, include a separate line in exactly this form: "
        "EVIDENCE: relative/path:line - concrete current-state defect. Use repository-"
        "relative paths and a real line number. Findings without this evidence are "
        "non-blocking.\n\n"
        + ("This attempt has no diff. Inspect the current repository state and the "
           "passing acceptance results to decide whether the requested outcome already "
           "exists. Approve when it does; request changes only when the goal is still unmet.\n\n"
           if no_change else "")
        + f"## Ticket {ticket['id']}: {ticket['title']}\n"
        f"Goal: {spec.get('goal', '')}\n"
        f"Constraints: {spec.get('constraints', [])}\n"
        f"Non-goals: {spec.get('non_goals', [])}\n\n"
        f"## Diff under review\n```diff\n{diff}\n```\n\n"
        "Reply with your findings and any EVIDENCE lines, then a final line that is "
        "EXACTLY either\n"
        "VERDICT: approve\nor\nVERDICT: changes"
    )


def parse_verdict(text: str) -> str:
    """Accept only concrete review rejections.

    Deterministic checks have already passed at this gate, so an unsubstantiated or
    malformed model response must not consume every retry and wedge the fleet.  A
    rejection is blocking only when it follows the evidence contract in the prompt.
    """
    verdicts = re.findall(r"(?im)^VERDICT:\s*(approve|changes)\s*$", text)
    if not verdicts or verdicts[-1].lower() == "approve":
        return "approve"
    evidence = re.search(
        r"(?im)^EVIDENCE:\s+(?![A-Za-z]:[\\/])[^\r\n:]+(?:[\\/][^\r\n:]+)*:\d+\s+-\s+\S",
        text,
    )
    return "changes" if evidence else "approve"


def run_builder(ticket: dict, worktree: str, model: str | None = None) -> dict:
    return run_claude(
        builder_prompt(ticket), cwd=worktree, allowed_tools=BUILDER_TOOLS,
        model=model or os.environ.get("AGENT_TRACKER_BUILDER_MODEL"),
    )


def run_reviewer(ticket: dict, worktree: str, diff: str, model: str | None = None) -> dict:
    """Cross-examination of the diff. Returns {'verdict': 'approve'|'changes', ...}."""
    result = run_claude(
        reviewer_prompt(ticket, diff), cwd=worktree, allowed_tools=REVIEWER_TOOLS,
        model=model or os.environ.get("AGENT_TRACKER_REVIEWER_MODEL"),
        max_turns=15,
    )
    return {**result, "verdict": parse_verdict(result["text"]), "notes": result["text"]}
