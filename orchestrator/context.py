"""Per-project CONTEXT.md — the fleet's living memory of a codebase.

Every project the fleet builds gets a CONTEXT.md at its root: the epic goals and
the decisions from the planning interview, a module map (which ticket built which
file and why), the gotchas the postmortem agent mined, open known issues, and the
build history. It is *regenerated from the tracker* (the DB stays the source of
truth) at planning time and after every merge or escalation, and it is injected
into the builder's prompt — so an agent sent to fix a bug starts with the
project's architecture and history instead of a cold folder.

Split for testability: gather() reads the DB, render() is pure, write() touches
the repo (and commits in git mode so worktrees inherit the file).
"""

from __future__ import annotations

from pathlib import Path

from . import projects, sandbox

FILENAME = "CONTEXT.md"
PROMPT_LIMIT = 3500  # chars of context injected into a builder prompt

_HEADER = (
    "# Project context\n\n"
    "_Maintained by the agent fleet — regenerated after planning, merges and "
    "escalations. Read this before changing code. Do not edit by hand; it is "
    "overwritten from the tracker._\n"
)


def gather(cur, repo: str) -> dict:
    """Everything the tracker knows about one project folder."""
    cur.execute("""select id, title, type, state, spec, execution from tickets
                   where spec->>'repo' = %s order by created_at, id""", (repo,))
    rows = cur.fetchall()
    epics = [r for r in rows if r["type"] == "epic"]
    feats = [r for r in rows if r["type"] != "epic"]

    goals = list(dict.fromkeys((e["spec"] or {}).get("goal") or e["title"] for e in epics))
    raw_decisions = [d for e in epics for d in (e["spec"] or {}).get("decisions") or []]
    decisions = []
    seen_decisions = set()
    for decision in raw_decisions:
        key = ((decision.get("q") or "").strip(), (decision.get("a") or "").strip())
        if key not in seen_decisions:
            seen_decisions.add(key)
            decisions.append({"q": key[0], "a": key[1]})

    warnings = []
    facts = None
    try:
        stack_hint = next(((r["spec"] or {}).get("stack") for r in rows
                           if (r["spec"] or {}).get("stack")), None)
        profile = projects.detect(repo, stack_hint)
        facts = {"stack": profile.stack,
                 "checks": [item["run"] for item in profile.checks],
                 "shared_files": list(profile.shared_files)}
        hinted = projects.hint_from_answers(decisions)
        if hinted and hinted != profile.stack:
            warnings.append(f"Planning decision says {hinted}, but the repository is {profile.stack}.")
    except ValueError as exc:
        warnings.append(str(exc))

    modules: dict[str, dict] = {}
    for t in feats:
        if t["state"] != "done":
            continue
        execution = t["execution"] or {}
        if "actual_files" in execution:
            files = execution["actual_files"] or []
        else:
            files = [f for f in (t["spec"] or {}).get("files") or [] if (Path(repo) / f).exists()]
        for f in files:
            modules[f] = {"file": f, "ticket": t["id"],
                          "goal": (t["spec"] or {}).get("goal") or t["title"]}

    issues = []
    for t in feats:
        if t["state"] not in ("escalated", "blocked", "abandoned"):
            continue
        cur.execute("""select payload->>'note' as note from events
                       where ticket_id = %s and kind = 'ticket.state_changed'
                         and payload->>'note' is not null
                       order by seq desc limit 1""", (t["id"],))
        row = cur.fetchone()
        issues.append({"id": t["id"], "title": t["title"], "state": t["state"],
                       "goal": (t["spec"] or {}).get("goal") or "",
                       "note": (row or {}).get("note") or ""})

    gotchas = []
    if feats:
        cur.execute("""select id, title, body from kb_entries
                       where source_ticket = any(%s) order by id""",
                    ([t["id"] for t in feats],))
        gotchas = [dict(r) for r in cur.fetchall()]

    history = [{"id": t["id"], "title": t["title"], "state": t["state"],
                "attempts": (t["execution"] or {}).get("attempt") or 1}
               for t in feats]
    return {"repo": repo, "goals": goals, "decisions": decisions,
            "facts": facts, "warnings": warnings,
            "modules": sorted(modules.values(), key=lambda m: m["file"]),
            "issues": issues, "gotchas": gotchas, "history": history}


