# agent-tracker — v1 skeleton

> New here? **[DEMO.md](DEMO.md)** is the ten-minute guided tour: plan an epic
> through the interview, watch a fleet build it concurrently, and handle an
> escalation — with a $0 dry-run recipe for the live parts.

Working skeleton of the agent-run issue tracker designed in
[../agent-jira-design.md](../agent-jira-design.md) (section 6.1). The board is the
orchestrator: statuses are executable events, tickets are prompts, and "done" is decided
by deterministic rails, never claimed by agents.

## Watch it live

Double-click **`launch.bat`** (starts Docker if needed, waits for Postgres, migrates,
starts the UI, opens the browser) — or by hand:

```powershell
docker compose up -d
python -m ui.server            # http://localhost:8000
```

To start a new board without losing the old one, choose **⋯ → Archive board & start
new…**. It refuses while a run is in progress. It saves every ticket, event, transition,
spend record, learned rule and KB entry as one `board_archives` row, and commits and tags
each live git sandbox's work in its project as `archive/board-<n>/<ticket>`. It then moves
run transcripts to `archives/board-<n>/runs/` and clears the board; registered agents stay.
**⋯ → Archived boards…** lists past boards with a JSON download. **Reset board…** still
deletes everything.

Open the page, choose **⋯ → Replace board with demo…** (it asks first, because loading the
demo clears the board), then press **Run**, and watch seven tickets flow across the
board in real time: a clean ship, a CI retry, a review bounce, a file conflict that
serializes two tickets while a third runs in parallel, and an under-budgeted ticket that
lands in the **Needs your decision** strip at the top of the page, with the reason it
stopped and a one-click **resolve as human** button. Clicking it opens the ticket, which
leads with why it's stuck and then the **human gate**: edit the goal, files, difficulty,
budget cap and attempts, then **Save & re-queue** (the fleet takes another run at the
fixed spec) or **Abandon ticket…** for good. An abandoned ticket's sandbox is
archived, not leaked: leftover edits are committed, the branch head survives as an
`archive/<ticket-id>` tag in the target repo, the worktree and `tickets/*` branch are
removed, and a `sandbox.archived` event records it (the sweep is idempotent and also
cleans sandboxes leaked by older abandons). Abandoning is never a silent wedge
for the rest of the board: any ticket that depends on the abandoned one is escalated to
the same **Needs your decision** strip on the next sweep (an abandoned dependency can never become `done`,
so waiting would be forever), and re-queueing such a dependent drops its dead links —
logged as `ticket.dependency_dropped`. Every edit lands in the event log
(`ticket.spec_edited`), and the same rule is enforced twice — the API refuses edits
outside `draft`/`escalated`, and a DB trigger freezes spec/acceptance in every other
state, so the UI can't drift from the invariant. A stuck ticket says why in the same
feed: failed spec lint lands as `ticket.lint_failed` and a dispatcher hold (file
conflict or WIP limit) as `ticket.dispatch_held`, each logged once per distinct
reason, and the ticket's detail view shows that reason above everything else. The event feed,
spend meter, and builder-reputation bars update as it runs. The dashboard is a pure
projection of the same tables the orchestrator writes — exactly what the design means by
"the board is the events." Live runs (real Claude workers) started from the CLI show up
here too.

Add your own work from **+ New → New task** (title, goal, files, an optional **target
folder**, difficulty, an irreversible flag) — it POSTs to `/api/ticket`, which builds a
lint-valid ticket in `draft`; the server rejects a task with no goal so it can't stall
silently. `files` feeds the conflict-aware scheduler; `irreversible` forces a required
human approval. The **target folder** is the git repo a *live* run generates code in
(stored as `spec.repo`, with its stack and gates validated) — per ticket, overriding the global
`AGENT_TRACKER_REPO`; leave it blank to use the default. So two tickets can build in two
different projects in the same fleet. A task with a target folder gets that project's
real lint/test/build scripts; unknown stacks are rejected until explicitly configured.

