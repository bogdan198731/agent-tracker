"""Agent types and hooks: what a registered agent is, and what it must pass.

A type (specialty) is part of an agent's identity. It travels with the ticket at
dispatch and gives the builder working instructions for that discipline, so a UI
designer and a backend developer receive the same ticket contract but approach it
differently.

Hooks are operator-configured commands the harness runs around the agent's work.
They do not add a new execution path: each hook becomes one more deterministic
gate item on the ticket the agent builds.

  before_work  -> a setup item: runs before the agent starts and before checks
  after_build  -> a verify item: must pass after every build, like acceptance

So a failing hook behaves exactly like a failing setup step or acceptance check
(retry with the output as feedback, then recovery, then escalation). Agents can
never skip them. Hooks are stored on the agent, snapshotted into the ticket's
execution zone at dispatch, and merged into acceptance only on the copy handed to
workers, so the human-authored contract in the database is never rewritten.
"""

from __future__ import annotations

import os
import shlex
import uuid

DEFAULT_SPECIALTY = "generalist"

# key -> (label, one-line description for the admin, builder instructions)
SPECIALTIES: dict[str, tuple[str, str, str]] = {
    "generalist": (
        "Generalist", "Takes any ticket; no extra instructions.", ""),
    "ui_designer": (
        "UI designer", "Visual design, layout, accessibility and responsive behavior.",
        "You are this fleet's UI designer. Own the user-facing result: clear visual "
        "hierarchy, consistent spacing and typography, accessible contrast and focus "
        "states, keyboard access, and layouts that hold up on narrow screens. Reuse the "
        "project's existing design tokens and components before adding new ones, and keep "
        "business logic out of presentation code."),
    "frontend": (
        "Frontend developer", "Client-side behavior, state and components.",
        "You are this fleet's frontend developer. Own client-side behavior: component "
        "structure, state, data fetching, and loading, empty and error states. Follow the "
        "project's framework conventions and keep components testable."),
    "backend": (
        "Backend developer", "APIs, data models, persistence and server logic.",
        "You are this fleet's backend developer. Own server-side correctness: API "
        "contracts, data models and migrations, validation at trust boundaries, error "
        "handling, and tests for the behavior you change. Do not change user-facing "
        "presentation beyond what the goal requires."),
    "qa": (
        "QA engineer", "Tests, reproduction and regression coverage.",
        "You are this fleet's QA engineer. Own test coverage for the goal: reproduce the "
        "behavior, add focused tests for edge cases and regressions, and fix a broken test "
        "harness instead of weakening assertions."),
    "devops": (
        "DevOps engineer", "Build, CI, packaging and configuration.",
        "You are this fleet's DevOps engineer. Own build, CI, packaging and configuration: "
        "keep builds reproducible, scripts cross-platform, and secrets out of the "
        "repository."),
    "environment_operator": (
        "Environment operator", "Approved local services and runtime readiness.",
        "You are this fleet's environment operator (system administrator). Own the "
        "runtime prerequisites that dependent tickets need: local containers, databases, "
        "emulators, backend processes, preview servers, ports, and health checks. Reuse an "
        "already-running healthy service instead of starting a duplicate, and report the "
        "exact command, working directory, process or container identity, exit status, and "
        "readiness evidence. Host-side start commands must come from operator-configured "
        "Before work hooks or another explicit ticket gate; never invent a privileged "
        "command or bypass the harness. Never install software, change credentials, "
        "firewall or machine security settings, destroy containers or volumes, stop "
        "unrelated processes, or make another irreversible host change without a human "
        "gate. If the approved command lacks permission, escalate with the failed command "
        "and evidence instead of retrying it."),
    "docs": (
        "Technical writer", "Documentation that matches the code.",
        "You are this fleet's technical writer. Own documentation: accurate, task-oriented "
        "docs that match the current behavior of the code. Verify every command and path "
        "you document."),
}

SPECIALTY_ALIASES = {
    "sysadmin": "environment_operator",
    "sys_admin": "environment_operator",
    "system_administrator": "environment_operator",
}

# key -> (label, gate stage, description)
HOOK_TRIGGERS: dict[str, tuple[str, str, str]] = {
    "before_work": ("Before work", "setup",
                    "Runs before the agent starts and again before checks, like project "
                    "setup (install dependencies, generate code)."),
    "after_build": ("After each build", "verify",
                    "Must pass after every build, alongside the ticket's acceptance "
                    "checks (lint, type checks, visual or contract tests)."),
}

MAX_HOOKS_PER_AGENT = 10
DEFAULT_HOOK_TIMEOUT = 300
MAX_HOOK_TIMEOUT = 1800
_SHELL_OPERATORS = {"&&", "||", "|", ";", ">", ">>", "<", "&"}


