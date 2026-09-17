"""Idempotent migrations for DBs created before a schema addition.

    python -m orchestrator.migrate

schema.sql runs only on a fresh volume, so an existing database misses tables
added later. This applies them with `create table if not exists`. Safe to run
repeatedly. (In production this would be a versioned migration tool; for v1 the
learning loop's one table is all we need.)
"""

from __future__ import annotations

import json
import os

from . import ollama_live

try:
    import psycopg
except ImportError:  # pragma: no cover
    raise SystemExit('migrations need: pip install "psycopg[binary]"')

DSN = os.environ.get("AGENT_TRACKER_DSN", "postgresql://agent:agent@localhost:5433/tracker")

DDL = """
-- Agent types and hooks (orchestrator/agent_profiles.py). Existing agents become
-- generalists with no hooks.
alter table agents add column if not exists specialty text not null default 'generalist';
alter table agents add column if not exists hooks jsonb not null default '[]'::jsonb;

-- Register the built-in Codex CLI lane without replacing operator-tuned costs,
-- model selection, reputation, or active state on an existing installation.
insert into agents (id, role, model, reputation, active)
values ('codex', 'builder', 'codex',
        '{"rep": 1.0, "optimism": 1.0, "true_cost": {"easy": 0.05, "medium": 0.10, "hard": 0.15}}'::jsonb,
        true)
on conflict (id) do nothing;

create table if not exists lint_rules (
  id            text primary key,
  description   text not null,
  match_files   text[] not null default '{}',
  require_kb    text not null,
  source_ticket text references tickets (id),
  created_at    timestamptz not null default now()
);

-- archived boards: every board table's rows kept before starting a new board
create table if not exists board_archives (
  id          serial primary key,
  name        text not null,
  archived_at timestamptz not null default now(),
  summary     jsonb not null default '{}'::jsonb,
  data        jsonb not null
);

-- spend attribution by role (builder | reviewer | recovery) for analytics
alter table spend_ledger add column if not exists role text not null default 'builder';

-- sandbox prepare failures escape queued instead of wedging the fleet loop
insert into allowed_transitions (from_state, to_state, trigger_name, actor)
values ('queued', 'blocked', 'sandbox_failed', 'system')
on conflict (from_state, trigger_name) do nothing;

-- a failed gate after merge is rolled back and must never become done
insert into allowed_transitions (from_state, to_state, trigger_name, actor) values
  ('in_progress', 'in_progress', 'worker_failed_retry', 'system'),
  ('in_progress', 'blocked', 'worker_failed_exhausted', 'system'),
  ('merging', 'in_progress', 'post_merge_checks_failed', 'ci'),
  ('merging', 'blocked', 'post_merge_checks_exhausted', 'ci')
on conflict (from_state, trigger_name) do update
set to_state = excluded.to_state, actor = excluded.actor;

-- one bounded recovery-agent pass happens before a ticket reaches the human queue
insert into allowed_transitions (from_state, to_state, trigger_name, actor) values
  ('in_review', 'blocked', 'review_flagged', 'agent'),
  ('in_progress', 'blocked', 'needs_human', 'agent'),
  ('merging', 'blocked', 'rebase_conflict_exhausted', 'ci'),
  ('blocked', 'verifying', 'recovery_completed', 'agent')
on conflict (from_state, trigger_name) do update
set to_state = excluded.to_state, actor = excluded.actor;

-- dependents of an abandoned ticket escalate to the human gate instead of
-- waiting forever at the dispatch gate for a dependency that can never be 'done'
insert into allowed_transitions (from_state, to_state, trigger_name, actor) values
  ('draft', 'escalated', 'dependency_abandoned', 'system'),
  ('ready', 'escalated', 'dependency_abandoned', 'system')
on conflict (from_state, trigger_name) do update
set to_state = excluded.to_state, actor = excluded.actor;

-- the 5-arg record_spend is replaced by a 6-arg version with a defaulted role;
-- drop the old overload so calls stay unambiguous
drop function if exists record_spend(text, int, bigint, numeric, int);

create or replace function record_spend(
  p_ticket  text,
  p_attempt int,
  p_tokens  bigint,
  p_usd     numeric,
  p_seconds int,
  p_role    text default 'builder'
) returns boolean as $$
declare
  v_budget jsonb;
  v_tokens bigint; v_usd numeric; v_seconds bigint;
  v_budget_started_at timestamptz;
  v_over boolean;
begin
  select budget into v_budget from tickets where id = p_ticket for update;
  if not found then
    raise exception 'unknown ticket %', p_ticket;
  end if;

  insert into spend_ledger (ticket_id, attempt, tokens, usd, wall_clock_seconds, role)
  values (p_ticket, p_attempt, p_tokens, p_usd, p_seconds, p_role);

  -- Preserve lifetime spend for analytics while giving each explicitly
  -- human-requeued run its own enforcement window.
  select max(created_at) into v_budget_started_at
  from events
  where ticket_id = p_ticket
    and kind = 'ticket.state_changed'
    and payload ->> 'trigger' = 'human_resolved';

  select coalesce(sum(tokens), 0), coalesce(sum(usd), 0),
         coalesce(sum(wall_clock_seconds), 0)
  into v_tokens, v_usd, v_seconds
  from spend_ledger
  where ticket_id = p_ticket
    and (v_budget_started_at is null or recorded_at >= v_budget_started_at);

  v_over := v_tokens > (v_budget ->> 'tokens')::bigint
         or v_usd    > (v_budget ->> 'cost_usd_cap')::numeric
         or v_seconds > (v_budget ->> 'wall_clock_minutes')::bigint * 60;

  insert into events (ticket_id, kind, payload, actor)
  values (p_ticket,
          case when v_over then 'budget.exhausted' else 'budget.tick' end,
          jsonb_build_object('tokens', v_tokens, 'usd', v_usd,
                             'wall_clock_seconds', v_seconds),
          'system:budget-guard');

  return v_over;
end $$ language plpgsql;
"""


def register_ollama(conn) -> dict | None:
    """Enroll Ollama only when a usable local model is actually present.

    This keeps a machine without Ollama from receiving an active free bidder,
    while repeated launches preserve every operator-tuned roster field.
    """
    info = ollama_live.health(force=True)
    if not info.get("ok"):
        return None
    agent = ollama_live.agent_values(info)
    reputation = {
        "rep": 1.0,
        "optimism": agent["optimism"],
        "true_cost": {
            "easy": agent["easy"],
            "medium": agent["medium"],
            "hard": agent["hard"],
        },
        "base_url": agent["base_url"],
    }
    with conn.cursor() as cur:
        cur.execute(
            """insert into agents (id, role, model, reputation, active)
               values (%s, 'builder', %s, %s::jsonb, true)
               on conflict (id) do nothing""",
            (agent["id"], agent["model"], json.dumps(reputation)),
        )
    return agent


def main() -> None:
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute(DDL)
        ollama = register_ollama(conn)
        conn.commit()
        print("migrations applied (agent types and hooks, Codex agent, lint rules, board "
              "archives, spend roles, recovery transitions, dead-dependency escalation)")
        if ollama:
            print(f"Ollama agent ready ({ollama['model']})")


if __name__ == "__main__":
    main()
