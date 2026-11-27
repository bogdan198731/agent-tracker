"""The v1 orchestrator loop: Postgres-backed, one process, no queues.

    pip install "psycopg[binary]"
    docker compose up -d          # Postgres with schema.sql auto-applied
    python -m orchestrator.seed   # three demo tickets (simulated workers)
    python -m orchestrator.orchestrator

Each tick sweeps the board and advances every ticket whose next step is owned
by the system, the workers, or CI. All state changes go through
transition_ticket() in SQL — this process holds no state. Escalated tickets
wait for a human (resolve via psql, see README).

The effect-producing steps (build, CI, review, merge) are delegated to a
backend (orchestrator/backends.py). Default is simulation. Set
AGENT_TRACKER_LIVE=1 to spawn REAL Claude workers in a git worktree on
toyrepo/ — seed a live-shaped ticket first: python -m orchestrator.seed_live.
"""

from __future__ import annotations

import json
import os
import sys
import time

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    raise SystemExit('the DB-backed orchestrator needs: pip install "psycopg[binary]"')

from . import (agent_profiles, backends, blockers, cancellation, context, dispatcher,
               marketplace, pool, postmortem, rails, runners, sandbox, test_author)

DSN = os.environ.get("AGENT_TRACKER_DSN", "postgresql://agent:agent@localhost:5433/tracker")
LIVE = os.environ.get("AGENT_TRACKER_LIVE") == "1"
MARKET = os.environ.get("AGENT_TRACKER_MARKET") == "1"
BACKEND = backends.select(LIVE)
# The slow, DB-free steps (build/review/CI) run through this pool: inline in sim
# (tick-by-tick behavior unchanged), a WIP-sized thread pool in live so disjoint
# tickets build concurrently instead of one at a time.
POOL = pool.select(LIVE, dispatcher.WIP_LIMIT)
MAX_RECOVERY_CYCLES = max(0, int(os.environ.get("AGENT_TRACKER_RECOVERY_CYCLES", "3")))
# Transient provider failures (timeouts, 429/5xx, connection resets) retry on this
# cap, separate from budget.attempts: an attempt is work that was built and judged
# by CI/review, not a network blip. Spend is still metered, so the ticket budget
# bounds the retry loop even when a provider flaps.
MAX_INFRA_RETRIES = max(0, int(os.environ.get("AGENT_TRACKER_INFRA_RETRIES", "3")))

WAITING_ON_OTHERS = ["done", "abandoned", "escalated"]
_HELD_NOTICES: set[tuple[str, str]] = set()
_LINT_NOTICES: set[tuple] = set()


def load_lint_rules(cur) -> list[dict]:
    """Rules the postmortem loop has learned from shipped tickets."""
    cur.execute("select id, description, match_files, require_kb, source_ticket from lint_rules")
    return [dict(r) for r in cur.fetchall()]


def run_auction(cur, t: dict) -> dict:
    """Marketplace dispatch (section 8.1): builders bid, the auctioneer awards by
    reputation-adjusted cost. Returns the execution routing for the winner."""
    difficulty = (t["spec"] or {}).get("difficulty", "medium")
    cur.execute("""select id, model, reputation, specialty, hooks from agents
                   where active and role = 'builder'""")
    agents = [dict(r) for r in cur.fetchall()]
    reps, truth, models, endpoints, bids = {}, {}, {}, {}, []
    profiles = {a["id"]: agent_profiles.route_fields(a) for a in agents}
    for a in agents:
        r = a["reputation"] or {}  # doubles as the agent config blob (bidding + endpoint)
        cost = (r.get("true_cost") or {}).get(difficulty, 2.5)
        reps[a["id"]] = r.get("rep", marketplace.NEUTRAL_REPUTATION)
        truth[a["id"]], models[a["id"]] = cost, a["model"]
        endpoints[a["id"]] = {"base": r.get("base_url"), "price": r.get("price_per_mtok")}
        bids.append(marketplace.Bid(a["id"], round(cost * r.get("optimism", 1.0), 3),
                                    min(1.0, r.get("optimism", 1.0)), f"handle {difficulty}"))
    if not bids:  # no registered agents — fall back to default (single) dispatch
        return BACKEND.dispatch_routing(t)
    winner = marketplace.award(bids, reps, "calibrated")
    print(f"  [{t['id']}] auction ({difficulty}): "
          + ", ".join(f"{b.agent_id} ${b.est_cost:.3f}" for b in bids)
          + f"  -> {winner.agent_id}")
    cur.execute("""insert into events (ticket_id, kind, payload, actor)
                   values (%s, 'bid.awarded', %s::jsonb, 'system:auctioneer')""",
                (t["id"], json.dumps({"winner": winner.agent_id, "bid": winner.est_cost,
                                      "bidders": [b.agent_id for b in bids]})))
    routing = {"assignee": winner.agent_id, "model": models[winner.agent_id],
               "bid_est": winner.est_cost, "sim_actual": truth[winner.agent_id],
               "difficulty": difficulty, **profiles[winner.agent_id]}
    if endpoints[winner.agent_id].get("base"):  # non-Claude agent with its own endpoint
        routing["endpoint"] = endpoints[winner.agent_id]
    return routing


def pinned_routing(cur, t: dict) -> dict | None:
    """A human-pinned agent (spec.agent, set at the draft/escalated gates) overrides
    both the auction and the default dispatch — the human outranks the market.
    Unknown or inactive pins fall back to normal dispatch instead of wedging."""
    aid = (t["spec"] or {}).get("agent")
    if not aid:
        return None
    cur.execute("""select id, model, reputation, specialty, hooks from agents
                   where id = %s and active""", (aid,))
    a = cur.fetchone()
    if a is None:
        print(f"  [{t['id']}] pinned agent '{aid}' is not registered/active — normal dispatch")
        return None
    rep = a["reputation"] or {}
    routing = {"assignee": a["id"], "model": a["model"], "pinned": True,
               "difficulty": (t["spec"] or {}).get("difficulty", "medium"),
               **agent_profiles.route_fields(a)}
    if rep.get("base_url"):  # the agent's own endpoint travels with the ticket
        routing["endpoint"] = {"base": rep.get("base_url"), "price": rep.get("price_per_mtok")}
    print(f"  [{t['id']}] dispatch pinned by human -> {aid}")
    return routing


