"""Deterministic rails: spec lint and the CI gate (simulated).

These are the parts that must NEVER be an LLM call. In production the CI gate
is GitHub Actions reporting via webhook; here it reads simulation hints from
the ticket's spec (spec.sim.*) so the whole lifecycle can run locally.
"""

from __future__ import annotations

REQUIRED_BUDGET_FIELDS = ("tokens", "wall_clock_minutes", "attempts", "cost_usd_cap")


def spec_lint(ticket: dict) -> list[str]:
    """Deterministic half of the draft -> ready gate. Returns problems (empty = pass).

    The judgment-call half (contradictory constraints, scope too big) is the
    gatekeeper agent's job and would run before this in production.
    """
    problems = []
    spec = ticket["spec"]
    if not spec.get("goal"):
        problems.append("spec.goal is missing")
    if spec.get("ui_review_pending"):
        problems.append("UI review pending — record a visual direction or confirm "
                        "no UI changes in the ticket")
    if not ticket["acceptance"]:
        problems.append("acceptance is empty — nothing machine-checkable to verify")
    for item in ticket["acceptance"]:
        if "kind" not in item:
            problems.append(f"acceptance item without kind: {item}")
    for field in REQUIRED_BUDGET_FIELDS:
        if field not in ticket["budget"]:
            problems.append(f"budget.{field} is missing")
    if ticket["risk"].get("irreversible") and not any(
        a.get("kind") == "human_approval" and a.get("required")
        for a in ticket["acceptance"]
    ):
        problems.append("irreversible ticket without a required human_approval item")
    return problems


def context_links(ticket: dict) -> set[str]:
    """Every doc/kb reference in spec.context, however it was written."""
    links: set[str] = set()
    for item in (ticket.get("spec") or {}).get("context") or []:
        if isinstance(item, dict):
            for key in ("doc", "kb", "ticket"):
                if item.get(key):
                    links.add(item[key])
        elif isinstance(item, str):
            links.add(item)
    return links


def check_learned_rules(ticket: dict, rules: list[dict]) -> list[str]:
    """Enforce lint rules the postmortem loop has learned from past tickets.
    A rule fires when the ticket's file footprint overlaps the rule's, and the
    required KB entry is not linked in spec.context. This is where learning bites."""
    problems = []
    files = set((ticket.get("spec") or {}).get("files") or [])
    links = context_links(ticket)
    for rule in rules:
        if files & set(rule["match_files"]) and rule["require_kb"] not in links:
            problems.append(
                f"{rule['require_kb']} must be linked in spec.context "
                f"(learned from {rule['source_ticket']})")
    return problems


def run_checks(ticket: dict) -> bool:
    """Simulated CI verdict for the current attempt.

    spec.sim.ci_failures = N means the first N attempts fail their checks.
    In production this function does not exist — CI reports over a webhook
    with its own service identity.
    """
    attempt = ticket["execution"].get("attempt", 1)
    return attempt > ticket["spec"].get("sim", {}).get("ci_failures", 0)