A green test suite written by the builder does not prove the app works, so Node, Astro
and Angular projects also get a **run check** after their build (`orchestrator/smoke.py`).
A built page (`dist/`, `build/`, `out/`, Angular's `dist/<app>/browser/`) is served
locally and opened in the headless Chrome or Edge already installed. Uncaught exceptions,
console errors, failed requests and an empty page all fail the check. Otherwise the app's
`start`/`dev` script, `bin` or `main` is started with stdin closed and a free `PORT`. It
passes when it answers HTTP, keeps running, or exits cleanly after printing output, and
fails when it crashes or a declared entry exits having done nothing. No extra downloads;
set `AGENT_TRACKER_BROWSER` to pick a browser. In `.agent-tracker.json`, `"smoke": true`
opts in, and an object pins `target` (`auto`, `web`, `process`), `command`, `dirs` or
`timeout`. Acceptance is fixed when a ticket is created, so older tickets keep their
original gates.

A builder that writes its own tests grades its own work, so live git tickets get their
**acceptance tests written first** by a separate QA agent (`orchestrator/test_author.py`).
It runs after dispatch, before the builder, and writes new test files from the goal
alone. It ends with a `TEST COMMAND: [...]` line naming a shell-free command that runs
only those files.

The harness then owns the tests:
- edits to anything but new test files are reverted;
- the command must run (failing before the build is expected);
- the tests are committed, and a copy is kept in `runs/<ticket>/acceptance_tests/`;
- the command joins the ticket's gate on every worker copy, so the builder may run it and
  CI must pass it;
- before checks run, any test the builder changed or deleted is restored and the builder
  is told.

The QA run is metered as the `tester` role and logged as `ticket.tests_authored`. A
failed run never blocks the build: it is logged as `ticket.tests_skipped` with the
reason. Tests are written once per goal; editing the goal writes them again.

An agent registered with the **QA engineer** type writes the tests when there is one.
Otherwise `AGENT_TRACKER_TESTER_MODEL` or the ticket's own model does.
`AGENT_TRACKER_TESTS_FIRST=0` turns this off, and `"tests_first": false` in a ticket's
spec skips it for that ticket.

The folder must be an existing, detectable project (Python, Node, Astro, Angular, Maven,
Gradle, Rust, or Go), or contain an explicit `.agent-tracker.json` based on
`.agent-tracker.example.json`. Its real package scripts/toolchain become the setup and
acceptance gates; a planning answer that says Angular cannot silently target an Astro
repo. Operator configuration may also declare `preflight` commands for external
requirements such as a disposable database or local preview proxy. Preflight runs before
any worker is dispatched and again during final verification. A failure is event-logged
with a stable fingerprint and escalates directly to the human/environment gate instead of
paying a recovery agent to rediscover it.

For services the harness is allowed to start, use the versioned `services` section instead
of teaching a worker ad-hoc shell commands. Each service declares an argv-only `start`, a
loopback command/TCP/HTTP health check, `oneshot` (for example Docker Compose) or `process`
mode, and whether it is safe to `auto_start`. The supervisor checks the original project
root before creating a worktree, reuses healthy services, prevents concurrent duplicate
starts, bounds startup time, persists managed PID/log evidence under `runs/services/`, and
kills a managed process tree when startup never becomes healthy. The Environment panel can
run the same approved commands after a human confirmation. Permission, missing-tool, port,
timeout, configuration-schema and unavailable-service failures are typed and routed to the
environment/human gate before model tokens are spent.

For a new or empty folder, choose **new project — planner decides stack** or select
**new Astro/Angular/Node/etc.** explicitly. In planner-decides mode, the planning agent
selects a supported stack from the goal and binding interview answers; the harness then
validates that choice, creates an initial scaffold ticket, and makes feature tickets wait
for it. A **git repo** builds in an
isolated worktree on a `tickets/<id>` branch and merges back (full isolation + history); a
**plain project folder** is edited **in place** — no `.git`
created, no branch, no merge — with the reviewer's diff computed from a before/after
snapshot. Plain mode is "just local work"; the tradeoff is no isolation, so keep one live
task per plain folder. Want isolation without touching git yourself? Tick **git init the
folder** on the form and the server runs `git init` + an initial commit for you, so the
folder builds in the isolated worktree flow.

Open a draft or ready ticket and press **▶ build live**: it POSTs `/api/build?id=…`, which drives
*that one ticket* through the **live** backend (real agents) into its folder — auction,
build, CI gate, review, merge — while the sim board keeps working for everything else. It
asks for confirmation first because it spends real model budget, and it's guarded so it
can't overlap a sim Run (one run at a time; the live backend is swapped in and always
restored to sim afterward). With the marketplace toggle on it routes to whichever
registered agent wins the auction; off, it uses the default Claude builder. Once work is
in flight, the detail view of any building ticket has a **⏹ stop** button: it writes a
`human.stop_requested` event (the durable, auditable signal — it reaches builds owned by a
CLI-launched orchestrator too) and kills the local runner's process tree, so the stop
lands in seconds instead of at the step's timeout. The stopped ticket keeps its sandbox
exactly as the agent left it and goes to **Needs your decision**, where **Save & re-queue**
resumes it; no recovery agent is spawned on the way (a human said stop — the system
spends nothing more).

Click any ticket card to open its **detail view** — the audit trail the system's built to
produce: the full event timeline (every state change with its trigger and actor), spend
per attempt against budget, the builder/diff/reviewer transcripts (collapsible), and any
KB rules the postmortem learned from it. It reads the same `events` / `spend_ledger` tables
plus the `runs/` transcripts, and auto-refreshes while open so you can watch a live build's
timeline grow.

The page is ordered by what needs a human. Escalated tickets sit in **Needs your
decision** and blocked ones in **Recovering**, each card with its reason, above a stats
row that leads with those two counts. The board below holds the pipeline; **done** and
**abandoned** start collapsed to a count (click to open; the choice is remembered). On wide
screens the board and the sidebar (live events, costs, agents) scroll independently, and
the header chip says what the fleet is doing. **Replace board with demo…** and **Reset
board…** live in the **⋯** menu and both confirm first, since each deletes every ticket.

Manage the fleet on the **Agents** screen (header tab, or `#/agents`). It lists every
registered agent with its type, reputation (actual cost ÷ bid, so 1.00 means accurate bids),
hook count and delivery record; select one to change its type, add or remove hooks,
calibrate it, or remove it. **+ Register agent** takes an id, a type, the model, an optional
endpoint, and the marketplace bidding profile (optimism + per-difficulty cost). The board's
sidebar keeps a live summary with a link to the screen. Every roster change is recorded in
the event log (`agent.registered`, `agent.type_changed`, `agent.hook_added`,
`agent.hook_removed`, `agent.removed`).

- **Types** (`orchestrator/agent_profiles.py`): generalist, UI designer, frontend developer,
  backend developer, QA engineer, DevOps engineer, environment operator, technical writer.
  Environment operators are pin-only, so they never win an ordinary implementation auction.
  The type travels with
  the ticket at dispatch and adds working instructions for that discipline to the builder
  prompt, the same way for every provider lane. A ticket's detail view shows which type
  built it, and the pin selector labels each agent with its type.
- **Hooks** are commands the harness runs as extra gates on every ticket the agent builds.
  A **Before work** hook runs like project setup (before the agent starts, and again before
  checks); an **After each build** hook must pass alongside the ticket's acceptance checks,
  so a failure retries with the output as feedback, then goes to recovery and escalation.
  Agents cannot skip them, and a builder may reproduce its after-build hooks the same way
  it reproduces acceptance commands. Each hook is one command, run without a shell in the
  ticket's sandbox (no `&&`, pipes or redirects), with a timeout from 10 to 1800 seconds.
  Hooks are snapshotted into the ticket when it is dispatched: editing an agent's hooks
  or type applies from its next dispatch, and tickets already in flight keep the gates they
  started with. They merge into the gate only on the copy handed to workers, so the ticket's
  stored acceptance stays as the human wrote it.
- To prepare shared runtime services, declare them in `.agent-tracker.json`. The
  **Environment operator** interprets health evidence and coordinates dependent tickets;
  the deterministic supervisor—not the model—runs the approved start command. Agent hooks
  remain useful for ticket-local setup and verification. Installing software, changing
  machine permissions/security, destroying volumes, or stopping unrelated processes remains
  a human gate.
- Types and hooks apply when a ticket goes to a registered agent through the marketplace
  auction or a pin. The default dispatch (marketplace off, no pin) uses the built-in
  builder, which has neither.