def provider_failover_routes(cur, t: dict, routing: dict,
                             roles: tuple[str, ...] = ("builder",)) -> list[dict]:
    """Active agents on other providers, cheapest calibrated route first."""
    current_provider = runners.provider_key(routing.get("model"), routing.get("endpoint"))
    current_agent = routing.get("assignee")
    difficulty = (t.get("spec") or {}).get("difficulty", "medium")
    cur.execute(
        "select id, model, reputation, specialty, hooks from agents where active and role = any(%s)",
        (list(roles),),
    )
    candidates = []
    for row in cur.fetchall():
        agent = dict(row)
        rep = agent.get("reputation") or {}
        candidate_endpoint = ({"base": rep.get("base_url"),
                               "price": rep.get("price_per_mtok")}
                              if rep.get("base_url") else {})
        provider = runners.provider_key(agent.get("model"), candidate_endpoint)
        if agent.get("id") == current_agent or provider == current_provider:
            continue
        cost = float((rep.get("true_cost") or {}).get(difficulty, 2.5))
        score = cost * float(rep.get("optimism", 1.0)) * float(
            rep.get("rep", marketplace.NEUTRAL_REPUTATION))
        route = {"agent_id": agent["id"], "model": agent["model"],
                 **agent_profiles.route_fields(agent)}
        if candidate_endpoint:
            route["endpoint"] = candidate_endpoint
        candidates.append((score, agent["id"], route))
    # One route per quota boundary prevents retrying several models against one
    # exhausted account; OpenAI-compatible endpoints are separated by host.
    out, seen = [], set()
    for _, _, route in sorted(candidates):
        provider = runners.provider_key(route["model"], route.get("endpoint"))
        if provider not in seen:
            seen.add(provider)
            out.append(route)
    return out


def record_provider_failover(cur, ticket_id: str | None, result: dict) -> None:
    failover = result.get("provider_failover")
    if not failover:
        return
    cur.execute(
        """insert into events (ticket_id, kind, payload, actor)
           values (%s, 'provider.failover', %s::jsonb, 'system:provider-router')""",
        (ticket_id, json.dumps(failover)),
    )


def record_failed_spend(cur, ticket_id: str, attempt: int, error: BaseException,
                        role: str = "builder") -> bool:
    """Meter an agent step that failed. A crashed or out-of-turns run still spent
    tokens, money and time; without this a loop of failing runs shows $0 and never
    reaches the budget cap. Runners attach what they know as attributes. Returns
    whether the ticket's budget is now exhausted."""
    if not any(hasattr(error, key) for key in ("tokens", "usd", "seconds")):
        return False
    cur.execute("select record_spend(%s, %s, %s::bigint, %s::numeric, %s::int, %s)",
                (ticket_id, attempt, int(getattr(error, "tokens", 0) or 0),
                 float(getattr(error, "usd", 0) or 0.0),
                 max(0, round(float(getattr(error, "seconds", 0) or 0))), role))
    return bool(cur.fetchone()["record_spend"])


def update_agent_reputation(cur, t: dict) -> None:
    """After a marketplace ticket ships, move the winner's reputation toward the
    realized actual/bid ratio — the fleet's calibration learns from every ticket."""
    ex = t["execution"]
    agent_id, bid = ex.get("assignee"), ex.get("bid_est")
    if not agent_id or bid is None:
        return
    # Mirror record_spend()'s enforcement window: a human-resolved requeue is a new
    # authorized run with a fresh auction, so the current winner's actual/bid ratio
    # must not absorb spend from a previous run (possibly a previous winner's).
    cur.execute(
        """select coalesce(sum(usd), 0) as spent
           from spend_ledger
           where ticket_id = %s
             and recorded_at >= coalesce(
               (select max(created_at) from events
                where ticket_id = %s
                  and kind = 'ticket.state_changed'
                  and payload ->> 'trigger' = 'human_resolved'),
               '-infinity'::timestamptz)""",
        (t["id"], t["id"]))
    actual = float(cur.fetchone()["spent"])
    cur.execute("select reputation from agents where id = %s for update", (agent_id,))
    row = cur.fetchone()
    if row is None:
        return
    rep_json = row["reputation"] or {}
    old = rep_json.get("rep", marketplace.NEUTRAL_REPUTATION)
    rep_json["rep"] = marketplace.update_reputation(old, bid, actual)
    cur.execute("update agents set reputation = %s::jsonb where id = %s",
                (json.dumps(rep_json), agent_id))
    print(f"  [{t['id']}] reputation: {agent_id} {old} -> {rep_json['rep']} "
          f"(bid ${bid:.3f}, actual ${actual:.2f})")


def run_postmortem(cur, t: dict) -> None:
    """Mine a shipped ticket into KB entries + learned lint rules (section 8.4).
    The design's 'spawn postmortem agent' side effect of merge_completed."""
    learned = postmortem.mine(
        t, attempts=t["execution"].get("attempt", 1),
        feedback=t["execution"].get("feedback"))
    for e in learned["kb_entries"]:
        cur.execute(
            """insert into kb_entries (id, title, body, source_ticket, expires_at)
               values (%s, %s, %s, %s, now() + make_interval(days => %s))
               on conflict (id) do nothing""",
            (e["id"], e["title"], e["body"], e["source_ticket"], e["ttl_days"]))
    for r in learned["lint_rules"]:
        cur.execute(
            """insert into lint_rules (id, description, match_files, require_kb, source_ticket)
               values (%s, %s, %s, %s, %s) on conflict (id) do nothing""",
            (r["id"], r["description"], r["match_files"], r["require_kb"], r["source_ticket"]))
    if learned["kb_entries"] or learned["lint_rules"]:
        rule_note = f", +{len(learned['lint_rules'])} lint rule(s)" if learned["lint_rules"] else ""
        print(f"  [{t['id']}] postmortem: +{len(learned['kb_entries'])} KB entry(s){rule_note}")
    cur.execute(
        """insert into events (ticket_id, kind, payload, actor)
           values (%s, 'kb.entry_added', %s::jsonb, 'agent:postmortem-1')""",
        (t["id"], json.dumps({"kb": [e["id"] for e in learned["kb_entries"]],
                              "rules": [r["id"] for r in learned["lint_rules"]]})))


