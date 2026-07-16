"""Seed three simulated tickets that prove conflict-aware dispatch in the DB loop.

    python -m orchestrator.seed_sched
    AGENT_TRACKER_WIP=3 python -m orchestrator.orchestrator   # sim backend

SCHED-A and SCHED-B both touch core.py, so B must wait until A is done — its
`dispatched` event lands after A's `merge_completed`. SCHED-C touches a disjoint
file and runs alongside A. WIP is set high (3) so the *conflict*, not the WIP
limit, is what serializes A and B.
"""

from __future__ import annotations

import json
import os

try:
    import psycopg
except ImportError:  # pragma: no cover
    raise SystemExit('seeding needs: pip install "psycopg[binary]"')

DSN = os.environ.get("AGENT_TRACKER_DSN", "postgresql://agent:agent@localhost:5433/tracker")
BUDGET = {"tokens": 8_000_000, "wall_clock_minutes": 90, "attempts": 3, "cost_usd_cap": 15}


def ticket(tid: str, files: list[str]) -> dict:
    return {
        "id": tid,
        "spec": {"goal": f"scheduling demo ticket touching {files}", "files": files},
        "acceptance": [{"kind": "test", "run": "true", "expect": "exit 0"},
                       {"kind": "review", "approver": "agent:reviewer"}],
    }


TICKETS = [
    ticket("SCHED-A", ["core.py"]),
    ticket("SCHED-B", ["core.py"]),        # conflicts A
    ticket("SCHED-C", ["docs.md"]),        # disjoint — parallel with A
]


def main() -> None:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        for t in TICKETS:
            cur.execute(
                """insert into tickets (id, type, title, created_by, spec, acceptance, budget, risk)
                   values (%s, 'chore', %s, 'human:bogdan', %s::jsonb, %s::jsonb, %s::jsonb,
                           '{"level": "low", "irreversible": false}'::jsonb)
                   on conflict (id) do nothing""",
                (t["id"], f"Scheduling demo {t['id']}", json.dumps(t["spec"]),
                 json.dumps(t["acceptance"]), json.dumps(BUDGET)),
            )
            cur.execute("""insert into events (ticket_id, kind, actor)
                           values (%s, 'ticket.created', 'human:bogdan')""", (t["id"],))
        conn.commit()
        print(f"seeded {len(TICKETS)} scheduling tickets (SCHED-A/B share core.py)")


if __name__ == "__main__":
    main()