Flip the header **marketplace** toggle on, and tickets route through the reputation-weighted
auction (§8.1) instead of a single default builder — your registered agents bid, the
cheapest-adjusted-for-track-record wins, and each agent's reputation bar updates live as it
over- or under-delivers. (With the toggle on, ticket cost comes from the winning agent's
profile rather than the demo's `sim.build_cost`, so the D-4 budget escalation only shows in
the default, non-marketplace mode.)

## Layout

| Path | What it is |
|---|---|
| `schema.sql` | The real artifact: Postgres DDL. Tickets with contract/runtime zones, transition legality as data, `transition_ticket()` as the only door for state changes (transactional outbox included), `record_spend()` budget metering, `dispatchable` / `board` / `human_queue` views. |
| `orchestrator/state_machine.py` | The transition table as pure Python, with guards, actor kinds, and side effects. Mirrors `allowed_transitions` in schema.sql; the DB re-checks legality, so a bug here can't corrupt the board. |
| `orchestrator/orchestrator.py` | The v1 poll loop against Postgres. Sweeps the board each tick and advances any ticket whose next step is system/CI/sim-agent owned. Exits once the board is quiescent; pass `--watch` (or set `AGENT_TRACKER_WATCH=1`) to keep sweeping as a daemon so tickets created later are picked up without a restart. |
| `orchestrator/rails.py` | Deterministic rails: spec lint + simulated CI gate. |
| `orchestrator/workers.py` | Simulated builder/reviewer, model routing by risk, and `spawn_real_builder()` — the stub showing exactly where the Claude Agent SDK call goes. |
| `orchestrator/seed.py` | Three demo tickets (happy path / retry loops / budget-blowup escalation). |
| `orchestrator/backends.py` | The pluggable seam: `SimBackend` (spec.sim hints, free) and `LiveBackend` (real Claude workers in a git worktree). The orchestrator loop is identical for both; `AGENT_TRACKER_LIVE=1` selects live. |
| `orchestrator/sandbox.py` | All git plumbing for per-ticket worktree sandboxes on `toyrepo/` — shared by live.py and the live backend. |
| `orchestrator/live.py` | **Standalone live mode**: one ticket end-to-end with a real Claude builder, no database (design step 2). Resets `toyrepo/` to `baseline` each run. |
| `orchestrator/agents_live.py` | Claude builder/reviewer/recovery roles via `claude -p` (headless Claude Code CLI, uses your local login — no API key). |
| `orchestrator/codex_live.py` | Codex builder/reviewer/recovery roles via `codex exec` (headless Codex CLI, uses your ChatGPT login — no API key). Model `codex` or `codex/<name>`; builder/recovery run in Codex's `workspace-write` sandbox, reviewer `read-only`. |
| `orchestrator/runners.py` | Provider-agnostic dispatch: `claude-*` models use the CLI; any other model uses an OpenAI-compatible `/chat/completions` agentic loop (OpenAI, OpenRouter, Groq, local Ollama). Stdlib only. |
| `orchestrator/seed_live.py` | Seeds one live-shaped ticket (TCK-201, implement `clamp()`) for the DB-driven live backend. |
| `orchestrator/dispatcher.py` | Conflict-aware, WIP-limited dispatch (design §8.5): a pure `may_dispatch()` predicate shared by the DB loop, the demo, and the tests. |
| `orchestrator/postmortem.py` | The learning loop (design §8.4): pure `mine()` turns a shipped ticket into KB entries + learned spec-lint rules. |
| `orchestrator/planner.py` / `projects.py` | Stack-aware planning: repository facts and real gates are detected before the model call; proposed files and dependency links are then validated deterministically. |
| `orchestrator/pool.py` | Async execution pool: runs the slow build/review/CI steps off the tick thread so disjoint tickets build concurrently. Inline in sim (unchanged), a WIP-sized thread pool in live. |
| `orchestrator/calibrate.py` | Agent calibration: one fixed benchmark build through the real dispatch path, graded, with `true_cost` derived from the measured spend. |
| `orchestrator/context.py` | Per-project `CONTEXT.md`: decisions, module map, gotchas, known issues — regenerated from the tracker after merges/escalations and injected into builder prompts. |
| `orchestrator/migrate.py` | Idempotent migrations (`lint_rules`, spend roles, recovery transitions) for DBs created before a schema addition. |
| `orchestrator/replay.py` | Workforce replay (design §8.6): replays a ticket corpus through the real state machine against two fleet configs and diffs the outcomes, with a rollout gate. |
| `orchestrator/marketplace.py` | Marketplace dispatch (design §8.1): builders bid, the auctioneer awards by reputation-adjusted cost, reputation learns from actual-vs-bid. |
| `orchestrator/agent_profiles.py` | Agent types (builder instructions per discipline) and hooks (operator commands merged into the assigned agent's ticket gates). |
| `orchestrator/seed_sched.py` / `seed_learn.py` / `seed_agents.py` / `seed_market.py` | Seeds proving §8.5, §8.4, and §8.1 in the DB. |
| `scheduling_demo.py` / `learning_demo.py` / `replay_demo.py` / `marketplace_demo.py` | Zero-cost in-memory visualizations of §8.5, §8.4, §8.6, §8.1. |
| `toyrepo/` | The repo live mode works on: tiny calc library with unimplemented functions and failing tests that tickets exist to make pass. |
| `runs/` | Transcripts per ticket/attempt/role, written by live mode. |
| `launch.bat` / `launch.ps1` | One-click launcher: Docker Desktop up if needed → Postgres → deps → migrations → UI server → browser. |
| `.github/workflows/tests.yml` | CI: the full unit suite on every push (Windows runner — the primary deployment; no database needed, the schema is pinned by `tests/test_schema_sync.py`). |
| `ui/server.py` / `ui/index.html` | Real-time web dashboard (stdlib `http.server` + psycopg): a live projection of the board and event stream. Loopback-only, and cross-site browser requests are refused (a hostile page in your browser cannot POST `/api/build` — which spends real money — nor read the board via DNS rebinding; non-browser clients like curl are unaffected). Ships with a Needs-your-decision / Recovering attention strip, a **+ New** dialog (New task, and Plan an epic with the planner agent), an Agents admin panel (register/remove builders, marketplace toggle), a Cost analytics panel (role split, $/shipped per agent, spendiest tickets), and controls to seed/run/reset a sim and resolve escalations (edit-and-requeue or abandon via the human gate in the ticket detail view). |
| `demo.py` | Zero-dependency in-memory walkthrough of all three lifecycle scenarios. |
| `tests/` | Comprehensive unit coverage for the state machine, planner, run guard, dispatcher, postmortem, replay, context, marketplace, runners, calibration, Codex lane, pool, and sandbox — plus a sync test that pins the `allowed_transitions` seed in schema.sql (and migrate.py's additions) to `state_machine.TRANSITIONS`, so the two legality tables cannot drift. |

## Quickstart (no infrastructure needed)

```powershell
python -m pip install -e .
python scripts/bootstrap_fixtures.py  # independent demo Git repos + baseline tags
python demo.py                        # narrated lifecycle: happy path, retries, escalation
python -m unittest discover -v       # complete unit suite
```

The demo also shows the rails refusing things: a builder trying to declare its own
checks green (wrong identity), and an irreversible ticket being approved without human
sign-off (guard failure).

## Building beyond the toy repo (e.g. a landing page)

The agent builds in whatever git repo `AGENT_TRACKER_REPO` points at (default: the calc
`toyrepo/`), and "done" is whatever the ticket's acceptance commands check. So a real
landing page is just a different repo + a different acceptance spec — no engine change.
[webproject/](webproject/) is a worked example: `test_landing.py` is a stdlib HTML parser
that asserts what a correct page needs (doctype, one hero `<h1>`, a CTA, ≥3 feature
headings, a linked non-stub `style.css`, a footer, …). That test file *is* the gate.

```powershell
$env:AGENT_TRACKER_REPO = "D:\BrainStorming\agent-tracker\webproject"
python -m orchestrator.seed_web
$env:AGENT_TRACKER_LIVE = "1"
python -m orchestrator.orchestrator          # a real Claude agent builds index.html + style.css
python -m http.server 8090 --directory webproject   # then open http://localhost:8090
```

Verified: a real builder produced `index.html` + `style.css`, all 13 acceptance checks
passed, an Opus reviewer approved the diff, and it merged — a rendering, styled marketing
page for Agent Tracker itself, first attempt, ~$0.22. The lesson: the harness's value
(isolation, a real gate, cross-model review, merge, audit trail) applies to any work
whose "correct" you can express as a checkable acceptance — the agent does the building.

## Other agents (OpenAI, free tiers, local Ollama)

The builder/reviewer are the only provider-specific seam ([runners.py](orchestrator/runners.py)):
everything downstream — the state machine, CI gate, merge queue, budget guard, marketplace —
is provider-neutral. A registered agent's model string picks the runner: `claude-*` uses the
Claude Code CLI; `codex` (or `codex/<model>`) uses the **Codex CLI** headlessly — billed to
the machine's ChatGPT login, no API key, with Codex's own sandbox scoping the builder to the
worktree (note: OpenAI's codex *API* models are Responses-API-only, so the CLI is the way to
get actual codex models here); `ollama/<model>` uses the local Ollama server; anything else
uses one OpenAI-compatible agentic loop covering OpenAI, OpenRouter, and Groq.

```powershell
$env:AGENT_TRACKER_OPENAI_BASE = "https://api.openai.com/v1"   # or OpenRouter/Groq, or
#                                "http://localhost:11434/v1"    # local Ollama (free)
$env:AGENT_TRACKER_OPENAI_KEY  = "sk-..."                       # unset for local Ollama
```
Better, set the endpoint **per agent** in the UI **Agents** panel (base URL field) so
different providers compete in the *same* auction — a `gpt-4o` agent against a local
`ollama/gpt-oss:20b` against Claude. The base URL is stored on the agent; the **API key
is not** — it's read from `AGENT_TRACKER_KEY_<AGENT_ID>` (the panel tells you the exact var
when you register), keeping secrets out of the database per the design's secrets-broker
principle. Turn on **marketplace** and each agent bids; cost comes from the endpoint's
`usage` (a local endpoint is free), so the budget guard and reputation work unchanged.

The launcher probes Ollama's local model list and non-destructively registers an active
builder named `ollama` when a usable installed model is available. The Agents panel also
has a **Detect Ollama** button, lists the models found on the machine, and shows a health
dot. `AGENT_TRACKER_OLLAMA_BASE` changes the default server
(`http://127.0.0.1:11434`); `AGENT_TRACKER_OLLAMA_MODEL` pins the installed model to enroll.
Ollama's roster-only prefix is removed before the request, so `ollama/gpt-oss:20b` is sent
to Ollama as `gpt-oss:20b`. Local Ollama does not require an API key.

### Codex diagnostics and limits

The dashboard probes `codex --version` and `codex login status` for registered Codex
agents and shows a green/red health dot. Codex JSON events stream into the ticket's live
log, nonzero exits fail even if a partial final message exists, timeouts terminate the
whole process tree, and input/output usage plus real wall-clock and queue time are
recorded. Tune `AGENT_TRACKER_CODEX_TIMEOUT` (seconds, default 900) and
`AGENT_TRACKER_CODEX_WIP` (default 1). If the error mentions `.codex/state_5.sqlite`, the
tracker is running inside a sandbox that cannot write the Codex home; run the server in
a normal terminal or set `CODEX_HOME` to a writable, authenticated location.

The idempotent migration registers an active builder named `codex` using the local Codex
CLI. It never overwrites an existing agent with that id. Authenticate once with
`codex login`; the Agents panel health dot confirms whether the tracker can use it.

Verified credential-free: `python demo_openai_live.py` runs a **non-Claude** agent through
the whole system against a local mock endpoint (`tests/mock_openai.py`) — it won the auction,
drove the OpenAI function-calling loop (write file → run tests → done), passed the CI gate,
was approved by the reviewer, and merged into [openai_demo_repo/](openai_demo_repo/). The
runner itself is covered by `tests/test_runners.py`. Swap the base URL + key + model for a
real endpoint and nothing else changes.

## Live mode (real agent, real merge)

Requires the `claude` CLI on PATH (it's the engine of your Claude Code install; calls
are billed to that login). Each run resets `toyrepo/` to its `baseline` tag, so the
ticket is reproducible.

```powershell
python -m orchestrator.live
```

TCK-101 asks the builder to implement `calc.percent_change`. The run drives the real
lifecycle: worktree sandbox on branch `tickets/tck-101` → Claude builder edits it
(tools restricted to read/edit + `python -m unittest`) → harness commits → acceptance
commands run as the CI gate → reviewer agent cross-examines the diff (read-only tools)
→ `--no-ff` merge into main → post-merge checks. Transcripts land in `runs/tck-101/`;
cost is tracked against the ticket's `cost_usd_cap` and blows the budget-guard fuse if
exceeded. A verified run completed in 1 attempt for $0.09.

An empty diff is not automatically escalated: CI and the independent reviewer verify
whether the requested outcome already exists. This makes integration and repeat tickets
legitimate no-ops without weakening the deterministic gates.

### Recovery agent before escalation

Exhausted CI failures, final review rejections, builder crashes, post-merge failures, and
persistent merge conflicts now enter a bounded recovery lane before reaching a human. The
recovery agent inspects the preserved worktree plus the concrete failure evidence and
returns one of `repaired`, `retry` (false rejection/environment-only failure), or
`needs_human`. Resolved outcomes always go back through deterministic CI and an independent
reviewer; the recovery agent cannot approve its own work. Ambiguous, irreversible,
security-sensitive, over-budget, and still-failing cases escalate with the recovery report
attached to the ticket.

Reproducible tooling failures are explicitly recoverable. This includes missing declared
dependencies (such as a Vitest `jsdom` environment without `jsdom` in `devDependencies`),
incorrect test/build configuration, module paths, Windows command shims, stale generated
metadata, and objectively invalid generated test fixtures. The recovery agent may update
the necessary manifest or configuration even when the planner omitted that support file;
the harness performs setup, refreshes generated lockfiles, and reruns the exact checks.
Recovery is forbidden from deleting, skipping, or weakening tests just to make CI green.
If a worker makes a concrete sandbox edit but forgets the final recovery marker, the
harness treats it only as a candidate repair and validates it through the same setup, CI,
and review gates. A malformed response with no edit still escalates safely.

When checks fail only after a clean merge, the harness first rolls `main` back and then
merges current `main` into the ticket worktree. The next builder or recovery pass therefore
receives the exact rejected integration candidate, including already-merged sibling work.
It can repair shared manifests, test configuration, or cross-ticket source incompatibilities
while preserving both features; isolated branch checks can no longer misclassify the failure
as healthy and loop until human escalation.

If that reconciliation leaves conflict markers, a resumed run passes the preserved sandbox
and conflict evidence to the agent before running project setup. This matters when a shared
manifest is conflicted: setup cannot parse it until the agent resolves the merge. Setup, CI,
review, and post-merge checks still run afterward, so the bypass does not weaken any gate.

Before each pass, the harness runs the exact deterministic acceptance commands and gives
their current output to the recovery agent; a builder crash can no longer hide the real
test failure. Failed-repair history is carried into the next pass, and edits confined to
generated/ignored directories do not count as repairs. Workers may reproduce only the
shell-inert deterministic check commands already authorized by ticket acceptance; setup
and all final verification remain harness-owned. The default limit is three repair/verify cycles so chained tooling failures can
be fixed while remaining bounded. Set `AGENT_TRACKER_RECOVERY_CYCLES=0` to disable it
or choose another bounded value.

A review finding that returns unchanged after the next worker pass goes straight to a human.
"Unchanged" means its EVIDENCE lines cite only files already cited, or, without evidence,
it has the same finding headings. Another pass would not move the reviewer: typically
the requirement is one no agent can meet, or a decision is in dispute. When that worker
made no repository change, the harness skips the duplicate reviewer call entirely.

Deterministic CI failures have the same circuit breaker. Their normalized command output
is fingerprinted in the execution zone; timestamps, process ids, workspace roots and line
numbers do not make an unchanged failure look new. The first failure gets one worker retry.
If that retry produces the same failure, the ticket escalates without another worker,
reviewer, or recovery pass. A successful gate or human requeue clears the fingerprint.

Builders also know they are offline, and the planner never makes a goal require an
external asset. The default builder model follows the ticket's difficulty (easy → Haiku,
medium → Sonnet 5, hard → Opus 5); a higher risk level can only raise it. Transient provider failures (timeouts, 429/5xx,
connection resets) retry on their own separate cap (`AGENT_TRACKER_INFRA_RETRIES`,
default 3, reset per completed build) and never consume `budget.attempts` — attempts
are reserved for work that was actually built and judged by CI/review, so a flaky
network cannot escalate a healthy ticket. Spend is still metered during those retries,
so the ticket budget bounds the loop either way. The budget also shapes execution
mid-flight, not just after the fact: at dispatch each builder/reviewer/recovery step
receives the ticket's *remaining* wall-clock budget and its timeout shrinks to fit
(never below a 60-second floor — a guaranteed-timeout call would only burn tokens),
and the OpenAI-compatible loop additionally stops at a turn boundary once the
remaining token budget is spent. A step can no longer overshoot the wall-clock cap
by a whole flat timeout. `AGENT_TRACKER_RECOVERY_MODEL` selects a dedicated model;
when unset, recovery uses the ticket's assigned model. Recovery transcripts appear beside
builder and reviewer transcripts, and their usage is recorded with spend role `recovery`.
New tickets default to an 8M-token/90-minute envelope so all three bounded cycles and
their independent reviews can finish. A human-authorized requeue starts a fresh budget
enforcement window while the lifetime spend ledger remains intact for analytics.
When a planner, builder, reviewer, or recovery provider reports a usage, quota, rate,
overload, or capacity limit, the router automatically tries active Agents-panel entries on other
quota boundaries. Detection is typed where possible — an HTTP 402/429/503/529 decides by
status code alone (so a 500 whose body mentions "rate limit" never triggers failover), with
quota/limit phrases as the fallback for CLI lanes whose diagnostics arrive as text.
Endpoint outages also authorize another provider. Claude, Codex, and Ollama are distinct
providers; other OpenAI-compatible agents are separated by endpoint host, so a local
Ollama server can take over from OpenAI or
OpenRouter. Candidates are ordered by calibrated expected cost. A successful switch is
recorded as `provider.failover`, and for builders the selected agent becomes the ticket's
active route for later phases. Multi-call planning requests also keep the selected fallback
for their remaining stack-selection/decomposition calls. Implementation, permission, sandbox, and validation errors
do **not** trigger provider hopping. `AGENT_TRACKER_FALLBACK_MODEL` remains as a legacy
Claude fallback when no suitable roster route exists; set it to an empty string to
disable that fallback or to `codex/<model>` to pin it.

