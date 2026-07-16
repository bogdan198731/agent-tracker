"""Provider-agnostic agent runners.

The rest of the system only needs a builder/reviewer that edits files in a
worktree and returns {text, usd, tokens}. This module picks the runner by the
assigned agent's model string:

  * `claude-*` (or unset) -> the Claude Code CLI (agents_live).
  * anything else -> an OpenAI-compatible /chat/completions endpoint with
    function calling. That one runner covers OpenAI, OpenRouter, Groq, and a
    local Ollama server — you only change AGENT_TRACKER_OPENAI_BASE / _KEY.

No SDK, no new dependency: stdlib urllib. The builder gets file-editing tools;
the reviewer is read-only. Cost is taken from the endpoint's `usage` (a local
endpoint is free); the marketplace and budget guard consume it unchanged.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

from . import agents_live
from .commands import resolve_argv

OPENAI_BASE = os.environ.get("AGENT_TRACKER_OPENAI_BASE", "https://api.openai.com/v1")
OPENAI_KEY = os.environ.get("AGENT_TRACKER_OPENAI_KEY") or os.environ.get("OPENAI_API_KEY")
# $/million tokens for non-local endpoints (local Ollama is free). Coarse on
# purpose — the budget guard binds on relative cost, not invoicing accuracy.
PRICE_PER_MTOK = float(os.environ.get("AGENT_TRACKER_OPENAI_PRICE_PER_MTOK", "2.0"))


def provider_of(model: str | None) -> str:
    if not model or model.startswith("claude"):
        return "claude"
    if model == "codex" or model.startswith("codex/"):
        return "codex"  # the Codex CLI (ChatGPT login), not the OpenAI API
    return "openai"


def key_env_for(agent_id: str) -> str:
    """The env var an agent's API key is read from (keys never touch the DB)."""
    return "AGENT_TRACKER_KEY_" + re.sub(r"[^A-Z0-9]", "_", (agent_id or "").upper())


def _resolve_key(agent_id: str | None) -> str | None:
    if agent_id:
        per = os.environ.get(key_env_for(agent_id))
        if per:
            return per
    return OPENAI_KEY  # global fallback (AGENT_TRACKER_OPENAI_KEY / OPENAI_API_KEY)


def _claude_capacity_failure(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in (
        "out of extra usage", "usage limit", "rate limit", "rate_limit",
        "overloaded", "capacity", "resets ",
    ))


def _codex_fallback_model(exc: Exception) -> str | None:
    """Select Codex only for temporary Claude capacity failures.

    Set AGENT_TRACKER_FALLBACK_MODEL to an empty string to disable, or to a
    codex/<model> value to pin a particular Codex model.
    """
    if not _claude_capacity_failure(exc):
        return None
    model = os.environ.get("AGENT_TRACKER_FALLBACK_MODEL", "codex").strip()
    return model if model and provider_of(model) == "codex" else None


def _fallback_or_raise(exc: Exception, call):
    model = _codex_fallback_model(exc)
    if model is None:
        raise exc
    try:
        return call(model)
    except Exception as fallback_exc:
        raise RuntimeError(
            f"Claude capacity failure: {exc}; Codex fallback also failed: {fallback_exc}"
        ) from fallback_exc


# --- dispatch -----------------------------------------------------------------

def _live_log(ticket: dict, role: str):
    """Path of the play-by-play log a runner streams while it works, so the UI
    can tail a build in progress (role '<role>-log' next to the final transcript).
    Claude CLI runs don't stream — their output is captured only at exit."""
    from . import sandbox
    return sandbox.transcript_path(ticket["id"], ticket["execution"].get("attempt", 1),
                                   f"{role}-log")


def run_builder(ticket: dict, worktree: str) -> dict:
    ex = ticket["execution"]
    model = ex.get("model") or os.environ.get("AGENT_TRACKER_BUILDER_MODEL")
    if provider_of(model) == "claude":
        try:
            return agents_live.run_builder(ticket, worktree, model=model)
        except Exception as exc:
            from . import codex_live
            return _fallback_or_raise(
                exc, lambda fallback: codex_live.run_builder(
                    ticket, worktree, model=fallback))
    if provider_of(model) == "codex":
        from . import codex_live
        return codex_live.run_builder(ticket, worktree, model=model)
    ep = ex.get("endpoint") or {}  # per-agent base/price carried from the auction
    return _openai_agent(agents_live.builder_prompt(ticket), worktree, model,
                         read_only=False, max_turns=25, agent_id=ex.get("assignee"),
                         base=ep.get("base"), price=ep.get("price"),
                         log=_live_log(ticket, "builder"), acceptance=ticket.get("acceptance"))