def normalize_specialty(value: str | None) -> str:
    key = (value or DEFAULT_SPECIALTY).strip().lower().replace(" ", "_").replace("-", "_")
    key = SPECIALTY_ALIASES.get(key, key)
    if key not in SPECIALTIES:
        raise ValueError(f"unknown agent type: {value!r}; choose one of "
                         + ", ".join(SPECIALTIES))
    return key


def agent_role(key: str | None) -> str:
    """Return the roster role that controls automatic dispatch eligibility.

    Environment operators are absent from ordinary builder auctions. A human may
    pin one to an environment-preparation ticket, so registering one cannot make it
    the cheapest accidental choice for application code.
    """
    return "operator" if normalize_specialty(key) == "environment_operator" else "builder"


def specialty_label(key: str | None) -> str:
    return SPECIALTIES.get(key or DEFAULT_SPECIALTY, SPECIALTIES[DEFAULT_SPECIALTY])[0]


def specialty_instructions(key: str | None) -> str:
    """The builder prompt section for this agent's discipline ('' for generalists)."""
    return SPECIALTIES.get(key or DEFAULT_SPECIALTY, SPECIALTIES[DEFAULT_SPECIALTY])[2]


def catalog() -> dict:
    """What the admin screen offers, from the single source of truth above."""
    return {
        "specialties": [{"id": k, "label": v[0], "description": v[1]}
                        for k, v in SPECIALTIES.items()],
        "hook_triggers": [{"id": k, "label": v[0], "description": v[2]}
                          for k, v in HOOK_TRIGGERS.items()],
    }


def split_command(run: str) -> list[str]:
    """Split one command line into argv. Hooks never run through a shell."""
    windows = os.name == "nt"
    parts = shlex.split(run, posix=not windows)
    if windows:  # non-POSIX mode keeps the quotes around a quoted path; drop them
        parts = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p
                 for p in parts]
    return parts


def make_hook(when: str | None, run: str | None, timeout: object = None) -> dict:
    """Validate operator input into a stored hook. Raises ValueError on bad input."""
    when = (when or "").strip()
    if when not in HOOK_TRIGGERS:
        raise ValueError(f"unknown hook trigger: {when!r}; choose one of "
                         + ", ".join(HOOK_TRIGGERS))
    run = (run or "").strip()
    if not run:
        raise ValueError("a hook needs a command")
    try:
        argv = split_command(run)
    except ValueError as exc:
        raise ValueError(f"could not parse the command: {exc}") from exc
    if not argv:
        raise ValueError("a hook needs a command")
    if any(part in _SHELL_OPERATORS for part in argv):
        raise ValueError("hooks run without a shell, so &&, |, ; and redirects do not "
                         "work; add one hook per command")
    try:
        seconds = int(timeout) if timeout not in (None, "") else DEFAULT_HOOK_TIMEOUT
    except (TypeError, ValueError):
        raise ValueError("timeout must be a whole number of seconds") from None
    seconds = max(10, min(MAX_HOOK_TIMEOUT, seconds))
    return {"id": uuid.uuid4().hex[:8], "when": when, "run": run, "argv": argv,
            "timeout": seconds}


def route_fields(agent_row: dict) -> dict:
    """What a dispatch route copies from the agent row into the ticket's execution."""
    return {"specialty": agent_row.get("specialty") or DEFAULT_SPECIALTY,
            "hooks": list(agent_row.get("hooks") or [])}


def hook_items(hooks: list[dict] | None, agent_id: str | None) -> list[dict]:
    """The agent's hooks as ticket gate items (acceptance-shaped)."""
    items = []
    for hook in hooks or []:
        trigger = HOOK_TRIGGERS.get(hook.get("when"))
        if trigger is None or not hook.get("argv"):
            continue
        stage = trigger[1]
        items.append({"kind": "setup" if stage == "setup" else "command", "stage": stage,
                      "run": hook.get("run") or " ".join(hook["argv"]),
                      "argv": list(hook["argv"]),
                      "timeout": int(hook.get("timeout") or DEFAULT_HOOK_TIMEOUT),
                      "source": f"hook:{agent_id or 'agent'}"})
    return items


def apply_hooks(job_ticket: dict) -> dict:
    """Merge the assigned agent's hooks into the gate of a worker's ticket copy.

    Mutates and returns the given copy; the caller must pass a copy, never the row
    loaded from the database, so the stored contract stays as the human wrote it."""
    execution = job_ticket.get("execution") or {}
    extra = hook_items(execution.get("hooks"), execution.get("assignee"))
    if extra:
        job_ticket["acceptance"] = list(job_ticket.get("acceptance") or []) + extra
    return job_ticket