# The pumped step a human stop must interrupt, and the legal route to the human
# gate from each stoppable state (mirroring the crash routes those states use).
_STOP_PHASES = {"in_progress": "build", "verifying": "checks",
                "in_review": "review", "blocked": "recovery"}
_STOP_ROUTES = {"in_progress": ("needs_human", None),  # actor filled with assignee
                "verifying": ("checks_failed_exhausted", "ci:local-runner"),
                "in_review": ("review_flagged", "agent:reviewer-1"),
                "blocked": ("triage_escalated", "agent:triage-1")}


def stop_requested(cur, t: dict) -> bool:
    """A human clicked stop after this run's worker was spawned. The event is the
    durable cross-process signal (a UI stop reaches a CLI-owned build); a fresh
    worker_spawned after a requeue consumes older stops."""
    cur.execute(
        """select max(seq) filter (where kind = 'human.stop_requested') as stop_seq,
                  max(seq) filter (where kind = 'ticket.state_changed'
                                   and payload ->> 'trigger' = 'worker_spawned') as spawn_seq
           from events where ticket_id = %s""",
        (t["id"],))
    row = cur.fetchone()
    return row["stop_seq"] is not None and row["stop_seq"] > (row["spawn_seq"] or 0)


def remaining_budget(cur, t: dict) -> dict:
    """Wall-clock seconds and tokens left in the current enforcement window
    (same window as record_spend: work since the latest human requeue)."""
    cur.execute(
        """select coalesce(sum(wall_clock_seconds), 0) as secs,
                  coalesce(sum(tokens), 0) as toks
           from spend_ledger
           where ticket_id = %s
             and recorded_at >= coalesce(
               (select max(created_at) from events
                where ticket_id = %s
                  and kind = 'ticket.state_changed'
                  and payload ->> 'trigger' = 'human_resolved'),
               '-infinity'::timestamptz)""",
        (t["id"], t["id"]))
    row = cur.fetchone()
    budget = t.get("budget") or {}
    return {
        "seconds": max(0, int(budget.get("wall_clock_minutes") or 0) * 60 - int(row["secs"])),
        "tokens": max(0, int(budget.get("tokens") or 0) - int(row["toks"])),
    }


def gate_copy(t: dict) -> dict:
    """A copy of the ticket whose gate also holds the assigned agent's hooks and the
    QA agent's acceptance tests. The stored contract itself is never rewritten."""
    return with_gates(dict(t))


def with_gates(job_ticket: dict) -> dict:
    return test_author.apply(agent_profiles.apply_hooks(job_ticket))


def prepare_job(cur, job_ticket: dict) -> None:
    """Everything a worker's ticket copy needs from the tick thread: the budget
    that is left, and the assigned agent's hooks and authored tests in its gate."""
    attach_remaining_budget(cur, job_ticket)
    with_gates(job_ticket)


def qa_route(cur) -> dict | None:
    """A registered, active QA-type agent writes acceptance tests when there is one."""
    cur.execute("""select id, model, reputation from agents
                   where active and specialty = 'qa' order by id limit 1""")
    row = cur.fetchone()
    if row is None:
        return None
    rep = row["reputation"] or {}
    route = {"agent_id": row["id"], "model": row["model"]}
    if rep.get("base_url"):
        route["endpoint"] = {"base": rep["base_url"], "price": rep.get("price_per_mtok")}
    return route


def prepare_tester(cur, job_ticket: dict) -> None:
    prepare_job(cur, job_ticket)
    job_ticket["execution"]["tester_route"] = qa_route(cur)


def record_authored_tests(cur, t: dict, attempt: int, phase: str, outcome) -> dict:
    """Meter the QA run and log what it produced. Returns the execution.tests record.
    A failed QA run never blocks the build: it is recorded as skipped, visibly."""
    tid = t["id"]
    if phase == "error":
        record_failed_spend(cur, tid, attempt, outcome, "tester")
        record = test_author.skipped(t, outcome)
        kind, payload, actor = "ticket.tests_skipped", {"reason": record["skipped"]}, "agent:qa"
    else:
        record_provider_failover(cur, tid, outcome)
        cur.execute("select record_spend(%s, %s, %s::bigint, %s::numeric, %s::int, 'tester')",
                    (tid, attempt, int(outcome.get("tokens") or 0), float(outcome.get("usd") or 0),
                     max(0, round(float(outcome.get("seconds") or 0)))))
        cur.fetchone()   # over budget is enforced by the build step that follows
        record = outcome["record"]
        kind, actor = "ticket.tests_authored", f"agent:{record.get('agent') or 'qa'}"
        payload = {"files": [item["path"] for item in record["files"]],
                   "command": record["command"], "red_before_build": record["red_before_build"],
                   "discarded": record.get("discarded") or [], "model": record.get("model"),
                   **({"note": record["note"]} if record.get("note") else {})}
    cur.execute("insert into events (ticket_id, kind, payload, actor) values (%s, %s, %s::jsonb, %s)",
                (tid, kind, json.dumps(payload), actor))
    print(f"  [{tid}] {kind}: {payload.get('reason') or ', '.join(payload['files'])}")
    return record


def attach_remaining_budget(cur, job_ticket: dict) -> None:
    """Give the runner the budget that is actually left, so a step's timeout can
    shrink to fit instead of overshooting the ticket's wall-clock cap by a whole
    flat step timeout. Set on the pool's copy only — workers never touch the DB,
    and the execution zone in the DB changes only via transition_ticket()."""
    job_ticket["execution"] = {**(job_ticket.get("execution") or {}),
                               "budget_remaining": remaining_budget(cur, job_ticket)}


def dead_dependencies(cur, t: dict) -> list[str]:
    """Dependencies that can never complete. The dispatchable view waits for every
    blocked_by ticket to reach 'done'; an abandoned dependency never will, so its
    dependents would sit at the dispatch gate forever with no signal to anyone."""
    deps = [d for d in ((t.get("links") or {}).get("blocked_by") or []) if d]
    if not deps:
        return []
    cur.execute("select id from tickets where id = any(%s) and state = 'abandoned'",
                (deps,))
    return sorted(r["id"] for r in cur.fetchall())


