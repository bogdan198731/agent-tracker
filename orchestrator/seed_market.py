"""Seed a stream of tickets for marketplace dispatch (simulated backend).

    python -m orchestrator.seed_agents
    python -m orchestrator.seed_market
    AGENT_TRACKER_MARKET=1 AGENT_TRACKER_WIP=1 python -m orchestrator.orchestrator

WIP=1 makes tickets complete one at a time, so each auction sees reputations
updated by the previous ticket — the gambler wins the first, overruns, and is
discounted thereafter. Each ticket touches a unique file so scheduling never
interferes with the demonstration.
"""

from __future__ import annotations

import json
import os

try:
    import psycopg
except ImportError:  # pragma: no cover
    raise SystemExit('seeding needs: pip install "psycopg[binary]"')

DSN = os.environ.get("AGENT_TRACKER_DSN", "postgresql://agent:agent@localhost:5433/tracker")
BUDGET = {"tokens": 2_000_000, "wall_clock_minutes": 45, "attempts": 3, "cost_usd_cap": 15}
ACCEPTANCE = [{"kind": "test", "run": "true", "expect": "exit 0"},
              {"kind": "review", "approver": "agent:reviewer"}]

DIFFICULTIES = ["medium", "hard", "medium", "hard"]


def main() -> None:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        for i, diff in enumerate(DIFFICULTIES, start=1):
            tid = f"MKT-{i}"
            spec = {"goal": f"marketplace {diff} ticket", "difficulty": diff,
                    "files": [f"mkt_{i}.py"]}
            cur.execute(
                """insert into tickets (id, type, title, created_by, spec, acceptance, budget, risk)
                   values (%s, 'chore', %s, 'human:bogdan', %s::jsonb, %s::jsonb, %s::jsonb,
                           '{"level": "low", "irreversible": false}'::jsonb)
                   on conflict (id) do nothing""",
                (tid, f"Marketplace {diff} {i}", json.dumps(spec),
                 json.dumps(ACCEPTANCE), json.dumps(BUDGET)))
            cur.execute("""insert into events (ticket_id, kind, actor)
                           values (%s, 'ticket.created', 'human:bogdan')""", (tid,))
        conn.commit()
        print(f"seeded {len(DIFFICULTIES)} marketplace tickets")


if __name__ == "__main__":
    main()