## Live mode from the database (both rails joined)

The Postgres orchestrator can drive the *same* real workers, tickets flowing off the
board instead of hardcoded. This is the full picture: a ticket is a database row, and a
real Claude agent takes it to merged code.

```powershell
docker compose up -d
python -m orchestrator.seed_live                       # TCK-201: implement clamp()
$env:AGENT_TRACKER_LIVE = "1"
python -m orchestrator.orchestrator                    # spawns a real builder + reviewer
```

The loop is byte-for-byte the same as simulation — only `backends.select()` differs. On
each tick the live backend cuts a worktree, runs a Claude builder in it, commits, runs
the acceptance commands as the CI gate, spawns the reviewer on the diff, and merges into
`toyrepo/` main. Feedback from a failed check or a review rejection is written into the
ticket's `execution.feedback` in the DB, so the next tick's builder — which reloads the
ticket fresh — sees it. Verified run: TCK-201 draft→done in one attempt, `$0.058`
recorded in `spend_ledger`, worktree auto-removed, tests green on merged main.

Note on metering: `total_cost_usd` from the CLI is accurate and cumulative (the binding
budget dimension); the token count is the final turn's only, so it undercounts — fine
for v1 since the USD cap is what the budget guard enforces. Both the builder **and** the
reviewer are metered into `spend_ledger` and count against the ticket's budget (the
reviewer is often the larger share — an Opus review can cost several times a Sonnet
build), so the cap reflects the ticket's true cost.