def inflight_footprints(cur, exclude_id: str) -> list[tuple[str, set[str]]]:
    """Every active ticket's predicted file footprint — the dispatcher's view of
    what the fleet is currently touching. Read within the tick's transaction, so
    tickets dispatched earlier in the same sweep are already visible here."""
    cur.execute(
        "select id, spec from tickets where state::text = any(%s) and id <> %s",
        (list(dispatcher.ACTIVE_STATES), exclude_id),
    )
    return [(r["id"], dispatcher.footprint({"spec": r["spec"] or {}}))
            for r in cur.fetchall()]


def transition(cur, ticket_id: str, trigger: str, actor: str, payload: dict | None = None) -> str:
    cur.execute(
        "select transition_ticket(%s, %s, %s, %s::jsonb)",
        (ticket_id, trigger, actor, json.dumps(payload or {})),
    )
    new_state = cur.fetchone()["transition_ticket"]
    print(f"  [{ticket_id}] -> {new_state:12s} {trigger} ({actor})")
    return new_state


def sweep_abandoned(cur) -> int:
    """Perform the abandon side effect exactly once per abandoned ticket:
    archive its sandbox (tag the branch head, remove worktree + branch) and log
    it. The sandbox.archived event is the idempotency marker — execution is
    frozen in terminal states, so the outbox carries the fact instead. Also
    self-heals sandboxes leaked by abandons that predate this sweep."""
    cur.execute("""select t.id, t.spec from tickets t
                   where t.state = 'abandoned' and not exists
                     (select 1 from events e
                      where e.ticket_id = t.id and e.kind = 'sandbox.archived')""")
    swept = 0
    for t in [dict(r) for r in cur.fetchall()]:
        try:
            tag = sandbox.archive(t)
        except Exception as e:  # noqa: BLE001 — a stuck archive must not wedge the loop
            print(f"  [{t['id']}] sandbox archive failed: {e}")
            continue
        cur.execute("""insert into events (ticket_id, kind, payload, actor)
                       values (%s, 'sandbox.archived', %s::jsonb, 'system:janitor')""",
                    (t["id"], json.dumps({"tag": tag})))
        if tag:
            print(f"  [{t['id']}] sandbox archived as {tag}")
        swept += 1
    return swept


def tick(conn) -> int:
    """One sweep of the board. Returns how many transitions were performed."""
    moves = 0
    with conn.cursor(row_factory=dict_row) as cur:
        # Simulation must never consume real work: a ticket that targets a real
        # folder (spec.repo) is only advanced by the LIVE backend. Without this, a
        # sim Run "ships" repo tickets green while producing zero files.
        real_guard = "" if BACKEND.live else " and (spec->>'repo') is null"
        cur.execute(
            "select * from tickets where state::text != all(%s) and type <> 'epic'"
            + real_guard + " order by priority, created_at",
            (WAITING_ON_OTHERS,),
        )
        for t in cur.fetchall():
            moves += advance(cur, t)
        moves += sweep_abandoned(cur)   # abandon side effects; not idle if it worked
        conn.commit()
    return moves


def _with_feedback(execution: dict, entry: str) -> list[str]:
    """Append CI/review feedback to the list carried in the execution zone, so the
    next build (which reloads the ticket fresh from the DB) sees it. jsonb `||`
    replaces the whole key, so we pass the full updated list back."""
    return (execution.get("feedback") or []) + [entry]


def _pump(t: dict, phase: str, fn, prepare=None) -> tuple[str, object]:
    """Drive a slow backend step through POOL without blocking the tick.

    Returns ('running', None) while work is in flight, ('done', result) once it
    finishes, or ('error', exc) if it raised. The step runs on a copy of the ticket
    (workers never touch the DB); the caller applies the resulting transition. In sim
    the pool is inline, so this collapses to a same-tick call and behavior is unchanged.
    `prepare` runs once on the copy just before submit — the tick thread's chance to
    attach DB-derived facts (e.g. remaining budget) the DB-free worker may not read.
    """
    key = (t["id"], t["execution"].get("attempt", 1), phase)
    if POOL.status(key) == "absent":
        job_ticket = dict(t)
        if prepare:
            prepare(job_ticket)
        POOL.submit(key, fn, job_ticket)
    if POOL.status(key) == "running":
        return "running", None
    try:
        return "done", POOL.take(key)
    except Exception as e:  # noqa: BLE001 — a crashed agent shouldn't wedge the loop
        return "error", e


