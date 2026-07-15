"""Marketplace dispatch (design doc section 8.1).

Instead of assigning tickets top-down, publish a ready ticket and let builder
agents bid: estimated cost, confidence, a one-line plan. The auctioneer awards
not to the cheapest bid but to the lowest *reputation-adjusted* expected cost —
an agent that habitually underbids has its bids inflated by its track record.
After the ticket runs, the winner's reputation is updated from actual-vs-bid, so
fleet improvements show up as better calibration over time.

`award` and `update_reputation` are pure and carry the whole idea; the SimAgent
helper is a stand-in for a real bidding agent (in production the bid is the
agent's own estimate and its true cost is never exposed — only realized spend is).
"""

from __future__ import annotations

from dataclasses import dataclass

NEUTRAL_REPUTATION = 1.0  # unknown agent is trusted at face value until it has a record


@dataclass(frozen=True)
class Bid:
    agent_id: str
    est_cost: float
    confidence: float
    plan: str


def award(bids: list[Bid], reputations: dict[str, float],
          strategy: str = "calibrated") -> Bid:
    """Pick the winning bid.

    cheapest   — lowest raw bid (naive; ignores track record).
    calibrated — lowest expected real cost = est_cost * reputation, where an
                 agent's reputation is its historical actual/bid ratio (1.0 =
                 perfectly calibrated, >1 = chronically underbids).
    """
    if strategy == "cheapest":
        return min(bids, key=lambda b: b.est_cost)
    if strategy == "calibrated":
        return min(bids, key=lambda b: b.est_cost *
                   reputations.get(b.agent_id, NEUTRAL_REPUTATION))
    raise ValueError(f"unknown auction strategy: {strategy}")


def expected_cost(bid: Bid, reputation: float) -> float:
    return round(bid.est_cost * reputation, 4)


def update_reputation(reputation: float, est_cost: float, actual_cost: float,
                      alpha: float = 0.5) -> float:
    """Move reputation toward the newly observed actual/bid ratio (EMA)."""
    ratio = actual_cost / est_cost if est_cost > 0 else NEUTRAL_REPUTATION
    return round((1 - alpha) * reputation + alpha * ratio, 3)


# --- simulation helper: a stand-in bidding agent -----------------------------

@dataclass
class SimAgent:
    id: str
    true_cost: dict[str, float]   # difficulty -> real cost when THIS agent does it
    optimism: float               # bid = true_cost * optimism (<1 = underbids)

    def bid(self, ticket: dict) -> Bid:
        true = self.true_cost[ticket["difficulty"]]
        return Bid(self.id, round(true * self.optimism, 3),
                   round(min(1.0, self.optimism), 2),
                   f"handle {ticket['difficulty']} ticket")

    def actual_cost(self, ticket: dict) -> float:
        return self.true_cost[ticket["difficulty"]]
