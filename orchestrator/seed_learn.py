"""Seed tickets for the learning-loop DB proof (simulated backend).

    python -m orchestrator.seed_learn sec1   # sensitive ticket; ships, teaches a rule
    python -m orchestrator.seed_learn sec2    # touches auth.py, forgets the KB link

Seed sec1 and run the orchestrator first (so the rule is learned), THEN seed sec2
and run again — it will be held in draft by the learned rule until its spec.context
links kb://sec-1.
"""

from __future__ import annotations

import json
import os
import sys

try:
    import psycopg
except ImportError:  # pragma: no cover
    raise SystemExit('seeding needs: pip install "psycopg[binary]"')

DSN = os.environ.get("AGENT_TRACKER_DSN", "postgresql://agent:agent@localhost:5433/tracker")
BUDGET = {"tokens": 8_000_000, "wall_clock_minutes": 90, "attempts": 3, "cost_usd_cap": 15}
ACCEPTANCE = [{"kind": "test", "run": "true", "expect": "exit 0"},
              {"kind": "review", "approver": "agent:reviewer"}]

TICKETS = {
    "sec1": {
        "id": "SEC-1", "title": "Rotate session tokens before expiry",
        "spec": {"goal": "refresh tokens proactively", "files": ["auth.py"]},
    },
    "sec2": {
        "id": "SEC-2", "title": "Add SSO login path",
        "spec": {"goal": "support SSO", "files": ["auth.py"],
                 "context": [{"path": "auth.py", "reason": "SSO hook"}]},  # no KB link
    },
}


def main() -> None:
    which = sys.argv[1] if len(sys.argv) > 1 else "sec1"
    t = TICKETS[which]
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute(
            """insert into tickets (id, type, title, created_by, spec, acceptance, budget, risk)
               values (%s, 'feature', %s, 'human:bogdan', %s::jsonb, %s::jsonb, %s::jsonb,
                       '{"level": "low", "irreversible": false}'::jsonb)
               on conflict (id) do nothing""",
            (t["id"], t["title"], json.dumps(t["spec"]),
             json.dumps(ACCEPTANCE), json.dumps(BUDGET)),
        )
        cur.execute("""insert into events (ticket_id, kind, actor)
                       values (%s, 'ticket.created', 'human:bogdan')""", (t["id"],))
        conn.commit()
        print(f"seeded {t['id']}")


if __name__ == "__main__":
    main()