def run_planner(prompt: str) -> str:
    """Single LLM call that decomposes an epic (no tools). Claude CLI, Codex CLI,
    or OpenAI-compatible."""
    model = os.environ.get("AGENT_TRACKER_PLANNER_MODEL")
    if provider_of(model) == "claude":
        from . import sandbox
        res = agents_live.run_claude(prompt, cwd=str(sandbox.ROOT),
                                     allowed_tools="Read", model=model, max_turns=2)
        return res["text"]
    if provider_of(model) == "codex":
        from . import codex_live, sandbox
        return codex_live.run_codex(prompt, cwd=str(sandbox.ROOT),
                                    sandbox="read-only", model=model)["text"]
    data = _chat(model, [{"role": "system", "content": "Respond only with the requested JSON."},
                         {"role": "user", "content": prompt}], [], OPENAI_BASE, _resolve_key("planner"))
    return data["choices"][0]["message"].get("content") or ""


def run_reviewer(ticket: dict, worktree: str, diff: str) -> dict:
    model = os.environ.get("AGENT_TRACKER_REVIEWER_MODEL")
    if provider_of(model) == "claude":
        try:
            return agents_live.run_reviewer(ticket, worktree, diff, model=model)
        except Exception as exc:
            from . import codex_live
            return _fallback_or_raise(
                exc, lambda fallback: codex_live.run_reviewer(
                    ticket, worktree, diff, model=fallback))
    if provider_of(model) == "codex":
        from . import codex_live
        return codex_live.run_reviewer(ticket, worktree, diff, model=model)
    res = _openai_agent(agents_live.reviewer_prompt(ticket, diff), worktree, model,
                        read_only=True, max_turns=12, agent_id="reviewer",
                        log=_live_log(ticket, "reviewer"),
                        acceptance=[item for item in ticket.get("acceptance", [])
                                    if item.get("kind") != "setup"])
    return {**res, "verdict": agents_live.parse_verdict(res["text"]), "notes": res["text"]}


def run_recovery(ticket: dict, worktree: str, issue: str) -> dict:
    ex = ticket["execution"]
    override = os.environ.get("AGENT_TRACKER_RECOVERY_MODEL")
    model = override or ex.get("model") or os.environ.get("AGENT_TRACKER_BUILDER_MODEL")
    if provider_of(model) == "claude":
        try:
            return agents_live.run_recovery(ticket, worktree, issue, model=model)
        except Exception as exc:
            from . import codex_live
            return _fallback_or_raise(
                exc, lambda fallback: codex_live.run_recovery(
                    ticket, worktree, issue, model=fallback))
    if provider_of(model) == "codex":
        from . import codex_live
        return codex_live.run_recovery(ticket, worktree, issue, model=model)
    ep = {} if override else (ex.get("endpoint") or {})
    res = _openai_agent(
        agents_live.recovery_prompt(ticket, issue), worktree, model,
        read_only=False, max_turns=20, agent_id="recovery",
        base=ep.get("base"), price=ep.get("price"), log=_live_log(ticket, "recovery"),
        acceptance=ticket.get("acceptance"),
    )
    return {**res, "action": agents_live.parse_recovery(res["text"]),
            "contract_valid": agents_live.recovery_contract_valid(res["text"]),
            "notes": res["text"]}


# --- OpenAI-compatible agentic loop -------------------------------------------

_EDIT_TOOLS = ("list_files", "read_file", "run_tests", "write_file")
_READONLY_TOOLS = ("list_files", "read_file", "run_tests")


def _tool_schema(read_only: bool) -> list[dict]:
    names = _READONLY_TOOLS if read_only else _EDIT_TOOLS
    spec = {
        "list_files": ("List the repo's files.", {}),
        "read_file": ("Read a file.", {"path": {"type": "string"}}),
        "run_tests": ("Run the acceptance test suite; returns its output.", {}),
        "write_file": ("Create or overwrite a file with full contents.",
                       {"path": {"type": "string"}, "content": {"type": "string"}}),
    }
    tools = []
    for n in names:
        desc, props = spec[n]
        tools.append({"type": "function", "function": {
            "name": n, "description": desc,
            "parameters": {"type": "object", "properties": props,
                           "required": list(props)}}})
    return tools


def _safe(worktree: Path, rel: str) -> Path:
    root = worktree.resolve()
    p = (root / rel).resolve()
    if not p.is_relative_to(root):
        raise ValueError(f"path escapes the worktree: {rel}")
    return p


