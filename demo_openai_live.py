"""End-to-end proof: a NON-Claude agent ships a ticket through the whole system.

    python demo_openai_live.py

No API key needed — a local mock stands in for an OpenAI-compatible model
(swap AGENT_TRACKER_OPENAI_BASE/_KEY + the agent's model for a real endpoint).
The mock drives the same OpenAI function-calling loop the real runner speaks:
write the fix, run the tests, done. The orchestrator, state machine, CI gate,
cross-model review, and merge are all unchanged — they don't care who builds.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from tests.mock_openai import MockOpenAI

ROOT = Path(__file__).resolve().parent
REPO = ROOT / "openai_demo_repo"
FIX = "def add_one(n):\n    return n + 1\n"


def git(args):
    subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True)


def main() -> None:
    # 1. Start the mock endpoint and point the runner at it BEFORE importing the
    #    orchestrator (LIVE/MARKET/OPENAI_BASE are read at import time).
    mock = MockOpenAI({"path": "mathx.py", "content": FIX})
    base = mock.__enter__()
    import os
    os.environ.update({
        "AGENT_TRACKER_LIVE": "1",
        "AGENT_TRACKER_MARKET": "1",
        "AGENT_TRACKER_REPO": str(REPO),
        "AGENT_TRACKER_OPENAI_BASE": base,
        "AGENT_TRACKER_REVIEWER_MODEL": "mock-gpt",
    })

    import psycopg
    from orchestrator import orchestrator as orch

    # 2. Fresh failing state on the demo repo.
    for wt in (REPO.parent / "sandboxes").glob("openai-1"):
        git(["worktree", "remove", "--force", str(wt)])
    git(["branch", "-D", "tickets/openai-1"])
    git(["reset", "--hard", "baseline"])
    git(["clean", "-fd"])

    print(f"backend: LIVE + MARKET | repo {REPO.name} | endpoint {base}")
    with psycopg.connect(orch.DSN) as conn:
        with conn.cursor() as cur:
            # 3. Register the non-Claude agent as the cheapest bidder so the
            #    auction routes OPENAI-1 to it (model 'mock-gpt' -> OpenAI runner).
            rep = {"rep": 1.0, "optimism": 1.0, "base_url": base,  # per-agent endpoint
                   "true_cost": {"easy": 0.001, "medium": 0.001, "hard": 0.001}}
            cur.execute(
                """insert into agents (id, role, model, reputation, active)
                   values ('mock-gpt','builder','mock-gpt',%s::jsonb,true)
                   on conflict (id) do update set model = excluded.model,
                     reputation = excluded.reputation, active = true""",
                (json.dumps(rep),))
            # 4. Clean any prior run of this ticket, then seed it fresh.
            for tbl in ("events", "transitions_log", "spend_ledger"):
                cur.execute(f"delete from {tbl} where ticket_id = 'OPENAI-1'")
            cur.execute("delete from kb_entries where source_ticket = 'OPENAI-1'")
            cur.execute("delete from lint_rules where source_ticket = 'OPENAI-1'")
            cur.execute("delete from tickets where id = 'OPENAI-1'")
            spec = {"goal": "Implement mathx.add_one(n) to return n + 1; make the failing "
                            "tests pass.", "difficulty": "medium", "files": ["mathx.py"]}
            acc = [{"kind": "command", "run": "python -m unittest discover -q", "expect": "exit 0"},
                   {"kind": "review", "approver": "agent:reviewer"}]
            budget = {"tokens": 2_000_000, "wall_clock_minutes": 10, "attempts": 3, "cost_usd_cap": 5}
            cur.execute(
                """insert into tickets (id, type, title, created_by, spec, acceptance, budget, risk)
                   values ('OPENAI-1','feature','Implement add_one (non-Claude agent)','human:demo',
                           %s::jsonb, %s::jsonb, %s::jsonb, '{"level":"low","irreversible":false}'::jsonb)""",
                (json.dumps(spec), json.dumps(acc), json.dumps(budget)))
            cur.execute("insert into events (ticket_id, kind, actor) values ('OPENAI-1','ticket.created','human:demo')")
        conn.commit()

        # 5. Drive the loop until OPENAI-1 is terminal.
        for _ in range(60):
            with conn.cursor() as cur:
                cur.execute("select state from tickets where id = 'OPENAI-1'")
                if cur.fetchone()[0] in ("done", "escalated", "abandoned"):
                    break
            if orch.tick(conn) == 0:
                time.sleep(0.3)

        with conn.cursor() as cur:
            cur.execute("select state from tickets where id = 'OPENAI-1'")
            print(f"\nOPENAI-1 final state: {cur.fetchone()[0]}")

    mock.__exit__()
    log = subprocess.run(["git", "log", "--oneline", "-3"], cwd=REPO,
                         capture_output=True, text=True).stdout.strip()
    print("demo repo history:\n" + "\n".join(f"  {ln}" for ln in log.splitlines()))


if __name__ == "__main__":
    main()
