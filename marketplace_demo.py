"""Marketplace dispatch (design doc 8.1) — why calibration beats cheapest.

    python marketplace_demo.py

Three builders bid on a stream of tickets. The 'gambler' always underbids, so a
naive cheapest-bid auctioneer keeps awarding it work it then overruns. The
calibrated auctioneer gets burned once, learns the gambler's bids are worth ~3x
its quote, and routes to the reliable builder instead — for less than half the
realized spend.
"""

from __future__ import annotations

from orchestrator.marketplace import (
    NEUTRAL_REPUTATION, SimAgent, award, update_reputation,
)

AGENTS = [
    SimAgent("ace", {"easy": 0.05, "medium": 0.08, "hard": 0.12}, optimism=1.0),
    SimAgent("gambler", {"easy": 0.05, "medium": 0.20, "hard": 0.40}, optimism=0.3),
    SimAgent("plodder", {"easy": 0.07, "medium": 0.10, "hard": 0.15}, optimism=1.0),
]

STREAM = [{"id": f"M-{i}", "difficulty": d} for i, d in enumerate(
    ["medium", "hard", "medium", "hard", "easy", "medium"], start=1)]


def run(strategy: str) -> tuple[float, dict[str, float]]:
    by_id = {a.id: a for a in AGENTS}
    reputations = {a.id: NEUTRAL_REPUTATION for a in AGENTS}
    realized = 0.0
    print(f"\nstrategy: {strategy}")
    for ticket in STREAM:
        bids = [a.bid(ticket) for a in AGENTS]
        winner = award(bids, reputations, strategy)
        actual = by_id[winner.agent_id].actual_cost(ticket)
        realized += actual
        surprise = "  <- overran bid" if actual > winner.est_cost * 1.5 else ""
        print(f"  {ticket['id']} ({ticket['difficulty']:6}): "
              f"awarded {winner.agent_id:7} bid ${winner.est_cost:.3f} "
              f"-> actual ${actual:.2f}{surprise}")
        reputations[winner.agent_id] = update_reputation(
            reputations[winner.agent_id], winner.est_cost, actual)
    reps = {k: v for k, v in reputations.items() if v != NEUTRAL_REPUTATION}
    print(f"  realized spend: ${realized:.2f}   learned reputations: "
          f"{ {k: round(v, 2) for k, v in reps.items()} or '(none)'}")
    return realized, reputations


def main() -> None:
    print(f"marketplace: {len(AGENTS)} builders bid on {len(STREAM)} tickets")
    cheap, _ = run("cheapest")
    cal, _ = run("calibrated")
    print(f"\ncalibrated auctioneer spent ${cal:.2f} vs ${cheap:.2f} for cheapest-bid "
          f"— {(1 - cal / cheap):.0%} less, same tickets shipped.")


if __name__ == "__main__":
    main()