def _exec_tool(name: str, args: dict, worktree: Path,
               acceptance: list[dict] | None = None) -> str:
    if name == "list_files":
        return "\n".join(sorted(
            str(p.relative_to(worktree)) for p in worktree.rglob("*")
            if p.is_file() and ".git" not in p.parts and "__pycache__" not in p.parts))
    if name == "read_file":
        try:
            return _safe(worktree, args["path"]).read_text(encoding="utf-8")
        except FileNotFoundError:
            return f"(no such file: {args['path']})"
    if name == "write_file":
        target = _safe(worktree, args["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args.get("content", ""), encoding="utf-8")
        return f"wrote {args['path']} ({len(args.get('content',''))} bytes)"
    if name == "run_tests":
        checks = [item for item in (acceptance or [])
                  if item.get("kind") in ("setup", "command", "test")
                  and (not item.get("when_present")
                       or (worktree / item["when_present"]).exists())]
        if not checks:
            checks = [{"argv": ["python", "-m", "unittest", "discover", "-q"],
                       "run": "python -m unittest discover -q", "timeout": 120}]
        output, code = [], 0
        for item in checks:
            command = item.get("argv") or item["run"]
            if item.get("argv"):
                command = resolve_argv(command, worktree)
            r = subprocess.run(command,
                               shell=not bool(item.get("argv")), cwd=worktree,
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=int(item.get("timeout") or 300))
            output.append(f"$ {item['run']}\nexit {r.returncode}\n{r.stdout}{r.stderr}")
            code = code or r.returncode
        return f"exit {code}\n" + "\n".join(output)[-4000:]
    return f"(unknown tool: {name})"


def _chat(model: str, messages: list[dict], tools: list[dict],
          base_url: str, key: str | None) -> dict:
    payload = {"model": model, "messages": messages, "temperature": 0}
    if tools:                                   # some endpoints reject an empty tools[]
        payload["tools"] = tools
    body = json.dumps(payload).encode()
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions",
                                 data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.loads(resp.read().decode())


def _append(log: Path | None, line: str) -> None:
    """Stream one play-by-play line to the live log; never let logging kill a build."""
    if log is None:
        return
    try:
        with open(log, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _brief(s: str, n: int = 200) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n] + f"… (+{len(s) - n} chars)"


def _openai_agent(prompt: str, worktree: str, model: str, read_only: bool, max_turns: int,
                  agent_id: str | None = None, base: str | None = None,
                  price: float | None = None, log: Path | None = None,
                  acceptance: list[dict] | None = None) -> dict:
    base_url = base or OPENAI_BASE          # per-agent endpoint, else the global default
    key = _resolve_key(agent_id)
    wt = Path(worktree)
    tools = _tool_schema(read_only)
    messages = [
        {"role": "system", "content":
            "You are an autonomous coding agent working in a repo. Use the tools to "
            "read and edit files and run the tests until they pass. When you are done, "
            "reply with a normal message (no tool call)."},
        {"role": "user", "content": prompt},
    ]
    if log is not None:                     # fresh log per attempt — the UI tails this
        log.write_text(f"# live · {agent_id or 'agent'} · {model}\n", encoding="utf-8")
    tokens, text, turns = 0, "", 0
    started = time.monotonic()
    for turns in range(1, max_turns + 1):
        data = _chat(model, messages, tools, base_url, key)
        tokens += int((data.get("usage") or {}).get("total_tokens") or 0)
        msg = data["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if not calls:
            text = msg.get("content") or ""
            _append(log, f"\n## result (turn {turns})\n{text}")
            break
        if msg.get("content"):
            _append(log, f"\nturn {turns}: {_brief(msg['content'])}")
        messages.append({"role": "assistant", "content": msg.get("content"),
                         "tool_calls": calls})
        for call in calls:
            fn = call["function"]
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            _append(log, f"turn {turns} → {fn['name']} {_brief(json.dumps(args), 120)}")
            result = _exec_tool(fn["name"], args, wt, acceptance)
            _append(log, f"         ← {_brief(result)}")
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                             "content": result})

    local = "localhost" in base_url or "127.0.0.1" in base_url
    ppm = PRICE_PER_MTOK if price is None else price
    usd = 0.0 if local else round(tokens / 1_000_000 * ppm, 4)
    return {"text": text, "usd": usd, "tokens": tokens, "turns": turns,
            "is_error": False, "seconds": time.monotonic() - started}
