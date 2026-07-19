"""Register bidding builder agents for marketplace dispatch.

    python -m orchestrator.seed_agents

The reputation jsonb here carries sim-only 'truth' (true_cost, optimism) so the
auction can compute what each agent would really spend; a real fleet would store
only the learned `rep`, never the hidden truth. `rep` starts at 1.0 (trusted).
"""

from __future__ import annotations

import json
import os

try:
    import psycopg
except ImportError:  # pragma: no cover
    raise SystemExit('seeding needs: pip install "psycopg[binary]"')

DSN = os.environ.get("AGENT_TRACKER_DSN", "postgresql://agent:agent@localhost:5433/tracker")

AGENTS = [
    ("codex", "codex", {"rep": 1.0, "optimism": 1.0,
                         "true_cost": {"easy": 0.05, "medium": 0.10, "hard": 0.15}}),
    ("ace", "claude-sonnet-5", {"rep": 1.0, "optimism": 1.0,
                                "true_cost": {"easy": 0.05, "medium": 0.08, "hard": 0.12}}),
    ("gambler", "claude-haiku-4-5-20251001", {"rep": 1.0, "optimism": 0.3,
                                "true_cost": {"easy": 0.05, "medium": 0.20, "hard": 0.40}}),
    ("plodder", "claude-sonnet-5", {"rep": 1.0, "optimism": 1.0,
                                "true_cost": {"easy": 0.07, "medium": 0.10, "hard": 0.15}}),
]


def main() -> None:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        for aid, model, rep in AGENTS:
            cur.execute(
                """insert into agents (id, role, model, reputation)
                   values (%s, 'builder', %s, %s::jsonb)
                   on conflict (id) do update
                     set model = excluded.model, reputation = excluded.reputation, active = true""",
                (aid, model, json.dumps(rep)))
        conn.commit()
        print(f"registered {len(AGENTS)} builder agents (rep reset to 1.0)")


if __name__ == "__main__":
    main()
