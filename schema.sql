-- Agent-run issue tracker — Postgres schema (v1)
-- Companion to ../agent-jira-design.md (section 6.1) and
-- orchestrator/state_machine.py (which mirrors allowed_transitions below;
-- tests/test_schema_sync.py enforces the mirror — edit both together).
--
-- Design invariants enforced HERE, not in prompts:
--   * state and the execution zone change only via transition_ticket() /
--     record_spend() — a trigger rejects direct UPDATEs.
--   * every state change writes its event in the same transaction
--     (transactional outbox).
--   * transition legality (from, to, trigger, actor kind) is data, seeded below.
--   * irreversible-risk tickets must carry a required human_approval item.

create type ticket_state as enum (
  'draft','ready','queued','in_progress','verifying','in_review',
  'approved','merging','done','blocked','escalated','abandoned');

create type ticket_type as enum ('feature','bug','chore','spike','epic');

create type actor_kind as enum ('human','agent','system','ci');

-- ---------------------------------------------------------------------------
-- Core tables
-- ---------------------------------------------------------------------------

create table tickets (
  id          text primary key,                    -- 'TCK-1042'
  type        ticket_type not null,
  title       text not null,
  parent_id   text references tickets (id),        -- epic linkage
  created_by  text not null,                       -- 'agent:planner-1' | 'human:bogdan'
  priority    smallint not null default 2 check (priority between 0 and 3),
  state       ticket_state not null default 'draft',

  -- Contract zone: frozen once the ticket passes spec lint (draft -> ready).
  spec        jsonb not null default '{}'::jsonb,  -- goal, context, constraints, non_goals
  acceptance  jsonb not null default '[]'::jsonb,  -- machine-checkable items
  budget      jsonb not null,                      -- tokens, wall_clock_minutes, attempts, cost_usd_cap
  risk        jsonb not null default '{"level": "low", "irreversible": false}'::jsonb,

  -- Runtime zone: system-owned; agents never write here directly.
  execution   jsonb not null default '{}'::jsonb,  -- assignee, model, sandbox, branch, attempt, ...

  links       jsonb not null default '{"blocks": [], "blocked_by": [], "relates": []}'::jsonb,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),

  constraint risky_needs_human_approval check (
    coalesce((risk ->> 'irreversible')::boolean, false) = false
    or acceptance @> '[{"kind": "human_approval", "required": true}]'::jsonb
  )
);

create index tickets_by_state on tickets (state, priority);

-- Which (from, to, trigger) moves are legal and which kind of identity may
-- request them. Guards (the *conditions*) run in the orchestrator; legality
-- is enforced here so a buggy or malicious caller still cannot skip states.
create table allowed_transitions (
  from_state   ticket_state not null,
  to_state     ticket_state not null,
  trigger_name text not null,
  actor        actor_kind not null,
  primary key (from_state, trigger_name)
);

insert into allowed_transitions (from_state, to_state, trigger_name, actor) values
  ('draft',       'ready',       'spec_lint_passed',        'system'),
  ('ready',       'queued',      'dispatched',              'system'),
  ('queued',      'in_progress', 'worker_spawned',          'system'),
  ('queued',      'blocked',     'sandbox_failed',          'system'),
  ('in_progress', 'in_progress', 'worker_failed_retry',     'system'),
  ('in_progress', 'blocked',     'worker_failed_exhausted', 'system'),
  ('in_progress', 'verifying',   'verification_requested',  'agent'),
  ('verifying',   'in_review',   'checks_passed',           'ci'),
  ('verifying',   'in_progress', 'checks_failed_retry',     'ci'),
  ('verifying',   'blocked',     'checks_failed_exhausted', 'ci'),
  ('in_review',   'approved',    'review_approved',         'agent'),
  ('in_review',   'in_progress', 'changes_requested',       'agent'),
  ('in_review',   'blocked',     'review_flagged',          'agent'),
  ('approved',    'merging',     'merge_started',           'ci'),
  ('merging',     'done',        'merge_completed',         'ci'),
  ('merging',     'in_progress', 'post_merge_checks_failed','ci'),
  ('merging',     'blocked',     'post_merge_checks_exhausted','ci'),
  ('merging',     'in_progress', 'rebase_conflict',         'ci'),
  ('merging',     'blocked',     'rebase_conflict_exhausted','ci'),
  ('in_progress', 'blocked',     'needs_human',             'agent'),
  ('in_progress', 'blocked',     'budget_exhausted',        'system'),
  ('verifying',   'blocked',     'budget_exhausted',        'system'),
  ('in_review',   'blocked',     'budget_exhausted',        'system'),
  ('merging',     'blocked',     'budget_exhausted',        'system'),
  ('blocked',     'verifying',   'recovery_completed',      'agent'),
  ('blocked',     'escalated',   'triage_escalated',        'agent'),
  ('blocked',     'queued',      'dependency_resolved',     'system'),
  ('draft',       'escalated',   'dependency_abandoned',    'system'),
  ('ready',       'escalated',   'dependency_abandoned',    'system'),
  ('escalated',   'ready',       'human_resolved',          'human'),
  ('escalated',   'abandoned',   'human_abandoned',         'human');

