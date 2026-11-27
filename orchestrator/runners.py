"""Provider-agnostic agent runners.

The rest of the system only needs a builder/reviewer that edits files in a
worktree and returns {text, usd, tokens}. This module picks the runner by the
assigned agent's model string:

  * `claude-*` (or unset) -> the Claude Code CLI (agents_live).
  * `ollama/<model>` -> a local Ollama OpenAI-compatible endpoint.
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
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from . import agents_live, cancellation, planner
from .commands import command_env, resolve_argv, run_bounded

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
    if model.startswith("ollama/"):
        return "ollama"
    return "openai"


def provider_key(model: str | None, endpoint: dict | None = None) -> str:
    """Quota boundary: CLI provider, or host for OpenAI-compatible endpoints."""
    lane = provider_of(model)
    if lane in ("claude", "codex"):
        return lane
    base = endpoint_base(model, (endpoint or {}).get("base"))
    host = urlparse(base).netloc.lower() or base.lower()
    return f"{lane}:{host}"


def provider_model(model: str | None) -> str | None:
    """Translate a roster model identifier to the provider's wire model."""
    if provider_of(model) == "ollama":
        from . import ollama_live
        return ollama_live.split_model(model)
    return model


def endpoint_base(model: str | None, base: str | None = None) -> str:
    """Use Ollama's local endpoint when its roster model has no explicit base."""
    if base:
        return base
    if provider_of(model) == "ollama":
        from . import ollama_live
        return ollama_live.openai_base()
    return OPENAI_BASE


def key_env_for(agent_id: str) -> str:
    """The env var an agent's API key is read from (keys never touch the DB)."""
    return "AGENT_TRACKER_KEY_" + re.sub(r"[^A-Z0-9]", "_", (agent_id or "").upper())


def _resolve_key(agent_id: str | None) -> str | None:
    if agent_id:
        per = os.environ.get(key_env_for(agent_id))
        if per:
            return per
    return OPENAI_KEY  # global fallback (AGENT_TRACKER_OPENAI_KEY / OPENAI_API_KEY)


# HTTP statuses that mean "the provider cannot take this work right now":
# 402 out of credit, 429 rate/quota limited, 503 overloaded, 529 overloaded.
_CAPACITY_STATUS = {402, 429, 503, 529}


def provider_capacity_failure(exc: BaseException) -> bool:
    """Only provider availability/quota failures authorize cross-provider routing.

    A typed HTTP error decides by status code alone — authoritative in both
    directions, so a 500 whose body happens to mention "rate limit" does not
    trigger failover. Text matching is the fallback for the CLI lanes, whose
    diagnostics arrive as strings; the markers are quota/limit phrases rather
    than loose words a build's own failure output could contain."""
    for err in (exc, exc.__cause__, exc.__context__):
        if isinstance(err, urllib.error.HTTPError):
            return err.code in _CAPACITY_STATUS
        if isinstance(err, (urllib.error.URLError, TimeoutError, ConnectionError)):
            return True
    text = str(exc).lower()
    return any(marker in text for marker in (
        "out of extra usage", "usage limit", "session limit", "rate limit",
        "rate_limit", "too many requests", "http error 429", "exit 429",
        "insufficient_quota", "resource_exhausted", "credit balance",
        "quota", "overloaded",
    ))


def provider_server_failure(exc: BaseException) -> bool:
    """The provider itself failed (HTTP 5xx: a crashed server, a model that cannot
    load). The route is unusable; that says nothing about the ticket's work."""
    for err in (exc, exc.__cause__, exc.__context__):
        if isinstance(err, urllib.error.HTTPError):
            return err.code >= 500
    return False


def _fallback_routes(ticket: dict, primary_model: str | None) -> list[dict]:
    """Roster routes attached by dispatch, plus the legacy env fallback."""
    routes = list((ticket.get("execution") or {}).get("provider_fallbacks") or [])
    # Backward-compatible default for deployments that have not registered a
    # roster yet. An explicitly empty value disables it.
    if provider_of(primary_model) == "claude":
        model = os.environ.get("AGENT_TRACKER_FALLBACK_MODEL", "codex").strip()
        if model:
            routes.append({"agent_id": "codex-fallback", "model": model})
    primary_endpoint = (ticket.get("execution") or {}).get("endpoint") or {}
    out, seen = [], {provider_key(primary_model, primary_endpoint)}
    for route in routes:
        model = (route or {}).get("model")
        provider = provider_key(model, (route or {}).get("endpoint"))
        if not model or provider in seen:
            continue
        seen.add(provider)
        out.append(dict(route))
    return out