def advance(cur, t: dict) -> int:
    """Advance one ticket by at most one transition. Guards run here (in code);
    transition_ticket() re-checks legality and actor kind in SQL."""
    state, tid = t["state"], t["id"]
    execution = t["execution"]
    attempt = execution.get("attempt", 1)
    max_attempts = t["budget"].get("attempts", 3)

    # Before the dispatch gate, check the ticket can still get through it at all:
    # a dependency abandoned by a human will never be 'done', so waiting is forever.
    # Only a human may decide what happens next — escalate to the human gate.
    if state in ("draft", "ready"):
        dead = dead_dependencies(cur, t)
        if dead:
            transition(cur, tid, "dependency_abandoned", "system:dependency-sweep",
                       {"note": "dependency " + ", ".join(dead) + " was abandoned and "
                                "can never complete. Save & re-queue drops the dead "
                                "link(s); or abandon this ticket too."})
            return 1

    # A human may stop in-flight agent work. The event is the durable signal; the
    # local cancel kills any runner THIS process owns so the stop lands fast. The
    # step's pending result is discarded — the sandbox worktree keeps the work and
    # is frozen for the human gate; the step's spend was already metered.
    if state in _STOP_PHASES and stop_requested(cur, t):
        cancellation.cancel(tid)
        key = (tid, attempt, _STOP_PHASES[state])
        if POOL.status(key) == "running":
            return 0                      # the kill errors the step out shortly
        if POOL.status(key) == "ready":
            try:
                POOL.take(key)            # discard — killed runners raise here
            except Exception:  # noqa: BLE001
                pass
        trigger, actor = _STOP_ROUTES[state]
        actor = actor or f"agent:{execution.get('assignee', 'builder')}"
        cancellation.clear(tid)
        transition(cur, tid, trigger, actor,
                   {"execution": {"human_stopped": True, "resume_sandbox": True,
                                  "recovery_issue":
                                  "Stopped by a human while " +
                                  state.replace("_", " ") +
                                  "; the sandbox is preserved as-is."},
                    "note": "stopped by human"})
        return 1

    if state == "draft":
        problems = rails.spec_lint(t) + rails.check_learned_rules(t, load_lint_rules(cur))
        if problems:
            key = (tid, tuple(problems))
            if key not in _LINT_NOTICES:          # log each distinct failure once
                _LINT_NOTICES.add(key)
                print(f"  [{tid}] spec lint FAILED: {problems} (stays in draft)")
                # The event log is the API: "why is this ticket stuck in draft"
                # must be answerable from the board, not from a terminal scrollback.
                cur.execute(
                    """insert into events (ticket_id, kind, payload, actor)
                       values (%s, 'ticket.lint_failed', %s::jsonb, 'system:spec-lint')""",
                    (tid, json.dumps({"problems": problems})))
            return 0
        transition(cur, tid, "spec_lint_passed", "system:spec-lint")

    elif state == "ready":
        cur.execute("select 1 from dispatchable where id = %s", (tid,))
        if cur.fetchone() is None:
            return 0  # dependencies still open — stays ready
        ok, why = dispatcher.may_dispatch(
            dispatcher.footprint(t), inflight_footprints(cur, tid), dispatcher.WIP_LIMIT)
        if not ok:
            if (tid, why) not in _HELD_NOTICES:      # log each hold reason once
                _HELD_NOTICES.add((tid, why))
                print(f"  [{tid}] held by dispatcher: {why}")
                # Same auditability rule as lint: a hold ("conflicts with TCK-7 on
                # app.py", "WIP full") is a dispatch decision — event-log it.
                cur.execute(
                    """insert into events (ticket_id, kind, payload, actor)
                       values (%s, 'ticket.dispatch_held', %s::jsonb, 'system:dispatcher')""",
                    (tid, json.dumps({"reason": why})))
            return 0
        routing = pinned_routing(cur, t) or (
            run_auction(cur, t) if MARKET else BACKEND.dispatch_routing(t))
        if BACKEND.live:
            routing["provider_fallbacks"] = provider_failover_routes(cur, t, routing)
        transition(cur, tid, "dispatched", "system:dispatcher", {"execution": routing})

    elif state == "queued":
        # Live git tickets first get acceptance tests from a separate QA agent. That
        # run spans ticks, so the sandbox is prepared only once, before it starts.
        live = getattr(BACKEND, "live", False)
        write_tests = live and test_author.needed(t)
        if not write_tests or POOL.status((tid, attempt, "tests")) == "absent":
            try:
                BACKEND.prepare_sandbox(gate_copy(t))  # worktree (live) / no-op (sim)
            except sandbox.PreflightFailed as e:
                # This is an operator-owned environment gate, not a repository
                # defect. A recovery worker has the same environment and would only
                # spend tokens to rediscover the identical failure.
                detail = str(e)
                evidence = blockers.evidence("preflight", detail)
                cur.execute(
                    """insert into events (ticket_id, kind, payload, actor)
                       values (%s, 'ticket.preflight_failed', %s::jsonb,
                               'system:preflight')""",
                    (tid, json.dumps({"fingerprint": evidence["last_blocker_fingerprint"],
                                      "code": getattr(e, "code", "environment_preflight"),
                                      "failures": e.failures})),
                )
                transition(cur, tid, "sandbox_failed", "system:preflight",
                           {"execution": {**evidence, "recovery_issue": detail,
                                           "failure_code": getattr(
                                               e, "code", "environment_preflight"),
                                           "nonrecoverable_blocker": True,
                                           "resume_sandbox": True},
                            "note": "environment preflight failed before agent dispatch"})
                return 1
            except Exception as e:  # a doomed prepare must escalate, not wedge the queue
                transition(cur, tid, "sandbox_failed", "system:orchestrator",
                           {"note": f"sandbox prepare failed: {e}"})
                return 1
        tests_update = {}
        if write_tests:
            phase, outcome = _pump(t, "tests", BACKEND.author_tests,
                                   prepare=lambda jt: prepare_tester(cur, jt))
            if phase == "running":
                return 0                  # the QA agent is still writing tests
            tests_update = {"tests": record_authored_tests(cur, t, attempt, phase, outcome)}
        elif live:
            test_author.enforce(t)        # a fresh worktree gets the recorded tests back
        # A fresh worktree discards stale feedback. A resumed conflicted/repaired
        # worktree keeps its concrete escalation evidence so the next agent knows
        # why the preserved sandbox needs attention before setup and CI run again.
        resumed = bool(execution.get("resume_sandbox"))
        feedback = list(execution.get("feedback") or []) if resumed else []
        if resumed and execution.get("recovery_issue"):
            feedback.append(execution["recovery_issue"])
        transition(cur, tid, "worker_spawned", "system:orchestrator",
                   {"execution": {"attempt": attempt, "feedback": feedback,
                                  "resume_sandbox": False, "recovery_cycles": 0,
                                  "infra_retries": 0, "human_stopped": False,
                                  "recovery_issue": None, "recovery_notes": None,
                                  "last_rejection": None, "repeat_rejection": False,
                                  **blockers.cleared(),
                                  **tests_update}})

    elif state == "in_progress":
        phase, result = _pump(t, "build", BACKEND.build,
                              prepare=lambda jt: prepare_job(cur, jt))
        if phase == "running":
            return 0                      # agent still working (off-thread); collect later
        if phase == "error":
            from . import codex_live
            if record_failed_spend(cur, tid, attempt, result):
                transition(cur, tid, "budget_exhausted", "system:budget-guard",
                           {"note": f"builder failed after exhausting budget: {result}"})
                return 1
            if codex_live.retryable(result):
                # An infra blip must not consume budget.attempts — those are for
                # work that reached CI/review. Transient failures retry on their
                # own small cap; the spend recorded above still meters the loop.
                infra_retries = int(execution.get("infra_retries") or 0)
                if infra_retries < MAX_INFRA_RETRIES:
                    transition(cur, tid, "worker_failed_retry", "system:orchestrator",
                               {"execution": {
                                   "infra_retries": infra_retries + 1,
                                   "feedback": _with_feedback(
                                       execution, f"Transient provider failure: {result}"),
                               }, "note": (f"transient failure {infra_retries + 1}/"
                                           f"{MAX_INFRA_RETRIES}; retrying without "
                                           f"consuming an attempt: {result}")})
                else:
                    transition(cur, tid, "worker_failed_exhausted", "system:orchestrator",
                               {"execution": {"recovery_issue":
                                              f"Builder hit {infra_retries + 1} consecutive "
                                              f"transient provider failures on attempt "
                                              f"{attempt}: {result}"},
                                "note": (f"transient provider failures exhausted on "
                                         f"attempt {attempt}: {result}")})
                return 1
            denials = getattr(result, "denials", None)
            if denials:
                # A permission/spec defect, not a crash. recovery_issue stays unset
                # so the blocked branch escalates straight to a human: a recovery
                # agent runs with the same grants and would be denied identically.
                # The denied calls ride along as feedback for the next attempt.
                transition(cur, tid, "needs_human", f"agent:{execution.get('assignee', 'builder')}",
                           {"execution": {"resume_sandbox": True,
                                          "recovery_issue": None,
                                          "feedback": _with_feedback(execution, str(result))},
                            "note": (f"builder blocked by tool permissions "
                                     f"({len(denials)} denied call(s)); see feedback")})
                return 1
            transition(cur, tid, "needs_human", f"agent:{execution.get('assignee', 'builder')}",
                       {"execution": {"resume_sandbox": True,
                                      "recovery_issue": f"Builder crashed: {result}"},
                        "note": f"builder crashed: {result}"})
            return 1
        print(f"  [{tid}] builder: {result['note']}")
        record_provider_failover(cur, tid, result)
        cur.execute("select record_spend(%s, %s, %s::bigint, %s::numeric, %s::int)",
                    (tid, attempt, result["tokens"], result["usd"],
                     max(0, round(result.get("seconds", 0)))))
        if cur.fetchone()["record_spend"]:  # budget guard says stop
            transition(cur, tid, "budget_exhausted", "system:budget-guard")
        else:
            run_meta = {k: result[k] for k in
                        ("seconds", "queue_seconds", "token_usage", "model", "cli_version")
                        if k in result}
            execution_update = {
                           "actual_files": result.get("changed_files", []),
                           "no_change": not result["diff_nonempty"],
                           # the builder ran out of turns and the harness committed its
                           # edits: the reviewer then needs an explicit approval
                           "incomplete_build": bool(result.get("incomplete")),
                           "last_run": run_meta,
                           # a completed build proves the provider works again —
                           # the next attempt gets a fresh transient-retry budget
                           "infra_retries": 0,
                       }
            failover = result.get("provider_failover")
            if failover:
                selected = failover["to"]
                execution_update.update({
                    "assignee": selected.get("agent_id"),
                    "model": selected.get("model"),
                    "endpoint": selected.get("endpoint") or {},
                    "provider_fallbacks": failover.get("remaining") or [],
                })
                if "hooks" in selected:  # a registered agent built: its gates apply from here on
                    execution_update.update(specialty=selected.get("specialty"),
                                            hooks=selected["hooks"])
            transition(cur, tid, "verification_requested",
                       f"agent:{execution_update.get('assignee') or execution['assignee']}",
                       {"execution": execution_update,
                        "note": ("no diff; verifying that the requested outcome already exists"
                                 if not result["diff_nonempty"] else
                                 "builder ran out of turns; verifying its unfinished work"
                                 if result.get("incomplete") else "build complete")})

    elif state == "verifying":
        phase, result = _pump(t, "checks", BACKEND.run_checks, prepare=with_gates)
        if phase == "running":
            return 0                      # CI suite still running (off-thread)
        if phase == "error":
            transition(cur, tid, "checks_failed_exhausted", "ci:local-runner",
                       {"execution": {"recovery_issue": f"CI crashed: {result}"},
                        "note": f"CI crashed: {result}"})
            return 1
        green, failures = result
        if green:
            transition(cur, tid, "checks_passed", "ci:local-runner",
                       {"execution": blockers.cleared()})
        elif attempt < max_attempts:
            failure_text = "\n\n".join(failures)[-5000:]
            repeated = blockers.repeated(execution, "ci", failure_text)
            evidence = blockers.evidence("ci", failure_text,
                                         repeated_blocker=repeated)
            if repeated:
                transition(cur, tid, "checks_failed_exhausted", "ci:local-runner",
                           {"execution": {
                               **evidence,
                               "recovery_issue":
                                   "The same deterministic check failed after a worker "
                                   "retry. Automatic retries stopped:\n" + failure_text,
                           },
                            "note": "unchanged deterministic blocker repeated; human action required"})
            else:
                payload = {"attempt": attempt + 1, **evidence}
                if BACKEND.live:
                    payload["feedback"] = _with_feedback(
                        execution, "CI checks failed:\n" + "\n".join(failures))
                transition(cur, tid, "checks_failed_retry", "ci:local-runner",
                           {"execution": payload})
        else:
            failure_text = "\n\n".join(failures)[-5000:]
            repeated = blockers.repeated(execution, "ci", failure_text)
            transition(cur, tid, "checks_failed_exhausted", "ci:local-runner",
                       {"execution": {**blockers.evidence(
                                           "ci", failure_text,
                                           repeated_blocker=repeated),
                                      "recovery_issue":
                                      "Deterministic checks failed after all builder "
                                      "attempts:\n" + failure_text},
                        "note": ("unchanged deterministic blocker repeated; human action required"
                                 if repeated else "checks failed after max attempts")})

    elif state == "in_review":
        # A builder that changed nothing after a concrete rejection cannot have
        # resolved that rejection. Re-reading the same worktree with another full
        # reviewer call only burns budget; preserve the finding and open the human
        # gate instead.
        if execution.get("no_change") and execution.get("last_rejection"):
            previous = execution["last_rejection"]
            transition(cur, tid, "review_flagged", "agent:reviewer-1",
                       {"execution": {
                           "recovery_issue":
                               "The worker produced no repository change after this review "
                               "finding:\n" + previous[-5000:],
                           "repeat_rejection": True,
                           "last_rejection": previous[-5000:],
                       },
                        "note": "no-change retry cannot resolve the prior finding; human action required"})
            return 1
        phase, rev = _pump(t, "review", BACKEND.review,
                           prepare=lambda jt: prepare_job(cur, jt))
        if phase == "running":
            return 0                      # reviewer still reading the diff (off-thread)
        if phase == "error":
            if BACKEND.live and record_failed_spend(cur, tid, attempt, rev, "reviewer"):
                transition(cur, tid, "budget_exhausted", "system:budget-guard",
                           {"note": f"reviewer failed after exhausting budget: {rev}"})
                return 1
            transition(cur, tid, "review_flagged", "agent:reviewer-1",
                       {"execution": {"recovery_issue": f"Reviewer crashed: {rev}"},
                        "note": f"reviewer crashed: {rev}"})
            return 1
        if BACKEND.live:  # the reviewer is a real call — meter it against the budget too
            record_provider_failover(cur, tid, rev)
            print(f"  [{tid}] reviewer: {rev['verdict']} (${rev['usd']:.2f})")
            cur.execute("select record_spend(%s, %s, %s::bigint, %s::numeric, %s::int, 'reviewer')",
                        (tid, attempt, rev["tokens"], rev["usd"],
                         max(0, round(rev.get("seconds", 0)))))
            if cur.fetchone()["record_spend"]:
                transition(cur, tid, "budget_exhausted", "system:budget-guard")
                return 1
        verdict, notes = rev["verdict"], rev["notes"]
        rounds = execution.get("review_rounds", 0) + 1
        repeat = False
        if verdict == "approve":
            if t["risk"].get("irreversible", False):
                cur.execute("select 1 from events where ticket_id = %s and kind = 'human.signoff'",
                            (tid,))
                if cur.fetchone() is None:
                    print(f"  [{tid}] review approved but irreversible — waiting for human sign-off")
                    return 0
            transition(cur, tid, "review_approved", "agent:reviewer-1",
                       {"execution": {"review_rounds": rounds}})
        else:
            from . import agents_live
            repeat = agents_live.same_finding(execution.get("last_rejection"), notes)
        if verdict != "approve" and repeat:
            transition(cur, tid, "review_flagged", "agent:reviewer-1",
                       {"execution": {"recovery_issue":
                                      "Reviewer repeated the same finding after a worker "
                                      "retry:\n" + notes[-5000:],
                                      "last_rejection": notes[-5000:],
                                      "repeat_rejection": True,
                                      "review_rounds": rounds},
                        "note": "the reviewer repeated its finding; a human must decide"})
        elif verdict != "approve" and attempt < max_attempts:
            payload = {"attempt": attempt + 1, "review_rounds": rounds,
                       "last_rejection": notes[-5000:], "repeat_rejection": False}
            if BACKEND.live:
                payload["feedback"] = _with_feedback(
                    execution, "Reviewer requested changes:\n" + notes[-1500:])
            transition(cur, tid, "changes_requested", "agent:reviewer-1",
                       {"execution": payload})
        elif verdict != "approve":
            # The final distinct finding still gets the bounded recovery lane.
            transition(cur, tid, "review_flagged", "agent:reviewer-1",
                       {"execution": {"recovery_issue":
                                      "Reviewer rejected the final attempt:\n" + notes[-5000:],
                                      "last_rejection": notes[-5000:],
                                      "repeat_rejection": False,
                                      "review_rounds": rounds},
                        "note": "review unresolved after max attempts; recovery requested"})

    elif state == "approved":
        transition(cur, tid, "merge_started", "ci:merge-queue")

    elif state == "merging":
        from . import sandbox as _sandbox
        try:
            merge_result = BACKEND.merge(gate_copy(t))
        except _sandbox.MergeConflict as e:
            # a sibling merged first — the HARNESS merges main into the worktree
            # (agents edit files, they don't run git) and the builder resolves the
            # markers on the next attempt (design's rebase_conflict)
            payload: dict = {}
            if BACKEND.live:
                base = _sandbox.integration_branch(_sandbox.repo_for(t))
                try:
                    conflicted = _sandbox.reconcile(tid, _sandbox.repo_for(t))
                except Exception as rec_err:  # noqa: BLE001
                    conflicted, e = [], RuntimeError(f"{e}; reconcile also failed: {rec_err}")
                note = (f"The integration branch ({base}) moved while you worked "
                        "(another ticket merged first). The harness has already run "
                        f"`git merge {base}` in your worktree; "
                        + (f"CONFLICT MARKERS are now in: {', '.join(conflicted)}. Edit those "
                           "files to resolve every marker so BOTH features keep working, "
                           "then make the test suite pass."
                           if conflicted else
                           "it merged cleanly — re-run the tests and make sure everything "
                           "still passes.")
                        )
                if attempt < max_attempts:
                    payload = {"attempt": attempt + 1,
                               "feedback": _with_feedback(execution, note)}
                else:
                    payload = {"recovery_issue": note}
            if attempt < max_attempts:
                transition(cur, tid, "rebase_conflict", "ci:merge-queue",
                           {"execution": payload})
            else:
                transition(cur, tid, "rebase_conflict_exhausted", "ci:merge-queue",
                           {"execution": payload,
                            "note": "merge conflict remained after max attempts; recovery requested"})
            return 1
        if not merge_result["green"]:
            failures = "\n".join(merge_result.get("failures") or [])[-3000:]
            if merge_result.get("integration_prepared"):
                conflicts = merge_result.get("integration_conflicts") or []
                base = _sandbox.integration_branch(_sandbox.repo_for(t))
                integration_note = (
                    f"\n\nThe harness merged the current integration branch ({base}) "
                    "into this ticket's sandbox. Reproduce and repair the failure in "
                    "that combined tree; preserve both this ticket and already-merged "
                    "sibling features."
                )
                if conflicts:
                    integration_note += (
                        " Resolve the remaining conflict markers in: " +
                        ", ".join(conflicts) + "."
                    )
            else:
                integration_note = (
                    "\n\nThe harness could not prepare the combined integration sandbox: " +
                    str(merge_result.get("integration_error") or "unknown error")
                )
            if attempt < max_attempts:
                transition(cur, tid, "post_merge_checks_failed", "ci:merge-queue",
                           {"execution": {
                               "attempt": attempt + 1,
                               "feedback": _with_feedback(
                                   execution, "Post-merge checks failed after integration; "
                                   "the merge was rolled back:\n" + failures +
                                   integration_note),
                           }, "note": "post-merge checks failed; merge rolled back"})
            else:
                transition(cur, tid, "post_merge_checks_exhausted", "ci:merge-queue",
                           {"execution": {"recovery_issue":
                                          "Post-merge checks failed after rollback:\n" +
                                          failures + integration_note},
                            "note": "post-merge checks failed; merge rolled back; recovery requested"})
            return 1
        transition(cur, tid, "merge_completed", "ci:merge-queue",
                   {"note": "post-merge checks green"})
        BACKEND.cleanup(t)
        run_postmortem(cur, t)  # spawn postmortem agent → KB + learned lint rules
        if MARKET and BACKEND.live:
            # Reputation learns only from REAL spend. Simulated costs are fiction —
            # letting them in once branded an honest $0.01 bidder a 250x liar.
            update_agent_reputation(cur, t)
        if BACKEND.live:
            context.refresh_for_ticket(cur, t)  # the project's CONTEXT.md learns the merge

    elif state == "blocked":
        issue = execution.get("recovery_issue")
        cycles = int(execution.get("recovery_cycles") or 0)
        if (not issue or cycles >= MAX_RECOVERY_CYCLES
                or execution.get("repeat_rejection")
                or execution.get("repeat_blocker")
                or execution.get("nonrecoverable_blocker")):
            reason = ("the same blocker repeated after an automatic retry; another worker pass "
                      "would not help, so this needs human or environment action"
                      if issue and execution.get("repeat_blocker") else
                      "the environment preflight failed before agent dispatch; fix the declared "
                      "precondition and re-queue"
                      if issue and execution.get("nonrecoverable_blocker") else
                      "the reviewer repeated the same finding after a worker pass, so another "
                      "pass would not help; this needs a human decision"
                      if issue and execution.get("repeat_rejection") else
                      "recovery cycle limit reached" if issue else
                      "failure is not safely recoverable automatically")
            transition(cur, tid, "triage_escalated", "agent:triage-1", {"note": reason})
            if BACKEND.live:
                context.refresh_for_ticket(cur, t)
            return 1

        phase, recovery = _pump(t, "recovery", BACKEND.recover,
                                prepare=lambda jt: prepare_job(cur, jt))
        if phase == "running":
            return 0
        if phase == "error":
            if BACKEND.live:   # metered; the ticket escalates either way
                record_failed_spend(cur, tid, attempt, recovery, "recovery")
            transition(cur, tid, "triage_escalated", "agent:recovery-1",
                       {"execution": {"recovery_cycles": cycles + 1,
                                      "recovery_notes": str(recovery),
                                      "resume_sandbox": True},
                        "note": f"recovery agent crashed: {recovery}"})
            if BACKEND.live:
                context.refresh_for_ticket(cur, t)
            return 1

        if BACKEND.live:
            record_provider_failover(cur, tid, recovery)
            cur.execute(
                "select record_spend(%s, %s, %s::bigint, %s::numeric, %s::int, 'recovery')",
                (tid, attempt, recovery["tokens"], recovery["usd"],
                 max(0, round(recovery.get("seconds", 0)))),
            )
            if cur.fetchone()["record_spend"]:
                transition(cur, tid, "triage_escalated", "agent:recovery-1",
                           {"execution": {"recovery_cycles": cycles + 1,
                                          "recovery_notes": recovery["notes"],
                                          "resume_sandbox": True},
                            "note": "recovery agent exhausted the ticket budget"})
                context.refresh_for_ticket(cur, t)
                return 1

        if recovery["resolved"]:
            summary = (f"Recovery agent classified the problem as {recovery['action']}; "
                       "deterministic checks and independent review must run again.\n" +
                       recovery["notes"][-3000:])
            transition(cur, tid, "recovery_completed", "agent:recovery-1",
                       {"execution": {"recovery_cycles": cycles + 1,
                                      "recovery_issue": None,
                                      "recovery_notes": summary,
                                      "feedback": _with_feedback(execution, summary),
                                      "actual_files": recovery.get("changed_files", [])},
                        "note": f"recovery {recovery['action']}; re-running verification"})
        else:
            transition(cur, tid, "triage_escalated", "agent:recovery-1",
                       {"execution": {"recovery_cycles": cycles + 1,
                                      "recovery_notes": recovery["notes"],
                                      "resume_sandbox": True},
                        "note": "recovery agent could not resolve the problem safely"})
            if BACKEND.live:
                context.refresh_for_ticket(cur, t)

    else:
        return 0
    return 1


