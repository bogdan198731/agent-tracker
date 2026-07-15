"""Seed one live-shaped ticket (real Claude worker, not simulated).

    python -m orchestrator.seed_live

Pairs with: AGENT_TRACKER_LIVE=1 python -m orchestrator.orchestrator
The toy repo must already carry the failing clamp() stub + tests on main.
"""

from __future__ import annotations

import json
import os

try:
    import psycopg
except ImportError:  # pragma: no cover
    raise SystemExit('seeding needs: pip install "psycopg[binary]"')

DSN = os.environ.get("AGENT_TRACKER_DSN", "postgresql://agent:agent@localhost:5433/tracker")

TICKET = {
    "id": "TCK-201",
    "type": "feature",
    "title": "Implement clamp() in calc.py",
    "spec": {
        "goal": (
            "calc.clamp(value, low, high) must return value bounded to the inclusive "
            "range [low, high]: low when value < low, high when value > high, else "
            "value unchanged. Raise ValueError when low > high. The failing tests in "
            "test_calc.py define the exact behavior."
        ),
        "context": [
            {"path": "calc.py", "reason": "the clamp stub raising NotImplementedError"},
            {"path": "test_calc.py", "reason": "TestClamp — currently failing acceptance"},
        ],
        "constraints": ["Standard library only", "No new dependencies"],
        "non_goals": ["Do not modify test_calc.py",
                      "Do not touch add(), divide() or percent_change()"],
    },
    "acceptance": [
        {"kind": "command", "run": "python -m unittest discover -q", "expect": "exit 0"},
        {"kind": "review", "approver": "agent:reviewer"},
    ],
    "budget": {"tokens": 2_000_000, "wall_clock_minutes": 10, "attempts": 3, "cost_usd_cap": 3.0},
    "risk": {"level": "low", "irreversible": False},
}


def main() -> None:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute(
            """insert into tickets (id, type, title, created_by, spec, acceptance, budget, risk)
               values (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb)
               on conflict (id) do nothing""",
            (TICKET["id"], TICKET["type"], TICKET["title"], "human:bogdan",
             json.dumps(TICKET["spec"]), json.dumps(TICKET["acceptance"]),
             json.dumps(TICKET["budget"]), json.dumps(TICKET["risk"])),
        )
        cur.execute("""insert into events (ticket_id, kind, actor)
                       values (%s, 'ticket.created', 'human:bogdan')""", (TICKET["id"],))
        conn.commit()
        print(f"seeded {TICKET['id']} (live)")


if __name__ == "__main__":
    main()
