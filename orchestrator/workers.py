"""Worker agents: simulated builders/reviewers, plus the real-SDK stub.

Simulation is driven by hints in the ticket itself (spec.sim.*) so scenarios
live with their data — the orchestrator stays generic.
"""

from __future__ import annotations

# Default builder models, cheapest first. Section 8.2 of the design doc routes cheap
# and escalates: a ticket gets the stronger of what its difficulty and its risk call
# for. Risk alone left every planned "hard" slice on the cheapest model, because
# planned tickets are low risk.
MODEL_TIERS = ("claude-haiku-4-5-20251001", "claude-sonnet-5", "claude-opus-5")
MODEL_BY_DIFFICULTY = {"easy": MODEL_TIERS[0], "medium": MODEL_TIERS[1], "hard": MODEL_TIERS[2]}
MODEL_BY_RISK = {"low": MODEL_TIERS[0], "medium": MODEL_TIERS[1], "high": MODEL_TIERS[2]}


def builder_model(ticket: dict) -> str:
    difficulty = MODEL_BY_DIFFICULTY.get((ticket.get("spec") or {}).get("difficulty"), MODEL_TIERS[1])
    risk = MODEL_BY_RISK.get((ticket.get("risk") or {}).get("level"), MODEL_TIERS[0])
    return max(difficulty, risk, key=MODEL_TIERS.index)


def choose_builder(ticket: dict) -> dict:
    """Dispatcher's routing decision — becomes the execution zone payload."""
    return {
        "assignee": "builder-1",
        "model": builder_model(ticket),
        "branch": f"tickets/{ticket['id'].lower()}",
        "sandbox": f"worktree://{ticket['id'].lower()}",
    }


def build(ticket: dict) -> dict:
    """Simulated builder run. Returns what the orchestrator needs to know.

    spec.sim.budget_blowup = true makes the first attempt burn the whole
    token budget without producing a diff (the looping-agent failure mode).
    """
    sim = ticket["spec"].get("sim", {})
    attempt = ticket["execution"].get("attempt", 1)
    if sim.get("budget_blowup") and attempt == 1:
        return {"outcome": "budget_blowup", "tokens": 10_000_000, "usd": 99.0}
    # Under marketplace dispatch the auction records the winner's real cost so the
    # budget meter reflects who actually did the work; otherwise honor a per-ticket
    # sim.build_cost hint, else a flat sim cost.
    default_cost = sim.get("build_cost", 2.5)
    usd = ticket["execution"].get("sim_actual", default_cost)
    return {"outcome": "diff_ready", "tokens": 400_000, "usd": usd}


def review(ticket: dict) -> str:
    """Simulated reviewer verdict: 'approve' | 'changes' | 'flag'.

    spec.sim.review_rejections = N means the first N reviews request changes.
    """
    sim = ticket["spec"].get("sim", {})
    rounds_done = ticket["execution"].get("review_rounds", 0)
    if rounds_done < sim.get("review_rejections", 0):
        return "changes"
    return "approve"


def spawn_real_builder(ticket: dict, sandbox_path: str) -> None:
    """Where the Claude Agent SDK call goes when you graduate from simulation.

    A WORKING implementation exists in agents_live.py + live.py, driving the
    Claude Code CLI headlessly (same engine, uses your local login). The SDK
    variant below buys streaming and in-process hooks (pip install claude-agent-sdk):

        from claude_agent_sdk import query, ClaudeAgentOptions

        options = ClaudeAgentOptions(
            cwd=sandbox_path,                  # the ticket's git worktree
            model=ticket["execution"]["model"],
            permission_mode="acceptEdits",     # edits yes, arbitrary bash no
            max_turns=40,                      # crude budget rail at SDK level
        )
        async for message in query(prompt=render_prompt(ticket), options=options):
            meter_tokens(ticket, message)      # feeds record_spend() in the DB

    The prompt carries the product identity plus spec + acceptance + review_notes —
    the ticket remains the work contract (design doc, principle 2). The builder's
    exit does not transition the ticket; it merely *requests* verification.
    """
    raise NotImplementedError("simulation only — see docstring for the real wiring")


def render_decisions(spec: dict) -> str:
    """Human decisions are binding contract terms for every worker role."""
    decisions = spec.get("decisions") or []
    if not decisions:
        return ""
    return "## Human decisions (binding)\n" + "\n".join(
        f"- {d['q']}: {d['a']}" for d in decisions)


def _acceptance_line(item) -> str:
    """One acceptance item as a command a worker can read (not a raw dict)."""
    if not isinstance(item, dict):
        return str(item)
    if item.get("kind") == "review":
        return f"review by {item.get('approver', 'reviewer')}"
    return item.get("run") or str(item)


def render_prompt(ticket: dict) -> str:
    """The ticket, serialized as the builder's entire world."""
    spec = ticket["spec"]
    lines = [
        "# Product identity",
        "You are working inside an agent work tracker and orchestration system, not a generic task app.",
        "Preserve ticket-as-work-contract semantics, deterministic verification gates, auditable events,",
        "sandbox isolation, safe concurrency, budgets, escalation paths, and human control.",
        "",
        f"# {ticket['id']}: {ticket['title']}",
        "",
        f"## Goal\n{spec.get('goal', '')}",
        "## Constraints",
        *(f"- {c}" for c in spec.get("constraints", [])),
        "## Non-goals (do NOT touch)",
        *(f"- {n}" for n in spec.get("non_goals", [])),
        "## Acceptance (all must pass; CI verifies, not you)",
        *(f"- {_acceptance_line(item)}" for item in ticket["acceptance"]
          if not isinstance(item, dict) or item.get("kind") != "setup"),
    ]
    # Setup runs in the harness, never in the worker: worker_tools() grants Bash
    # permissions only for verify-stage commands, so listing setup as acceptance
    # used to send builders into denied `npm install` retries until max-turns.
    setup = [item["run"] for item in ticket["acceptance"]
             if isinstance(item, dict) and item.get("kind") == "setup" and item.get("run")]
    if setup:
        lines += ["## Environment (already prepared by the harness — do NOT run these)",
                  *(f"- {cmd}" for cmd in setup)]
    decisions = render_decisions(spec)
    if decisions:
        lines.append(decisions)
    notes = ticket["execution"].get("review_notes", [])
    if notes:
        lines += ["## Reviewer feedback from previous attempt", *(f"- {n}" for n in notes)]
    return "\n".join(lines)
