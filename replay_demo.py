"""Workforce replay (design doc 8.6) — should we roll out this fleet change?

    python replay_demo.py

Replays a ticket corpus against a baseline fleet and a candidate that improves the
builder but tightens the reviewer. The report shows the trap: total cost drops, yet
the candidate escalates every hard ticket — so the gate blocks the rollout. Cheaper
is not better if tickets stop shipping.
"""

from __future__ import annotations

from orchestrator.replay import Behavior, FleetConfig, diff

CORPUS = [
    {"id": "R-1", "difficulty": "easy"},
    {"id": "R-2", "difficulty": "easy"},
    {"id": "R-3", "difficulty": "medium"},
    {"id": "R-4", "difficulty": "medium"},
    {"id": "R-5", "difficulty": "hard"},
    {"id": "R-6", "difficulty": "hard"},
]

BASELINE = FleetConfig("reviewer-v1", {
    "easy": Behavior(ci_failures=0, review_rejections=0, build_cost_usd=0.05),
    "medium": Behavior(ci_failures=1, review_rejections=0, build_cost_usd=0.05),
    "hard": Behavior(ci_failures=1, review_rejections=1, build_cost_usd=0.05),
})

# Builder got better on medium (no CI retry); reviewer got stricter on hard (two
# rejections → runs out of attempts → escalates).
CANDIDATE = FleetConfig("reviewer-v2-strict", {
    "easy": Behavior(ci_failures=0, review_rejections=0, build_cost_usd=0.05),
    "medium": Behavior(ci_failures=0, review_rejections=0, build_cost_usd=0.06),
    "hard": Behavior(ci_failures=1, review_rejections=2, build_cost_usd=0.06),
})

SYMBOL = {"regression": "REGRESS ", "improvement": "IMPROVE ",
          "attempts": "worse   ", "cost": "cost    ", "same": "same    "}


def main() -> None:
    report = diff(BASELINE, CANDIDATE, CORPUS)
    print(f"replay: {report.baseline.name}  vs  {report.candidate.name}"
          f"   ({len(CORPUS)} tickets)\n")
    for d in report.deltas:
        print(f"  {SYMBOL[d.kind]} {d.ticket_id}: {d.detail}")

    print(f"\n  pass rate: {report.base_pass:.0%} -> {report.cand_pass:.0%}")
    print(f"  total cost: ${report.base_cost:.2f} -> ${report.cand_cost:.2f}"
          f"   ({len(report.improvements)} improvements, {len(report.regressions)} regressions)")

    verdict = "ROLL OUT" if report.rollout_ok else "BLOCK ROLLOUT"
    print(f"\n  gate: {verdict}")
    if not report.rollout_ok:
        print("        cost fell only because hard tickets escalated instead of shipping;")
        print("        the pass-rate drop is the real signal, not the cheaper total.")


if __name__ == "__main__":
    main()
