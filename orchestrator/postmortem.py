"""The learning loop (design doc section 8.4).

When a ticket reaches a terminal state, a postmortem mines it into durable
learnings: KB entries (with citations back to the source ticket and a TTL, since
stale memory is worse than none) and *learned spec-lint rules* that make future
tickets carry context they'd otherwise omit. The unit of learning is the ticket.

`mine()` is pure and deterministic — a v1 stand-in for a postmortem agent, same
sim/real split as the execution backends. A real agent would read the transcripts
in runs/ and extract richer rules; the shape it returns would be identical, so the
persistence and enforcement wiring downstream never changes.
"""

from __future__ import annotations

# Files whose names imply security-sensitive work — touching them should force a
# link to the relevant KB entry so the next ticket doesn't relearn the hazard.
SENSITIVE = ("auth", "password", "hash", "crypto", "token", "secret", "security", "login")


def _slug(ticket_id: str) -> str:
    return ticket_id.lower()


def _summary(ticket: dict, files: list[str], attempts: int, abandoned: bool) -> str:
    goal = (ticket.get("spec") or {}).get("goal", "")
    parts = [f"{ticket['id']} {'abandoned' if abandoned else 'shipped'}. Goal: {goal}"]
    if files:
        parts.append(f"Files: {', '.join(files)}.")
    parts.append(f"Attempts: {attempts}.")
    return " ".join(parts)


def mine(ticket: dict, *, attempts: int = 1, abandoned: bool = False,
         feedback: list[str] | None = None) -> dict:
    """Extract learnings from a terminal ticket.

    Returns {"kb_entries": [...], "lint_rules": [...]}. Each KB entry cites its
    source ticket and carries a TTL; each lint rule fires on a file-footprint
    overlap and requires a KB link in future tickets' spec.context.
    """
    tid = ticket["id"]
    execution = ticket.get("execution") or {}
    files = sorted((execution.get("actual_files") if "actual_files" in execution
                    else (ticket.get("spec") or {}).get("files")) or [])
    kb_id = f"kb://{_slug(tid)}"
    entries = [{
        "id": kb_id,
        "title": ticket.get("title", tid),
        "body": _summary(ticket, files, attempts, abandoned),
        "source_ticket": tid,
        "ttl_days": 90,
    }]
    rules = []

    sensitive_hits = [f for f in files if any(k in f.lower() for k in SENSITIVE)]
    if sensitive_hits and not abandoned:
        rules.append({
            "id": f"rule-{_slug(tid)}",
            "description": f"tickets touching {', '.join(sensitive_hits)} must link {kb_id}",
            "match_files": sensitive_hits,
            "require_kb": kb_id,
            "source_ticket": tid,
        })

    if attempts > 1 and feedback:
        entries.append({
            "id": f"{kb_id}-gotcha",
            "title": f"{tid} gotcha ({attempts} attempts)",
            "body": "A failure preceded success here:\n" + feedback[-1][:500],
            "source_ticket": tid,
            "ttl_days": 180,
        })

    return {"kb_entries": entries, "lint_rules": rules}