def render(project: dict) -> str:
    """Pure: the project dict as markdown. Empty sections are omitted."""
    out = [_HEADER]
    if project.get("goals"):
        out.append("\n## Goal\n" + "\n".join(f"- {g}" for g in project["goals"]))
    if project.get("facts"):
        facts = project["facts"]
        out.append("\n## Verified project facts\n"
                   f"- **Stack:** {facts['stack']}\n"
                   f"- **Required checks:** {', '.join(facts['checks']) or 'none'}\n"
                   f"- **Shared integration files:** "
                   f"{', '.join(facts['shared_files']) or 'none detected'}")
    if project.get("warnings"):
        out.append("\n## Context warnings\n" + "\n".join(
            f"- {warning}" for warning in project["warnings"]))
    if project.get("decisions"):
        out.append("\n## Decisions (from the planning interview — binding)\n"
                   + "\n".join(f"- **{d['q']}** {d['a']}" for d in project["decisions"]))
    if project.get("modules"):
        out.append("\n## Module map\n" + "\n".join(
            f"- `{m['file']}` — {m['goal']} ({m['ticket']})" for m in project["modules"]))
    if project.get("issues"):
        out.append("\n## Known issues (open — check these when fixing bugs)\n" + "\n".join(
            f"- **{i['id']} {i['title']}** [{i['state']}] {i['goal']}"
            + (f" — {i['note']}" if i["note"] else "") for i in project["issues"]))
    if project.get("gotchas"):
        out.append("\n## Gotchas the fleet has learned\n" + "\n".join(
            f"- **{g['id']}** {g['title']}: {g['body']}" for g in project["gotchas"]))
    if project.get("history"):
        out.append("\n## Build history\n" + "\n".join(
            f"- {h['id']} {h['title']} — {h['state']}"
            + (f" ({h['attempts']} attempts)" if h["attempts"] > 1 else "")
            for h in project["history"]))
    return "\n".join(out) + "\n"


def write(repo: Path, text: str) -> bool:
    """Write CONTEXT.md into the project; commit it in git mode so every worktree
    cut from main inherits it. No-op (and no commit noise) when unchanged."""
    repo = Path(repo)
    if not repo.is_dir():
        return False
    path = repo / FILENAME
    if path.exists() and path.read_text(encoding="utf-8", errors="replace") == text:
        return False
    path.write_text(text, encoding="utf-8")
    if sandbox.is_git_repo(repo):
        sandbox._git(["add", FILENAME], repo)
        sandbox._git(["-c", "user.name=agent-tracker", "-c", "user.email=tracker@local",
                      "commit", "-q", "-m", "context: refresh project context",
                      "--", FILENAME], repo)
    return True


def refresh_for_ticket(cur, ticket: dict) -> bool:
    """Regenerate the project's CONTEXT.md after something knowledge-changing
    happened to this ticket (merge, escalation). Projects only — no spec.repo,
    no context file."""
    repo = (ticket.get("spec") or {}).get("repo")
    if not repo:
        return False
    try:
        return write(Path(repo), render(gather(cur, repo)))
    except Exception as e:  # noqa: BLE001 — context is best-effort, never blocks the loop
        print(f"  [{ticket.get('id', '?')}] context refresh failed: {e}")
        return False


def for_prompt(repo: Path, limit: int = PROMPT_LIMIT) -> str:
    """The project's context, truncated for prompt injection ('' if absent)."""
    path = Path(repo) / FILENAME
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if len(text) > limit:
        text = text[:limit] + "\n… (truncated — full file: CONTEXT.md in the repo root)"
    return text