-- Note: ('verifying','blocked') appears twice conceptually; the primary key
-- (from_state, trigger_name) keeps both rows because the triggers differ.

-- The event log IS the API (design doc section 4). Board UI, metrics, digests
-- and the KB pipeline are all projections of this table.
create table events (
  seq          bigint generated always as identity primary key,
  ticket_id    text references tickets (id),
  kind         text not null,                      -- 'ticket.state_changed', 'budget.tick', ...
  payload      jsonb not null default '{}'::jsonb,
  actor        text not null,                      -- 'ci:github-actions', 'agent:builder-7', ...
  created_at   timestamptz not null default now(),
  published_at timestamptz  -- RESERVED for an outbox relay to an external bus.
                            -- v1 ships no relay: every consumer (UI, orchestrator,
                            -- analytics) reads this table directly, so the column
                            -- stays null. Kept so adding a relay later needs no
                            -- migration; events_unpublished below is its queue.
);

create index events_unpublished on events (seq) where published_at is null;
create index events_by_ticket on events (ticket_id, seq);

create table transitions_log (
  seq          bigint generated always as identity primary key,
  ticket_id    text not null references tickets (id),
  from_state   ticket_state not null,
  to_state     ticket_state not null,
  trigger_name text not null,
  actor        text not null,
  at           timestamptz not null default now()
);

create table spend_ledger (
  seq                bigint generated always as identity primary key,
  ticket_id          text not null references tickets (id),
  attempt            int not null,
  tokens             bigint not null default 0,
  usd                numeric(10, 4) not null default 0,
  wall_clock_seconds int not null default 0,
  role               text not null default 'builder',  -- builder | reviewer
  recorded_at        timestamptz not null default now()
);

create index spend_by_ticket on spend_ledger (ticket_id);

create table agents (
  id         text primary key,                     -- 'builder-7'
  role       text not null,                        -- planner | gatekeeper | dispatcher | builder | reviewer | qa | triage | postmortem
  model      text not null,                        -- 'claude-sonnet-5', 'claude-opus-4-8', ...
  reputation jsonb not null default '{}'::jsonb,   -- calibration stats (section 8.1)
  active     boolean not null default true,
  specialty  text not null default 'generalist',  -- ui_designer | backend | ... (orchestrator/agent_profiles.py)
  hooks      jsonb not null default '[]'::jsonb    -- operator commands merged into this agent's ticket gates
);

-- Codex is a built-in CLI-backed builder. Preserve any operator customization
-- when the schema is reapplied.
insert into agents (id, role, model, reputation, active)
values ('codex', 'builder', 'codex',
        '{"rep": 1.0, "optimism": 1.0, "true_cost": {"easy": 0.05, "medium": 0.10, "hard": 0.15}}'::jsonb,
        true)
on conflict (id) do nothing;

create table kb_entries (
  id            text primary key,
  title         text not null,
  body          text not null,
  source_ticket text references tickets (id),      -- citation back to origin
  expires_at    timestamptz,                       -- TTL: stale memory is worse than none
  created_at    timestamptz not null default now()
);

-- Spec-lint rules the postmortem loop learns from shipped tickets (section 8.4).
-- A rule fires when a new ticket's file footprint overlaps match_files and forces
-- a link to require_kb — so hard-won context is carried forward, not relearned.
create table lint_rules (
  id            text primary key,
  description   text not null,
  match_files   text[] not null default '{}',
  require_kb    text not null,
  source_ticket text references tickets (id),
  created_at    timestamptz not null default now()
);

-- A whole board kept before starting a new one (ui/server.py archive_board): every
-- board table's rows as they were, plus a summary for listing. Reset keeps nothing.
create table board_archives (
  id          serial primary key,
  name        text not null,
  archived_at timestamptz not null default now(),
  summary     jsonb not null default '{}'::jsonb,
  data        jsonb not null
);

-- ---------------------------------------------------------------------------
-- Invariant enforcement: state + execution are system-owned
-- ---------------------------------------------------------------------------

