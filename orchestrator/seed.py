"""Seed three demo tickets mirroring demo.py's scenarios.

    python -m orchestrator.seed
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

TICKETS = [
    {
        "id": "TCK-1",
        "type": "feature",
        "title": "Refresh auth tokens before expiry",
        "spec": {
            "goal": "Refresh session tokens 60s before expiry so users never hit a 401 retry.",
            "constraints": ["No new runtime dependencies"],
            "non_goals": ["Do not refactor the session store"],
        },
        "acceptance": [
            {"kind": "test", "run": "pnpm test src/auth/refresh.spec.ts", "expect": "exit 0"},
            {"kind": "review", "approver": "agent:reviewer"},
        ],
        "budget": BUDGET,
        "risk": {"level": "low", "irreversible": False},
    },
    {
        "id": "TCK-2",
        "type": "bug",
        "title": "Fix flaky session test",
        "spec": {
            "goal": "session.spec.ts must pass 50 consecutive runs.",
            "sim": {"ci_failures": 1, "review_rejections": 1},
        },
        "acceptance": [
            {"kind": "command", "run": "pnpm test --repeat 50 session.spec.ts", "expect": "exit 0"},
            {"kind": "review", "approver": "agent:reviewer"},
        ],
        "budget": BUDGET,
        "risk": {"level": "low", "irreversible": False},
    },
    {
        "id": "TCK-3",
        "type": "chore",
        "title": "Migrate password hashing to argon2id",
        "spec": {
            "goal": "Re-hash all credentials to argon2id on next successful login.",
            "sim": {"budget_blowup": True},
        },
        "acceptance": [
            {"kind": "test", "run": "pnpm test src/auth/hashing.spec.ts", "expect": "exit 0"},
            {"kind": "review", "approver": "agent:reviewer"},
            {"kind": "human_approval", "required": True},
        ],
        "budget": BUDGET,
        "risk": {"level": "high", "irreversible": True},
    },
]


def main() -> None:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        for t in TICKETS:
            cur.execute(
                """insert into tickets (id, type, title, created_by, spec, acceptance, budget, risk)
                   values (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb)
                   on conflict (id) do nothing""",
                (t["id"], t["type"], t["title"], "human:bogdan",
                 json.dumps(t["spec"]), json.dumps(t["acceptance"]),
                 json.dumps(t["budget"]), json.dumps(t["risk"])),
            )
            cur.execute(
                """insert into events (ticket_id, kind, payload, actor)
                   values (%s, 'ticket.created', '{}'::jsonb, 'human:bogdan')""",
                (t["id"],),
            )
        conn.commit()
        print(f"seeded {len(TICKETS)} tickets")


if __name__ == "__main__":
    main()