Two live paths, one difference: `live.py` is a standalone reproducible demo that resets
`toyrepo/` to `baseline` — don't run it after building up DB-mode history on main, or it
will reset main. The DB live backend accumulates on main (that's the real merge trail).

## Full version (Postgres)

Requires Docker Desktop running and `python -m pip install -r requirements.txt`.

```powershell
docker compose up -d                  # Postgres on :5433, schema.sql auto-applied on first boot
python -m orchestrator.seed           # TCK-1..3
python -m orchestrator.orchestrator   # runs until the board is quiescent
```

TCK-1 and TCK-2 land in `done` on their own. TCK-3 burns its token budget, gets
auto-triaged, and parks in `escalated` — the orchestrator prints the exact SQL for the
human move. Play the human:

```sql
-- connect: docker compose exec db psql -U agent -d tracker

update tickets set budget = budget || '{"tokens": 50000000, "cost_usd_cap": 500}' where id = 'TCK-3';
select transition_ticket('TCK-3', 'human_resolved', 'human:bogdan');

-- later, when the reviewer approves but the ticket is irreversible:
insert into events (ticket_id, kind, actor) values ('TCK-3', 'human.signoff', 'human:bogdan');
```

Re-run the orchestrator and TCK-3 completes. Try to cheat and the schema stops you:

```sql
update tickets set state = 'done' where id = 'TCK-3';
-- ERROR: ticket state changes only via transition_ticket()

select transition_ticket('TCK-3', 'checks_passed', 'agent:builder-1');
-- ERROR: checks_passed may only be requested by ci, not agent:builder-1
```

## The planner agent (epics decompose themselves)

You don't have to write every ticket. State an *epic* — "build a calculator library
with a CLI" — and the planner agent decomposes it into a small set of buildable tickets
with predicted file footprints and dependency links. The epic is stored as a `done`
planning record (excluded from the build loop); its children flow through the fleet, and
the conflict-aware dispatcher parallelizes the independent ones and serializes the
dependents via `blocked_by`.

Plans use the **fewest tickets**, because every handoff between agents loses context.
The shape is enforced, not just suggested:
- **Foundation first.** One `foundation` ticket settles what the others share: language
  and module style, shared types and ids, file layout, the entry point's extension point,
  and test setup. For a new folder it also scaffolds the project.
- **Slices next.** `slice` tickets each deliver one behavior end to end — logic, screen or
  API, wiring and tests — never a single layer.
- **Integration last.** With two or more slices, a final `integration` ticket depends on
  all of them and owns the complete user journey.

The harness orders the tickets, makes every slice wait for the foundation and the
integration ticket wait for every slice, and stores each ticket's `kind`. A plan that
breaks the shape (say, a layered plan with no foundation) gets one corrected attempt
before planning fails. Each builder is told its ticket's place in the epic.

Use **+ New → Plan an epic** in the UI, or `POST /api/epic {goal, repo?, stack?, git_init?,
max_tickets?, answers?}`. The decomposition is one LLM call (`runners.run_planner` —
Claude CLI for `claude-*`, else any OpenAI-compatible endpoint via
`AGENT_TRACKER_PLANNER_MODEL`); the insertion/validation is a pure function
(`orchestrator/planner.py`), so it's tested without a model. Setting `stack` to `planner`
for a new folder adds one bounded planner call that selects the stack before decomposition.

Planning starts with an **interview**: clicking *Decompose & plan* first asks the planner
what the epic leaves undecided (`POST /api/epic/questions`) — language/runtime, whether a
database is needed and which one, architecture, scope. The questions appear in the panel
with a suggested default prefilled per question and a one-line note on what each answer
decides; keep the suggestions or edit them, then *Plan with these decisions*. Answers are
passed to the decomposition as **binding decisions**, stored on the epic
(`spec.decisions`), and shown in the epic's dependency-graph modal. A specific-enough
epic gets zero questions and plans immediately; editing the goal clears stale questions.

If the prompt includes a user-facing UI, the interview always pauses at a visual-direction
gate first. The planner proposes **2–3 product-specific UI templates** with miniature
layout previews; the human selects one before any tickets are created. The same gate runs
for the **New task** form (without the epic's broader architecture interview). The chosen
template travels in the ticket/epic and child-ticket `spec.decisions`, reaches builder,
reviewer, and recovery prompts as a binding
requirement, and is attributed in the event log as `human.ui_template_selected`. Backend,
library, API-only, and CLI prompts continue without this UI choice.

**Save draft for later** captures a direct ticket without calling a model. If the
planner is unavailable during normal creation, the form also saves a draft. These
tickets carry an explicit pending UI review, recorded in the event log. Spec lint
holds them in `draft` until a human opens the ticket, enters a visual direction or
confirms **No visual UI changes**, and saves. That decision is stored and audited;
the ticket then passes through the usual execution and review gates.

```powershell
python -m unittest tests.test_planner -v                 # no model, zero cost
```

Verified end-to-end against a credential-free mock endpoint: an epic ("calculator with a
CLI") planned into three children — two independent modules and a CLI blocked on both.
Under the SIM fleet the two modules ran in parallel (both `in_progress` in the same tick),
the epic never entered the build loop, and the CLI left `ready` only *after* both
dependencies reached `done` — dependency ordering enforced by the `dispatchable` view, not
by hand.

Clicking an epic card opens its **dependency graph** — an SVG DAG laid out by
longest-path layering: independent tickets stack in the left column, dependents sit one
column right of their deepest dependency, arrows point from a dependency to the ticket it
unblocks. Nodes are colored by live state (the modal polls, so during a run you watch the
wave move left to right: deps turn green, then the blocked ticket lights up); each node
click opens the full ticket detail.

### One click builds the whole epic

Each epic gets a card above the board with live progress (n/total done) and a **build epic
live** button: one click reserves every unfinished child and a fleet loop
(`POST /api/epic/build`) drives them all through the live backend — independent children
building *concurrently* in the execution pool, dependent ones waiting in `ready` until
their deps merge. This is the product loop end-to-end: state a goal, a planner writes the
tickets, a fleet ships them.

Verified credential-free (mock agents, git repo, $0): one `start_epic_build()` call took
all three children to `done` in 12s. The endpoint recorded **2 simultaneous builder
requests** (the modules were literally being built at once), the CLI queued only after
both deps' merges, and the merged `main` passes the full acceptance suite — the git log
even shows one module's build commit landing between the other's build and merge.

## Conflict-aware scheduling (parallelism without merge storms)

The dispatcher runs tickets in parallel but holds any ticket whose predicted file
footprint (`spec.files` plus explicit shared integration entrypoints) overlaps one already
in flight — disjoint work parallelizes, overlapping work serializes. A WIP limit
(`AGENT_TRACKER_WIP`, default 2) caps the pool; Codex has its own provider cap
(`AGENT_TRACKER_CODEX_WIP`, default 1).

```powershell
python scheduling_demo.py                              # in-memory Gantt, zero cost
python -m orchestrator.seed_sched                      # SCHED-A/B share core.py
$env:AGENT_TRACKER_WIP = "3"
python -m orchestrator.orchestrator                    # sim backend
```

Verified in the DB loop: with the WIP limit set high enough not to bind, SCHED-A and the
disjoint SCHED-C ran interleaved, while SCHED-B was held (`conflicts with SCHED-A on
core.py`) and dispatched only after SCHED-A reached `done` — provable in `transitions_log`
(A's `merge_completed` precedes B's `dispatched`). The predicate is one pure function in
`dispatcher.py`, so the demo, the tests, and the real loop can never disagree about the
schedule.

## Concurrent live builds (the tick loop no longer blocks)

The dispatcher decides *what* can run in parallel; the execution pool ([pool.py](orchestrator/pool.py))
lets it actually happen. The slow, DB-free steps — build, review, CI — run in background
workers instead of inline, so a tick can kick off several builds, collect finished ones,
and move on without blocking on any single agent. The tick thread stays the only writer
of ticket state: a worker just produces the effect and hands the result back, and the next
tick applies the transition through `transition_ticket()` exactly as before. In simulation
the executor is *inline* (steps finish in the same tick — runs are byte-for-byte unchanged);
in live it is a thread pool sized to the WIP limit, and disjoint tickets build at once.

The UI reflects this: several tickets' **▶ build live** runs can go concurrently (they share one
live pool), and **build epic live** runs a whole plan's children through it at once; a
simulated **Run** stays exclusive, since sim and live share the backend.

Live builds are also *watchable*: the OpenAI-compatible and Codex runners stream a play-by-play log
(`attempt-<n>-builder-log.md` — every tool call, result, and the final message) as it
works, and the ticket detail modal tails it while the build runs (cards pulse, the log
auto-scrolls). Verified credential-free: the log grew across five samples mid-build and
the detail API served it in flight. Claude CLI output is captured at exit.

```powershell
python -m unittest tests.test_pool tests.test_server_runs   # no agents, $0
```

Verified against the DB with a deliberately slow (still simulated) build step: three
disjoint tickets took **1.70s** through the old inline path (the three builds sum) and
**0.73s** through the thread pool (they overlap) — ~2 builds' worth of wall-clock saved,
all three reaching `done`. Fixed loop overhead is equal in both and cancels in the diff,
so the saving *is* the concurrency. Simulated runs are unaffected: the demo board still
ends 6 `done` + 1 `escalated`.

## CONTEXT.md — the fleet's memory of each project

Every project folder the fleet builds gets a `CONTEXT.md` at its root: the epic goal,
the **binding decisions from the planning interview**, a module map (which ticket built
which file and why), the gotchas the postmortem agent mined, **open known issues**, and
the build history. It is regenerated *from the tracker* (the DB stays the source of
truth) at planning time and after every merge or escalation — in git mode it's committed
on main, so every worktree inherits it.

Builders read it before touching code: the file is injected into the builder prompt
(truncated to ~3.5k chars), so an agent sent to fix a bug starts with the project's
architecture, decisions and known issues instead of a cold folder — and agents are told
never to edit it by hand (the fleet overwrites it).

```powershell
python -m unittest tests.test_context -v     # no model, $0
```

Verified credential-free end-to-end: planning seeded the file with the interview's
decisions (git-committed); after a one-click epic build it carried the full module map +
history; a follow-up bug ticket's builder prompt contained the decisions and module map;
and an escalated ticket appeared under *Known issues* for the next agent to see.

## The learning loop (the fleet gets stricter over time)

When a ticket ships, a postmortem mines it into KB entries (cited back to the ticket,
with a TTL) and *learned spec-lint rules*. A rule fires when a future ticket's file
footprint overlaps and the required KB entry isn't linked — so context won by one ticket
is carried forward, not relearned.

```powershell
python learning_demo.py                                # in-memory, zero cost
python -m orchestrator.migrate                         # adds lint_rules to an existing DB
python -m orchestrator.seed_learn sec1                 # a security ticket
python -m orchestrator.orchestrator                    # ships SEC-1 → learns rule-sec-1
python -m orchestrator.seed_learn sec2                 # touches auth.py, forgets the link
python -m orchestrator.orchestrator                    # SEC-2 HELD in draft by the learned rule
```

Verified in the DB: SEC-1 shipped and its postmortem wrote `kb://sec-1` + a rule
("tickets touching auth.py must link kb://sec-1"). SEC-2, touching `auth.py` without that
link, was held in draft — `spec lint FAILED: kb://sec-1 must be linked (learned from
SEC-1)` — and only shipped after its `spec.context` linked the entry. `mine()` is the
deterministic v1 of a postmortem agent; a real one would read the transcripts in `runs/`,
but the shape it returns (and all the persistence/enforcement wiring) stays identical.

## Workforce replay (CI for the fleet itself)

Before rolling out a prompt / model / reviewer change, replay a corpus of tickets
against the candidate config and diff the outcomes versus baseline. Because replay
drives the *real* `state_machine.apply()`, the transitions it exercises are the ones
production enforces.

```powershell
python replay_demo.py
```

The demo's candidate improves the builder (medium tickets ship in one attempt instead
of two) but tightens the reviewer (hard tickets get rejected until they run out of
attempts and escalate). The report surfaces the trap: total cost *drops* ($0.60 →
$0.58), yet the gate blocks the rollout because pass rate fell 100% → 67% — the cheaper
total is an artifact of tickets escalating instead of shipping. The rollout gate refuses
any config that escalates a ticket the baseline shipped or lowers the pass rate.

## Marketplace dispatch (builders bid; calibration is reputation)

Instead of assigning tickets top-down, publish a ready ticket and let builders bid. The
auctioneer awards the lowest *reputation-adjusted* cost — an agent that habitually
underbids gets its quotes inflated by its record — and updates the winner's reputation
from actual-vs-bid after the ticket ships.

The human can also **pin a specific agent to a ticket**: open any `draft` (or
`escalated`) ticket — epic children start in draft — and pick the agent in the gate
form's *agent* select. The pin is stored in the human-owned spec zone (`spec.agent`,
audited like any spec edit), shows as a `→ agent` badge on the card, and **outranks the
marketplace auction and the default dispatch** at ready→queued. An unpinned select
("auto") restores normal dispatch; a pin naming a deleted agent falls back gracefully
instead of wedging.

