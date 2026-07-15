"""The learning loop, in memory (design doc section 8.4) — zero cost.

    python learning_demo.py

Ships a security ticket, mines it with the same postmortem.mine() the real loop
uses, then shows the learned rule catch a NEW ticket that forgot to link the KB
entry — and pass once it links it. The fleet got stricter because of a past ticket.
"""

from __future__ import annotations

from orchestrator import postmortem, rails

SHIPPED = {
    "id": "SEC-1",
    "title": "Rotate session tokens before expiry",
    "spec": {"goal": "proactive token refresh", "files": ["auth.py", "session.py"]},
}


def show_lint(ticket: dict, rules: list[dict]) -> None:
    problems = rails.spec_lint({**ticket, "acceptance": [{"kind": "test"}],
                                "budget": dict.fromkeys(rails.REQUIRED_BUDGET_FIELDS, 1),
                                "risk": {}}) + rails.check_learned_rules(ticket, rules)
    verdict = "BLOCKED — stays in draft" if problems else "PASSES spec lint"
    print(f"  {ticket['id']} touching {sorted(rails.context_links(ticket)) or '(no links)'}: {verdict}")
    for p in problems:
        print(f"      - {p}")


def main() -> None:
    print("1. SEC-1 ships. Postmortem mines it:\n")
    learned = postmortem.mine(SHIPPED)
    for e in learned["kb_entries"]:
        print(f"   KB  {e['id']}  (ttl {e['ttl_days']}d, cites {e['source_ticket']})")
    for r in learned["lint_rules"]:
        print(f"   RULE {r['id']}: {r['description']}")
    rules = learned["lint_rules"]

    print("\n2. SEC-2 arrives touching auth.py but forgets the KB link:\n")
    violating = {"id": "SEC-2", "spec": {"goal": "add SSO", "files": ["auth.py"],
                                         "context": [{"path": "auth.py", "reason": "edit"}]}}
    show_lint(violating, rules)

    print("\n3. SEC-2 links the learned KB entry and is resubmitted:\n")
    fixed = {"id": "SEC-2", "spec": {"goal": "add SSO", "files": ["auth.py"],
                                     "context": [{"path": "auth.py", "reason": "edit"},
                                                 {"doc": "kb://sec-1"}]}}
    show_lint(fixed, rules)

    print("\n4. An unrelated ticket is never bothered by the rule:\n")
    unrelated = {"id": "DOC-1", "spec": {"goal": "update readme", "files": ["README.md"],
                                         "context": []}}
    show_lint(unrelated, rules)


if __name__ == "__main__":
    main()
