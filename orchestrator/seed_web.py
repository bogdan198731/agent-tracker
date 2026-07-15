"""Seed the landing-page ticket for a live run against the webproject repo.

    $env:AGENT_TRACKER_REPO = "D:\\BrainStorming\\agent-tracker\\webproject"
    python -m orchestrator.seed_web
    $env:AGENT_TRACKER_LIVE = "1"
    python -m orchestrator.orchestrator      # a real Claude agent builds the page
"""

from __future__ import annotations

import json
import os

try:
    import psycopg
except ImportError:  # pragma: no cover
    raise SystemExit('seeding needs: pip install "psycopg[binary]"')

DSN = os.environ.get("AGENT_TRACKER_DSN", "postgresql://agent:agent@localhost:5433/tracker")

GOAL = (
    "Build a single-page marketing landing page for 'Agent Tracker' — an issue "
    "tracker where every worker is an AI agent. Create index.html and a linked "
    "style.css. Requirements: <!doctype html>, <html lang>, charset + responsive "
    "viewport meta, a <title>, a top nav with links, ONE hero <h1> headline with a "
    "clear call-to-action button, a features section with at least three features "
    "(e.g. parallel agents, a real acceptance gate, cross-model review, a live "
    "board), semantic <section> elements, and a <footer>. Write real, tasteful CSS "
    "in style.css (modern, clean, responsive) — no stub. The acceptance tests in "
    "test_landing.py define the exact structural checks; make them all pass. Do not "
    "modify test_landing.py."
)

TICKET = {
    "id": "LAND-1",
    "type": "feature",
    "title": "Build the Agent Tracker landing page",
    "spec": {
        "goal": GOAL,
        "difficulty": "medium",
        "files": ["index.html", "style.css"],
        "context": [{"path": "test_landing.py", "reason": "the acceptance spec to satisfy"}],
        "constraints": ["Static HTML/CSS only", "Do not modify test_landing.py"],
        "non_goals": ["No build tooling, no external CDNs required"],
    },
    "acceptance": [
        {"kind": "command", "run": "python -m unittest discover -q", "expect": "exit 0"},
        {"kind": "review", "approver": "agent:reviewer"},
    ],
    "budget": {"tokens": 4_000_000, "wall_clock_minutes": 15, "attempts": 4, "cost_usd_cap": 5.0},
    "risk": {"level": "low", "irreversible": False},
}


def main() -> None:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute(
            """insert into tickets (id, type, title, created_by, spec, acceptance, budget, risk)
               values (%s, %s, %s, 'human:bogdan', %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb)
               on conflict (id) do nothing""",
            (TICKET["id"], TICKET["type"], TICKET["title"], json.dumps(TICKET["spec"]),
             json.dumps(TICKET["acceptance"]), json.dumps(TICKET["budget"]),
             json.dumps(TICKET["risk"])))
        cur.execute("insert into events (ticket_id, kind, actor) values (%s,'ticket.created','human:bogdan')",
                    (TICKET["id"],))
        conn.commit()
        print(f"seeded {TICKET['id']} (build in AGENT_TRACKER_REPO)")


if __name__ == "__main__":
    main()