New agents don't have to be trusted on paperwork either: the **cal** button next to each
agent runs one small fixed benchmark build (implement `clamp()` against a failing test)
through the *exact* dispatch path a real ticket takes — same runner, per-agent endpoint
and key resolution — grades it, and seeds the agent's `true_cost` from the **measured**
spend (medium/hard scaled 2.5×/6×, floored at $0.01 so a free local agent still bids).
A failed benchmark is flagged with ✗ and leaves the hand-entered profile untouched;
optimism resets to 1.0 on success because a measurement isn't a promise. Calibrating a
real endpoint spends a little of its budget (confirm dialog); the run's play-by-play
lands in `runs/cal-<agent>/` like any build. Verified credential-free: a mock agent
registered with an absurd $9.99 profile was re-seeded to the measured $0.01/$0.025/$0.06.

The **Cost analytics** panel shows the actuals behind those reputations, straight from
`spend_ledger`: total spend and **$ per shipped ticket**, the builder-vs-reviewer split
(every ledger row now carries a `role` — existing DBs: `python -m orchestrator.migrate`),
per-agent spend with shipped/worked counts, and the five spendiest tickets (an escalated
budget blowup glows orange at the top). Click a ticket row to open its detail.

```powershell
python marketplace_demo.py                              # in-memory, zero cost
python -m orchestrator.seed_agents                      # ace / gambler / plodder
python -m orchestrator.seed_market
$env:AGENT_TRACKER_MARKET = "1"; $env:AGENT_TRACKER_WIP = "1"
python -m orchestrator.orchestrator
```