def _ticket_for_route(ticket: dict, route: dict) -> dict:
    execution = dict(ticket.get("execution") or {})
    execution.update({"model": route.get("model"),
                      "assignee": route.get("agent_id") or route.get("assignee")})
    execution["endpoint"] = route.get("endpoint") or {}
    if "specialty" in route:  # a roster route carries its own type (the primary keeps its own)
        execution["specialty"] = route.get("specialty")
    return {**ticket, "execution": execution}


def _with_failover(result: dict, role: str, primary: dict, route: dict,
                   reason: BaseException, remaining: list[dict],
                   failed_attempts: list[dict]) -> dict:
    extra_tokens = sum(int(a.get("tokens") or 0) for a in failed_attempts)
    extra_seconds = sum(float(a.get("seconds") or 0) for a in failed_attempts)
    extra_usd = sum(float(a.get("usd") or 0) for a in failed_attempts)
    to = {"agent_id": route.get("agent_id") or route.get("assignee"),
          "model": route.get("model"),
          "provider": provider_key(route.get("model"), route.get("endpoint")),
          "endpoint": route.get("endpoint") or {}}
    if "specialty" in route:  # only a registered agent replaces the type and hook gates
        to.update(specialty=route.get("specialty"), hooks=route.get("hooks") or [])
    return {**result,
            "tokens": int(result.get("tokens") or 0) + extra_tokens,
            "seconds": float(result.get("seconds") or 0) + extra_seconds,
            "usd": float(result.get("usd") or 0) + extra_usd,
            "provider_failover": {
        "role": role,
        "from": {"agent_id": primary.get("agent_id"), "model": primary.get("model"),
                 "provider": provider_key(primary.get("model"), primary.get("endpoint"))},
        "to": to,
        "reason": str(reason)[:500],
        "failed_attempts": failed_attempts,
        "remaining": remaining,
    }}


def _capacity_failover(ticket: dict, role: str, primary: dict, invoke):
    """Run primary; on capacity only, try one active route per other provider."""
    try:
        return invoke(primary)
    except Exception as primary_exc:
        if not provider_capacity_failure(primary_exc):
            raise
        routes = _fallback_routes(ticket, primary.get("model"))
        if not routes:
            raise
        failed_attempts = [{
            "agent_id": primary.get("agent_id"), "model": primary.get("model"),
            "error": str(primary_exc)[:500],
            "tokens": int(getattr(primary_exc, "tokens", 0) or 0),
            "seconds": float(getattr(primary_exc, "seconds", 0) or 0),
            "usd": float(getattr(primary_exc, "usd", 0) or 0),
        }]
        for index, route in enumerate(routes):
            try:
                result = invoke(route)
                return _with_failover(result, role, primary, route, primary_exc,
                                      routes[index + 1:], failed_attempts)
            except Exception as fallback_exc:
                # The primary quota failure authorizes trying another provider;
                # it does not authorize hiding a real defect encountered there.
                # A backup that cannot serve at all (its own quota, a server
                # error, a model that cannot load) is skipped for the next route.
                if not (provider_capacity_failure(fallback_exc)
                        or provider_server_failure(fallback_exc)):
                    _carry_spend(fallback_exc, failed_attempts)
                    raise
                failed_attempts.append({
                    "agent_id": route.get("agent_id"), "model": route.get("model"),
                    "error": str(fallback_exc)[:500],
                    "tokens": int(getattr(fallback_exc, "tokens", 0) or 0),
                    "seconds": float(getattr(fallback_exc, "seconds", 0) or 0),
                    "usd": float(getattr(fallback_exc, "usd", 0) or 0),
                })
        # Name every provider's reason: the last one alone (say, a local model's
        # HTTP 500) hides that the primary and the other backups were out of quota.
        raise _carry_spend(RuntimeError(
            f"No provider could run the {role} step — "
            + "; ".join(f"{a['agent_id'] or a['model']} ({a['model']}): {a['error']}"
                        for a in failed_attempts)
        ), failed_attempts) from primary_exc