create or replace function guard_ticket_update() returns trigger as $$
begin
  if current_setting('app.in_transition', true) is distinct from 'on' then
    if new.state is distinct from old.state then
      raise exception 'ticket state changes only via transition_ticket()';
    end if;
    if new.execution is distinct from old.execution then
      raise exception 'execution zone is system-owned; use transition_ticket() / record_spend()';
    end if;
    if old.state not in ('draft', 'escalated')
       and (new.spec is distinct from old.spec
            or new.acceptance is distinct from old.acceptance) then
      raise exception 'spec/acceptance are frozen outside draft and escalated states';
    end if;
  end if;
  new.updated_at := now();
  return new;
end $$ language plpgsql;

create trigger tickets_guard before update on tickets
for each row execute function guard_ticket_update();

-- ---------------------------------------------------------------------------
-- The only door: transition_ticket()
-- ---------------------------------------------------------------------------
-- Locks the row, checks legality + actor kind, flips state, appends the
-- transition log and the outbox event — one transaction, so the board and the
-- event log can never disagree. Guards (attempts left, checks green, ...) are
-- evaluated by the orchestrator BEFORE calling; this function is the
-- last line of defense, not the brain.

create or replace function transition_ticket(
  p_ticket  text,
  p_trigger text,
  p_actor   text,                                  -- 'kind:name', e.g. 'ci:merge-queue'
  p_payload jsonb default '{}'::jsonb
) returns ticket_state as $$
declare
  v_from ticket_state;
  v_rule allowed_transitions%rowtype;
  v_kind actor_kind;
begin
  v_kind := split_part(p_actor, ':', 1)::actor_kind;

  select state into v_from from tickets where id = p_ticket for update;
  if not found then
    raise exception 'unknown ticket %', p_ticket;
  end if;

  select * into v_rule from allowed_transitions
  where from_state = v_from and trigger_name = p_trigger;
  if not found then
    raise exception 'illegal transition: % has no trigger % (state %)',
      p_ticket, p_trigger, v_from;
  end if;
  if v_rule.actor <> v_kind then
    raise exception '% may only be requested by %, not %',
      p_trigger, v_rule.actor, p_actor;
  end if;

  perform set_config('app.in_transition', 'on', true);   -- txn-local
  update tickets
  set state = v_rule.to_state,
      execution = execution || coalesce(p_payload -> 'execution', '{}'::jsonb)
  where id = p_ticket;
  perform set_config('app.in_transition', '', true);

  insert into transitions_log (ticket_id, from_state, to_state, trigger_name, actor)
  values (p_ticket, v_from, v_rule.to_state, p_trigger, p_actor);

  insert into events (ticket_id, kind, payload, actor)
  values (p_ticket, 'ticket.state_changed',
          jsonb_build_object('from', v_from, 'to', v_rule.to_state,
                             'trigger', p_trigger) || (p_payload - 'execution'),
          p_actor);

  return v_rule.to_state;
end $$ language plpgsql;

-- ---------------------------------------------------------------------------
-- Budget metering
-- ---------------------------------------------------------------------------
-- Returns true when any budget dimension is exhausted; the orchestrator then
-- fires transition_ticket(..., 'budget_exhausted', 'system:budget-guard').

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

  -- A human-resolved escalation is a new authorized run, not a continuation of
  -- the exhausted one. Keep every ledger row for analytics, but enforce the
  -- ticket budget only against work performed since the latest requeue.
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

-- ---------------------------------------------------------------------------
-- Projections
-- ---------------------------------------------------------------------------

-- Ready tickets whose dependencies have all shipped — the dispatcher's inbox.
create view dispatchable as
select t.*
from tickets t
where t.state = 'ready'
  and not exists (
    select 1
    from jsonb_array_elements_text(t.links -> 'blocked_by') dep (id)
    join tickets b on b.id = dep.id
    where b.state <> 'done'
  )
order by t.priority, t.created_at;

-- The kanban board, as a projection.
create view board as
select state, count(*) as tickets,
       array_agg(id order by priority, created_at) as ids
from tickets
group by state;

-- What the human actually needs to look at, pre-triaged.
create view human_queue as
select t.id, t.title, t.priority, t.updated_at as escalated_at,
       (select e.payload from events e
        where e.ticket_id = t.id
          and e.kind = 'ticket.state_changed'
          and e.payload ->> 'to' = 'escalated'
        order by e.seq desc limit 1) as context
from tickets t
where t.state = 'escalated'
order by t.priority, t.updated_at;