Verified in the DB: the `gambler` (bids 30% of its real cost) won the first medium
ticket on a $0.06 bid, overran to $0.20, and its reputation jumped to 2.167. Every
auction after that discounted its bids and routed to `ace` — one lesson, persisted in
`agents.reputation`, and the fleet stopped overpaying. The in-memory demo runs the same
logic over a longer stream: calibrated dispatch spends ~27% less than cheapest-bid for
the same tickets shipped.

## Where the invariants live

- **Agents propose, rails decide** — `allowed_transitions.actor` + the `tickets_guard`
  trigger: only `transition_ticket()` may change `state` or the `execution` zone, and
  only CI identities can fire `checks_passed` / `merge_completed`.
- **Board and event log can never disagree** — the state update, transition log, and
  outbox event are one transaction inside `transition_ticket()`.
- **The ticket is the prompt** — `workers.render_prompt()` builds the builder's entire
  world from spec + acceptance + review notes; nothing else goes in.
- **Budgets are hard stops** — `record_spend()` returns true when any cap is blown; the
  orchestrator fires `budget_exhausted`, and every active state has that exit.
- **Irreversible needs a human** — a CHECK constraint rejects risky tickets without a
  required `human_approval` acceptance item, and the approval guard reads a
  `human.signoff` event (humans can't write the system-owned execution zone either).

## Graduating from simulation

1. Replace `workers.build()` with `spawn_real_builder()` (Claude Agent SDK, per-ticket
   git worktree as `cwd` — sketch is in the docstring).
2. Replace `rails.run_checks()` with a webhook receiver for GitHub Actions; CI calls
   `transition_ticket()` with its own `ci:*` service identity.
3. Replace the reviewer sim with a second SDK agent on a different model.
4. Add the outbox relay (poll `events where published_at is null`) when something needs
   to subscribe — the UI, a digest bot, the KB pipeline.