def run(conn, watch: bool = False) -> None:
    """Sweep the board until it is quiescent — or forever with watch=True, which
    turns the one-shot batch runner into a daemon: tickets created while it
    runs (from the UI, another terminal, or a planner) are picked up on the
    next sweep instead of requiring a restart."""
    idle_ticks = 0
    while True:
        moves = tick(conn)
        busy = POOL.busy()                # builds may still be running off-thread
        idle_ticks = idle_ticks + 1 if (moves == 0 and not busy) else 0
        if not watch and idle_ticks >= 3:
            return
        time.sleep(0.2 if (moves or busy) else 1.0)


def main() -> None:
    watch = "--watch" in sys.argv[1:] or os.environ.get("AGENT_TRACKER_WATCH") == "1"
    with psycopg.connect(DSN) as conn:
        print(f"orchestrator connected: {DSN}")
        print(f"backend: {'LIVE (real Claude workers on toyrepo)' if LIVE else 'simulation'}")
        if watch:
            print("watch mode: sweeping until interrupted (Ctrl-C to stop)")
        try:
            run(conn, watch)
        except KeyboardInterrupt:
            print("\ninterrupted — state is in the DB; frozen sandboxes persist on disk")
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("select * from board order by state")
            print("\nboard (quiescent — escalated tickets wait for a human):")
            for row in cur.fetchall():
                print(f"  {row['state']:12s} {row['tickets']}  {row['ids']}")
            cur.execute("select id, title from human_queue")
            for row in cur.fetchall():
                print(f"\nhuman queue: {row['id']} — {row['title']}")
                print(f"  resolve:  select transition_ticket('{row['id']}', "
                      f"'human_resolved', 'human:bogdan');")
                print(f"  abandon:  select transition_ticket('{row['id']}', "
                      f"'human_abandoned', 'human:bogdan');")


if __name__ == "__main__":
    main()
