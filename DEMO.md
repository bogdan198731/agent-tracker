# Agent Tracker — the guided tour

How the app is *meant* to be used, end to end: you state a goal, a planner
interviews you, a fleet of agents builds it in parallel, and every step leaves an
audit trail. Ten minutes, seven stops.

## Setup

**One click:** double-click **`launch.bat`** — it starts Docker Desktop if the
daemon is down, brings up Postgres, installs `psycopg` if missing, applies
migrations, starts the UI server, and opens http://localhost:8000. Ctrl+C in its
window stops the server.

Or by hand:

```powershell
cd agent-tracker
docker compose up -d                  # Postgres with schema.sql auto-applied
python -m pip install -r requirements.txt
python -m orchestrator.migrate        # only for DBs created before recent features
python -m ui.server                   # open http://localhost:8000
```

**Cost note.** Everything on the *sim* rail (the demo board and **Run**) is $0. Anything
labeled **live** runs real agents and spends real model budget — the Claude CLI
uses your local login; OpenAI-compatible endpoints use the key from
`AGENT_TRACKER_KEY_<AGENT_ID>` (keys never touch the database). A local Ollama or
mock endpoint is free. To dry-run the whole tour at $0, run the UI with a mock
model (see *Dry-running live mode* at the bottom).

---

## Stop 1 — meet the board ($0)

Choose **⋯ → Replace board with demo…** (it confirms first, because it clears the
board), then press **Run**. Seven simulated tickets flow draft → done in
real time: a clean ship, a CI retry, a review bounce, two tickets serialized on a
file conflict while a third runs in parallel, and one under-budgeted ticket that
lands in **Needs your decision** at the top of the page. The board is a pure projection of the event log — nothing
you see is UI state.

## Stop 2 — register and calibrate an agent

Open the **Agents** tab and press **+ Register agent**: an id, a type (e.g. *UI
designer* or *Backend developer*), its model (e.g. `gpt-4o`, or an Ollama model), and
optionally its endpoint base URL. The screen tells you which env var to set for its API
key. Select the agent to add hooks, for example an **After each build** hook
`npm run lint`, which then gates every ticket it builds. Then press **Calibrate**: the
tracker runs one small benchmark build against the agent's real endpoint, grades it,
and seeds its auction cost profile from the *measured* spend (its calibration then
reads **passed**). Turn on **marketplace** so registered agents bid for tickets instead
of using the default builder; that is also what makes a ticket pick up the winning
agent's type and hooks.

## Stop 3 — plan an epic (the interview)

Open **+ New → Plan an epic** and describe what you want built — e.g. *"build a small
calculator library with a CLI"* — and point **target folder** at the project
directory (tick **git init** for isolated builds with history). Click
**Decompose & plan**.

The planner first *asks questions*: language? database? scope? Each comes with a
sensible default and a note on what the answer decides. Edit or accept, then
**Plan with these decisions**. The answers become binding constraints for the
decomposition, are stored on the epic, and seed the project's `CONTEXT.md`.

## Stop 4 — read the plan

An epic card appears above the board with a progress bar. Click it: the
**dependency graph** shows the plan's shape — independent tickets in the left
column, dependents to the right, arrows from each dependency to the ticket it
unblocks, your interview decisions on top. Click any node for full ticket detail.

## Stop 5 — one click builds it (spends budget)

Press **build epic live**. Every unfinished child is handed to the fleet:
independent tickets build **concurrently** (watch two cards pulse in
`in_progress` at once), dependents wait in `ready` until their dependencies
merge. Open a building ticket to watch its **play-by-play transcript stream**
like a `tail -f` — every tool call and result as the agent works.

Each ticket gets its own git worktree and branch, the acceptance suite is the CI
gate, a *different* model reviews the diff, and merges land on `main`. When the
bar reads 3/3 done, your folder contains working, tested, reviewed code — plus
`CONTEXT.md`, the fleet's memory of the project (goal, decisions, module map,
gotchas, known issues), which future builders read before touching code.

## Stop 6 — the audit trail and the money

Click any done ticket: the full timeline (every state change with its actor), the
budget bar with per-attempt spend, the builder/reviewer transcripts and the raw
diff, and what the postmortem learned. The **Cost analytics** panel shows totals,
**$ per shipped ticket**, the builder-vs-reviewer split, per-agent actuals, and
the five spendiest tickets (escalated ones glow orange).

## Stop 7 — when a ticket needs you

The demo's D-4 escalates on a budget blowup and appears in **Needs your decision**
with the reason on its card. Click it: the ticket opens with why it's stuck, then
the **human gate** lets you fix the goal/files/difficulty, raise the cost cap or
attempts, then **Save & re-queue** (the fleet takes another run) — or **Abandon
ticket…**. Every edit is logged to the event stream (`ticket.spec_edited`). Quick
path: the **resolve as human** button on its card just raises the budget and
re-queues.

Then file follow-up work with **+ New → New task** — a bug ticket pointed at the same
folder starts with the project's `CONTEXT.md` in its prompt, so the agent already
knows the architecture, the decisions, and the known issues.

---

## Dry-running live mode at $0

Everything above marked "spends budget" can be exercised free against the stdlib
mock endpoint (`tests/mock_openai.py` — speaks the OpenAI function-calling
protocol deterministically):

1. Start a mock endpoint (any port), e.g. adapt `MockOpenAI` into a small script.
2. Start the UI with the planner/reviewer routed to it:
   ```powershell
   $env:AGENT_TRACKER_PLANNER_MODEL  = "mock-gpt"
   $env:AGENT_TRACKER_REVIEWER_MODEL = "mock-gpt"
   $env:AGENT_TRACKER_OPENAI_BASE    = "http://127.0.0.1:8877/v1"
   python -m ui.server
   ```
3. Register an agent with model `mock-gpt` and that base URL, calibrate it, turn
   marketplace on, and run the tour. Localhost usage is metered at $0.

This is exactly how the tracker's own end-to-end verification runs.