def _carry_spend(exc: BaseException, failed_attempts: list[dict]) -> BaseException:
    """Add what the providers that already failed spent to the error being raised,
    so the budget meters every attempt of a failed step, not only the last one."""
    for key, cast in (("tokens", int), ("seconds", float), ("usd", float)):
        total = cast(getattr(exc, key, 0) or 0) + sum(cast(a.get(key) or 0) for a in failed_attempts)
        try:
            setattr(exc, key, total)
        except AttributeError:
            pass   # an exception type that refuses attributes just goes unmetered
    return exc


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
    primary = {"agent_id": ex.get("assignee"), "model": model,
               "endpoint": ex.get("endpoint") or {}}

    def invoke(route):
        routed = _ticket_for_route(ticket, route)
        route_model = route.get("model")
        if provider_of(route_model) == "claude":
            return agents_live.run_builder(routed, worktree, model=route_model)
        if provider_of(route_model) == "codex":
            from . import codex_live
            return codex_live.run_builder(routed, worktree, model=route_model)
        ep = route.get("endpoint") or {}
        return _openai_agent(
            agents_live.builder_prompt(routed, worktree), worktree, route_model,
            read_only=False, max_turns=agents_live.worker_turns(ticket),
            agent_id=route.get("agent_id") or route.get("assignee"),
            base=ep.get("base"), price=ep.get("price"),
            log=_live_log(ticket, "builder"), acceptance=ticket.get("acceptance"),
            ticket_id=ticket["id"],
            budget=(routed.get("execution") or {}).get("budget_remaining"))

    return _capacity_failover(ticket, "builder", primary, invoke)


# The structured-output contract for a decomposition. Claude's CLI enforces it, and
# additionalProperties=False drops any field left out here, so it must list every
# field the planner prompt asks for: a missing "kind" once made every ticket a slice
# and every multi-slice plan fail the enforced shape, retry included.
PLAN_SCHEMA = {
    "type": "object", "properties": {"tickets": {
        "type": "array", "minItems": 1, "maxItems": 20,
        "items": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": list(planner.KINDS)},
            "title": {"type": "string"}, "goal": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string"}},
            "shared_files": {"type": "array", "items": {"type": "string"}},
            "difficulty": {"type": "string", "enum": sorted(planner.DIFFICULTIES)},
            "blocked_by": {"type": "array", "items": {"type": "string"}}},
            "required": ["kind", "title", "goal", "files", "shared_files",
                         "difficulty", "blocked_by"],
            "additionalProperties": False}}},
    "required": ["tickets"], "additionalProperties": False,
}


