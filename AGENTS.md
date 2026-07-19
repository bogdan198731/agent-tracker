# Agent Tracker product guidance

This repository is an **agent work tracker and orchestration system**. Treat that
identity as a binding product constraint for every change, not as a generic task,
Kanban, or project-management application.

Keep these principles in mind when planning, implementing, reviewing, or documenting
changes:

- The board represents executable agent work and is a projection of the event log.
- A ticket is the agent's work contract and prompt: goal, constraints, file footprint,
  dependencies, acceptance checks, budget, and human gates must remain explicit.
- Agents may request transitions, but deterministic harness checks and review gates
  decide whether work advances or is done.
- Preserve auditability: important state changes, retries, failures, spend, decisions,
  and human interventions should be observable and attributable.
- Preserve isolation and concurrency: agents work in scoped sandboxes/worktrees, and
  file footprints and dependencies control safe parallel execution.
- Keep provider dispatch neutral unless a feature is intentionally provider-specific;
  Claude, Codex, and OpenAI-compatible workers should follow the same work contract.
- Keep humans in control of irreversible actions, escalations, permissions, budgets,
  and ambiguous product decisions.
- In UI copy and domain naming, prefer agent-work concepts such as ticket, worker,
  planner, reviewer, run, gate, event, budget, and escalation.

Before completing a change, check that it strengthens or at least preserves these
properties and add proportionate tests for orchestration and state-transition behavior.