def run_planner(prompt: str, routing: dict | None = None, on_failover=None) -> str:
    """Single LLM call that decomposes an epic (no tools). Claude CLI, Codex CLI,
    or OpenAI-compatible. Capacity failures use the same cross-provider routes
    as executable agent work; the public return stays plain text for planner.py."""
    configured_model = os.environ.get("AGENT_TRACKER_PLANNER_MODEL")
    route_state = dict(routing or {})
    model = route_state.get("model") or configured_model
    primary = {"agent_id": route_state.get("assignee") or "planner-1", "model": model,
               "endpoint": route_state.get("endpoint") or {}}
    ticket = {"execution": {"assignee": primary["agent_id"], "model": model,
                            "endpoint": primary["endpoint"],
                            "provider_fallbacks": route_state.get("provider_fallbacks") or []}}

    # The Claude API rejects tool schemas whose top-level type is not "object",
    # so array payloads ride inside an envelope. planner.py deliberately parses
    # the requested array out of either provider's response.
    if "clarifying questions" in prompt:
        schema = {
            "type": "object", "properties": {"questions": {
                "type": "array", "maxItems": 8,
                "items": {"type": "object", "properties": {
                    "q": {"type": "string"}, "why": {"type": "string"},
                    "suggest": {"type": "string"},
                    "kind": {"type": "string", "enum": ["text", "ui_template"]},
                    "options": {
                        "type": "array", "maxItems": 3,
                        "items": {"type": "object", "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "description": {"type": "string"},
                            "layout": {"type": "string", "enum": [
                                "dashboard", "sidebar", "landing", "editorial",
                                "cards", "workspace",
                            ]}},
                            "required": ["id", "name", "description", "layout"],
                            "additionalProperties": False}}},
                    "required": ["q", "why", "suggest", "kind", "options"],
                    "additionalProperties": False}}},
            "required": ["questions"], "additionalProperties": False,
        }
    elif "choosing the implementation stack" in prompt:
        schema = {
            "type": "object", "properties": {
                "stack": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["stack", "reason"], "additionalProperties": False,
        }
    else:
        schema = PLAN_SCHEMA

    def invoke(route):
        from . import sandbox
        route_model = route.get("model")
        if provider_of(route_model) == "claude":
            return agents_live.run_claude(
                prompt, cwd=str(sandbox.ROOT), allowed_tools="", model=route_model,
                max_turns=3, json_schema=schema)
        if provider_of(route_model) == "codex":
            from . import codex_live
            return codex_live.run_codex(
                prompt, cwd=str(sandbox.ROOT), sandbox="read-only", model=route_model)
        ep = route.get("endpoint") or {}
        base_url = endpoint_base(route_model, ep.get("base"))
        started = time.monotonic()
        data = _chat(
            route_model,
            [{"role": "system", "content": "Respond only with the requested JSON."},
             {"role": "user", "content": prompt}],
            [], base_url, None if provider_of(route_model) == "ollama"
            else _resolve_key(route.get("agent_id") or "planner"))
        tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
        local = "localhost" in base_url or "127.0.0.1" in base_url
        ppm = PRICE_PER_MTOK if ep.get("price") is None else float(ep["price"])
        return {"text": data["choices"][0]["message"].get("content") or "",
                "tokens": tokens, "usd": 0.0 if local else round(tokens / 1_000_000 * ppm, 4),
                "seconds": time.monotonic() - started, "turns": 1}

    result = _capacity_failover(ticket, "planner", primary, invoke)
    if result.get("provider_failover") and on_failover:
        on_failover(result["provider_failover"])
    return result["text"]


def run_reviewer(ticket: dict, worktree: str, diff: str) -> dict:
    model = os.environ.get("AGENT_TRACKER_REVIEWER_MODEL")
    primary = {"agent_id": "reviewer", "model": model, "endpoint": {}}

    def invoke(route):
        route_model = route.get("model")
        if provider_of(route_model) == "claude":
            return agents_live.run_reviewer(ticket, worktree, diff, model=route_model)
        if provider_of(route_model) == "codex":
            from . import codex_live
            return codex_live.run_reviewer(ticket, worktree, diff, model=route_model)
        ep = route.get("endpoint") or {}
        res = _openai_agent(
            agents_live.reviewer_prompt(ticket, diff), worktree, route_model,
            read_only=True, max_turns=12,
            agent_id=route.get("agent_id") or "reviewer",
            base=ep.get("base"), price=ep.get("price"),
            log=_live_log(ticket, "reviewer"),
            acceptance=[item for item in ticket.get("acceptance", [])
                        if item.get("kind") != "setup"],
            ticket_id=ticket["id"],
            budget=(ticket.get("execution") or {}).get("budget_remaining"))
        return {**res, "verdict": agents_live.parse_verdict(
                    res["text"],
                    explicit_approval=agents_live.needs_explicit_approval(ticket, diff)),
                "notes": res["text"]}

    return _capacity_failover(ticket, "reviewer", primary, invoke)


def run_test_author(ticket: dict, worktree: str) -> dict:
    """The QA agent: AGENT_TRACKER_TESTER_MODEL, else a registered QA-type agent
    (attached by the orchestrator as execution.tester_route), else the ticket's model."""
    ex = ticket["execution"]
    override = os.environ.get("AGENT_TRACKER_TESTER_MODEL")
    qa = ex.get("tester_route") or {}
    if override:
        primary = {"agent_id": "qa", "model": override, "endpoint": {}}
    elif qa.get("model"):
        primary = {"agent_id": qa.get("agent_id"), "model": qa["model"],
                   "endpoint": qa.get("endpoint") or {}}
    else:
        primary = {"agent_id": ex.get("assignee"),
                   "model": ex.get("model") or os.environ.get("AGENT_TRACKER_BUILDER_MODEL"),
                   "endpoint": ex.get("endpoint") or {}}

    def invoke(route):
        routed = _ticket_for_route(ticket, route)
        route_model = route.get("model")
        if provider_of(route_model) == "claude":
            res = agents_live.run_test_author(routed, worktree, model=route_model)
        elif provider_of(route_model) == "codex":
            from . import codex_live
            res = codex_live.run_test_author(routed, worktree, model=route_model)
        else:
            ep = route.get("endpoint") or {}
            res = _openai_agent(
                agents_live.test_author_prompt(routed, worktree), worktree, route_model,
                read_only=False, max_turns=agents_live.worker_turns(ticket),
                agent_id=route.get("agent_id") or "qa",
                base=ep.get("base"), price=ep.get("price"),
                log=_live_log(ticket, "tester"), acceptance=ticket.get("acceptance"),
                ticket_id=ticket["id"],
                budget=(routed.get("execution") or {}).get("budget_remaining"))
        return {**res, "agent_id": route.get("agent_id") or route.get("assignee") or "qa",
                "model": route_model}

    return _capacity_failover(ticket, "tester", primary, invoke)


def run_recovery(ticket: dict, worktree: str, issue: str) -> dict:
    ex = ticket["execution"]
    override = os.environ.get("AGENT_TRACKER_RECOVERY_MODEL")
    model = override or ex.get("model") or os.environ.get("AGENT_TRACKER_BUILDER_MODEL")
    primary = {"agent_id": "recovery" if override else ex.get("assignee"),
               "model": model, "endpoint": {} if override else (ex.get("endpoint") or {})}

    def invoke(route):
        routed = _ticket_for_route(ticket, route)
        route_model = route.get("model")
        if provider_of(route_model) == "claude":
            return agents_live.run_recovery(routed, worktree, issue, model=route_model)
        if provider_of(route_model) == "codex":
            from . import codex_live
            return codex_live.run_recovery(routed, worktree, issue, model=route_model)
        ep = route.get("endpoint") or {}
        res = _openai_agent(
            agents_live.recovery_prompt(routed, issue), worktree, route_model,
            read_only=False, max_turns=agents_live.worker_turns(ticket),
            agent_id=route.get("agent_id") or "recovery",
            base=ep.get("base"), price=ep.get("price"),
            log=_live_log(ticket, "recovery"), acceptance=ticket.get("acceptance"),
            ticket_id=ticket["id"],
            budget=(routed.get("execution") or {}).get("budget_remaining"))
        return {**res, "action": agents_live.parse_recovery(res["text"]),
                "contract_valid": agents_live.recovery_contract_valid(res["text"]),
                "notes": res["text"]}

    return _capacity_failover(ticket, "recovery", primary, invoke)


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
            try:
                r = run_bounded(command, shell=not bool(item.get("argv")), cwd=worktree,
                                timeout=int(item.get("timeout") or 300), env=command_env())
            except subprocess.TimeoutExpired as exc:
                output.append(f"$ {item['run']}\ntimed out after {exc.timeout:g}s and was stopped: "
                              "checks must finish on their own (no watch mode, no prompts)")
                code = code or 1
                continue
            output.append(f"$ {item['run']}\nexit {r.returncode}\n{r.stdout}{r.stderr}")
            code = code or r.returncode
        return f"exit {code}\n" + "\n".join(output)[-4000:]
    return f"(unknown tool: {name})"


def _chat(model: str, messages: list[dict], tools: list[dict],
          base_url: str, key: str | None) -> dict:
    payload = {"model": provider_model(model), "messages": messages, "temperature": 0}
    if tools:                                   # some endpoints reject an empty tools[]
        payload["tools"] = tools
    body = json.dumps(payload).encode()
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions",
                                 data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        # "HTTP Error 500: Internal Server Error" alone hides the provider's own
        # explanation (a model that cannot load, an unknown model). Same status.
        detail = _http_error_detail(exc)
        if not detail:
            raise
        raise urllib.error.HTTPError(exc.url, exc.code, f"{exc.reason}: {detail}",
                                     exc.headers, None) from exc


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - a missing body just means no detail
        return ""
    try:
        error = json.loads(body).get("error")
        message = error.get("message") if isinstance(error, dict) else error
    except (ValueError, AttributeError):
        message = body
    return _brief(str(message or ""), 300)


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
                  acceptance: list[dict] | None = None,
                  ticket_id: str | None = None,
                  budget: dict | None = None) -> dict:
    base_url = endpoint_base(model, base)   # per-agent endpoint, then provider default
    key = None if provider_of(model) == "ollama" else _resolve_key(agent_id)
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
    # The loop respects the ticket's REMAINING budget (attached by the orchestrator
    # at dispatch) at every turn boundary — the budget shapes execution instead of
    # only auditing it afterwards. CLI lanes get the same via their timeouts.
    limit_tokens = (budget or {}).get("tokens")
    limit_seconds = (budget or {}).get("seconds")
    deadline = (started + max(agents_live.MIN_STEP_SECONDS, int(limit_seconds))
                if limit_seconds is not None else None)
    for turns in range(1, max_turns + 1):
        # No subprocess to kill in this lane — honor a human stop at the next
        # turn boundary instead (bounded by one model call + its tool runs).
        if cancellation.cancelled(ticket_id):
            raise cancellation.BuildCancelled(f"stopped by human after {turns - 1} turns")
        if limit_tokens is not None and tokens >= limit_tokens:
            text = text or "(stopped: the ticket's remaining token budget is exhausted)"
            _append(log, f"\n## stopped before turn {turns}: token budget exhausted")
            break
        if deadline is not None and time.monotonic() >= deadline:
            text = text or "(stopped: the ticket's remaining wall-clock budget is exhausted)"
            _append(log, f"\n## stopped before turn {turns}: wall-clock budget exhausted")
            break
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
