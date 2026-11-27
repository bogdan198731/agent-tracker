"""Real-time web UI for the agent tracker.

    python -m ui.server          # from agent-tracker/, or: python agent-tracker/ui/server.py
    open http://localhost:8000

A dependency-light dashboard (Python stdlib http.server + psycopg). It is a pure
projection of the same tables the orchestrator writes — the board is the events,
exactly as the design intends. It can also drive a simulated run in a background
thread so you can watch tickets flow without a second terminal. Live runs
(real Claude workers) are still launched from the CLI; this UI observes them too.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    raise SystemExit('the UI needs: pip install "psycopg[binary]"')

from orchestrator import orchestrator as orch  # noqa: E402
from orchestrator import (agent_profiles, backends, calibrate, cancellation, codex_live,
                          context, dispatcher, ollama_live, planner, pool, projects,
                          runners, sandbox, services)  # noqa: E402

DSN = orch.DSN
INDEX_PATH = Path(__file__).parent / "index.html"
PORT = 8000

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


def _host_of(value: str | None) -> str | None:
    """The bare host of a Host header or an Origin/Referer URL, port stripped."""
    if not value:
        return None
    if "//" in value:
        value = urlparse(value).netloc
    host = value.strip().lower()
    if host.startswith("["):                       # [::1]:8000
        return host.split("]")[0] + "]"
    return host.split(":")[0]


def request_blocked(headers, method: str) -> str | None:
    """Reject browser requests that did not come from this dashboard itself.

    The server is loopback-only, but a hostile page in the operator's browser
    can still fire cross-site POSTs at localhost (classic CSRF — /api/build
    spends real money, /api/reset wipes the board), and DNS rebinding can make
    a remote origin read local responses. Rule: the Host header must be a
    loopback host on every request, and a present Origin (or Referer) on a
    POST must be loopback too. Clients that send neither header (curl,
    scripts, tests) are untouched — CSRF is a browser problem."""
    host = _host_of(headers.get("Host"))
    if host is not None and host not in _LOOPBACK_HOSTS:
        return f"non-local Host '{host}'"
    if method == "POST":
        source = _host_of(headers.get("Origin") or headers.get("Referer"))
        if source is not None and source not in _LOOPBACK_HOSTS:
            return f"cross-site request from '{source}'"
    return None


_run_lock = threading.Lock()
# sim and live share the module-global backend, so a sim run is exclusive; but several
# live builds may run at once — they share one live thread pool and build concurrently.
_run_state: dict = {"sim": False, "live": set()}   # live = set of ticket ids in flight
_SIM_BACKEND = orch.BACKEND            # the simulated backend the UI uses by default
_SIM_POOL = orch.POOL                  # inline pool that pairs with the sim backend
_LIVE_BACKEND = backends.LiveBackend()  # real agents, for the per-ticket Build live button
_LIVE_POOL = pool.select(True, dispatcher.WIP_LIMIT)

# Three bounded recovery cycles can legitimately involve several builder/reviewer
# calls. These defaults cover that workflow while the paid-provider cap remains a
# separate hard guard. Humans can still lower either dimension per ticket.
BUDGET = {"tokens": 8_000_000, "wall_clock_minutes": 90, "attempts": 3, "cost_usd_cap": 15}
ACCEPT = [{"kind": "test", "run": "true", "expect": "exit 0"},
          {"kind": "review", "approver": "agent:reviewer"}]

# A batch chosen to show the whole system: a clean ship, a CI retry, a review
# bounce, an under-budgeted ticket that escalates to the human queue, and a
# file conflict that serializes two tickets while a third runs in parallel.
DEMO = [
    ("D-1", "Add health-check endpoint", "easy", ["health.py"], {}),
    ("D-2", "Fix flaky upload test", "medium", ["upload.py"], {"ci_failures": 1}),
    ("D-3", "Refactor rate limiter", "medium", ["rate.py"], {"review_rejections": 1}),
    ("D-4", "Migrate billing to new API", "hard", ["billing.py"], {"build_cost": 20}),
    ("D-5", "Index the search table", "medium", ["search.py"], {}),
    ("D-6", "Cache search results", "medium", ["search.py"], {}),   # conflicts D-5
    ("D-7", "Tidy the changelog", "easy", ["changelog.md"], {}),
]


def snapshot(conn) -> dict:
    with conn.cursor(row_factory=dict_row) as cur:
        # issue/stopped let the attention strip say why a ticket is stuck without a
        # detail fetch per card; the issue is clipped because this runs every poll.
        cur.execute("""select id, title, state, priority, parent_id,
                              execution->>'assignee' as assignee,
                              execution->>'attempt'  as attempt,
                              spec->>'difficulty'    as difficulty,
                              spec->>'agent'         as pinned,
                              left(execution->>'recovery_issue', 240) as issue,
                              coalesce(execution->>'human_stopped' = 'true', false) as stopped
                       from tickets where type <> 'epic' order by priority, created_at""")
        tickets = cur.fetchall()
        cur.execute("""select seq, ticket_id, kind, actor, payload,
                              to_char(created_at, 'HH24:MI:SS') as t
                       from events order by seq desc limit 60""")
        events = cur.fetchall()
        cur.execute("select coalesce(sum(usd), 0)::float as total from spend_ledger")
        spend = cur.fetchone()["total"]
        cur.execute("""select id, model, coalesce(reputation->>'rep','1.0') as rep,
                              reputation->>'base_url' as base,
                              reputation->'true_cost' as true_cost,
                              reputation->'calibration' as cal,
                              specialty, hooks, active
                       from agents order by id""")
        agents = cur.fetchall()
        cur.execute("select id, title, left(context->>'note', 240) as note from human_queue")
        human_queue = cur.fetchall()
        cur.execute("select count(*)::int as events from events")
        counts = {"events": cur.fetchone()["events"]}
        cur.execute("""select distinct spec->>'repo' as repo from tickets
                       where spec->>'repo' is not null order by repo""")
        repos = [row["repo"] for row in cur.fetchall()]
        cur.execute("""select e.id, e.title, e.spec->>'goal' as goal,
                              count(c.id)::int as total,
                              count(c.id) filter (where c.state = 'done')::int as done,
                              count(c.id) filter (where c.state::text != all(%s))::int as open
                       from tickets e left join tickets c on c.parent_id = e.id
                       where e.type = 'epic' group by e.id order by e.id""",
                    (orch.WAITING_ON_OTHERS,))
        epics = cur.fetchall()
    live = _run_state["live"]
    label = "run" if _run_state["sim"] else (f"building {', '.join(sorted(live))}" if live else "")
    codex_used = any(runners.provider_of(a.get("model")) == "codex" for a in agents)
    health = {"ollama": ollama_live.health()}
    if codex_used:
        health["codex"] = codex_live.health()
    environments = [env for repo in repos if (env := services.environment(repo))["configured"]]
    return {"tickets": tickets, "events": events, "spend_total": spend,
            "agents": agents, "human_queue": human_queue, "counts": counts,
            "epics": epics, "building": sorted(live),
            "running": _run_state["sim"] or bool(live), "running_label": label,
            "market": orch.MARKET, "health": health, "environments": environments,
            "agent_catalog": agent_profiles.catalog()}


DIFFICULTIES = {"easy", "medium", "hard"}


def _stack_choice(value, *, allow_planner: bool = False) -> str | None:
    stack = str(value or "").strip().lower()
    if not stack:
        return None
    if stack == planner.PLANNER_STACK:
        if allow_planner:
            return stack
        raise ValueError("planner-selected stacks are available only when planning an epic")
    if stack not in projects.KNOWN_STACKS:
        raise ValueError(f"unsupported project type: {stack}")
    return stack


def _read_transcripts(ticket_id: str) -> list[dict]:
    """The builder/reviewer/diff transcripts a live run wrote for this ticket."""
    d = sandbox.RUNS / ticket_id.lower()
    out = []
    if d.exists():
        for p in sorted(d.glob("attempt-*.md")):
            parts = p.stem.split("-")            # attempt-<n>-<role>
            out.append({"attempt": parts[1] if len(parts) > 1 else "?",
                        "role": "-".join(parts[2:]) if len(parts) > 2 else "?",
                        "text": p.read_text(encoding="utf-8", errors="replace")})
    return out


def ticket_detail(conn, ticket_id: str) -> dict:
    """Everything the dashboard needs to explain what happened to one ticket:
    the full event timeline, per-attempt spend vs budget, and the transcripts."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""select id, type, title, state, priority, created_at, parent_id,
                              spec, acceptance, budget, risk, execution, links
                       from tickets where id = %s""", (ticket_id,))
        t = cur.fetchone()
        if t is None:
            return {"error": f"ticket {ticket_id} not found"}
        cur.execute("""select kind, actor, payload, to_char(created_at,'HH24:MI:SS') as t
                       from events where ticket_id = %s order by seq""", (ticket_id,))
        events = cur.fetchall()
        cur.execute("""select attempt, tokens, usd::float as usd, role, wall_clock_seconds
                       from spend_ledger where ticket_id = %s order by seq""", (ticket_id,))
        spend_rows = cur.fetchall()
        cur.execute("""select id, source_ticket from kb_entries
                       where source_ticket = %s order by id""", (ticket_id,))
        kb = cur.fetchall()
        cur.execute("select id, specialty from agents where active order by id")
        active = cur.fetchall()
    cap = float((t["budget"] or {}).get("cost_usd_cap") or 0)
    total = round(sum(r["usd"] for r in spend_rows), 4)
    return {"ticket": t, "events": events, "kb": kb,
            "spend": {"cap": cap, "total": total, "rows": spend_rows},
            "transcripts": _read_transcripts(ticket_id),
            "building": ticket_id in _run_state["live"],
            "agents": [r["id"] for r in active],
            # lets the pin selector say what each agent is ("codex — UI designer")
            "agent_types": {r["id"]: agent_profiles.specialty_label(r["specialty"])
                            for r in active}}


_pick_lock = threading.Lock()


def pick_folder() -> dict:
    """Open the native Windows folder picker on this machine (the server and the
    browser are the same box for this local tool) and return the chosen path."""
    if os.name != "nt":
        raise ValueError("native folder browsing is only wired up for Windows")
    if not _pick_lock.acquire(blocking=False):
        return {"path": None, "note": "a folder dialog is already open"}
    try:
        script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$owner = New-Object System.Windows.Forms.Form -Property @{TopMost=$true};"
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
            "$d.Description = 'Choose the target folder for agent builds';"
            "$d.ShowNewFolderButton = $true;"
            "if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK)"
            "{ Write-Output $d.SelectedPath }"
        )
        r = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                           capture_output=True, text=True, timeout=300)
        path = (r.stdout or "").strip()
        return {"path": path or None}
    finally:
        _pick_lock.release()


def start_environment(conn, data: dict) -> dict:
    """Human-gated start of the services declared by a project already on the board."""
    requested = (data.get("repo") or "").strip()
    if not requested:
        raise ValueError("repo is required")
    repo = str(Path(requested).expanduser().resolve())
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""select 1 from tickets where spec->>'repo' = %s limit 1""", (repo,))
        if cur.fetchone() is None:
            raise ValueError("the requested repository is not attached to this board")
        cur.execute(
            """insert into events (ticket_id, kind, payload, actor)
               values (null, 'environment.start_requested', %s::jsonb, 'human:ui')""",
            (json.dumps({"repo": repo}),),
        )
    conn.commit()
    try:
        result = services.start_all(repo)
    except (services.ServiceFailure, ValueError) as exc:
        code = getattr(exc, "code", "configuration_schema")
        service_id = getattr(exc, "service_id", "environment")
        detail = getattr(exc, "detail", str(exc))
        with conn.cursor() as cur:
            cur.execute(
                """insert into events (ticket_id, kind, payload, actor)
                   values (null, 'environment.start_failed', %s::jsonb,
                           'system:service-supervisor')""",
                (json.dumps({"repo": repo, "service": service_id,
                             "code": code, "detail": detail[-1500:]}),),
            )
        conn.commit()
        raise ValueError(str(exc)) from exc
    with conn.cursor() as cur:
        cur.execute(
            """insert into events (ticket_id, kind, payload, actor)
               values (null, 'environment.ready', %s::jsonb,
                       'system:service-supervisor')""",
            (json.dumps({"repo": repo, "services": [item["id"] for item in result]}),),
        )
    conn.commit()
    return {"repo": repo, "services": result}


def git_init(folder: Path) -> None:
    """Turn a plain folder into a git repo with an initial commit, so a live build
    gets isolation (worktree + branch + merge) without the user touching git."""
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / ".git").exists():
        return
    steps = (["init", "-q"], ["checkout", "-q", "-b", "main"],
             ["config", "user.name", "agent-tracker"], ["config", "user.email", "tracker@local"],
             ["add", "-A"], ["commit", "-q", "-m", "Initial commit", "--allow-empty"])
    for args in steps:
        r = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True)
        if r.returncode != 0:
            raise ValueError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[:200]}")


def _record_ui_template_decisions(cur, ticket_id: str,
                                  decisions: list[dict]) -> None:
    """Write the human's visual-direction gate choice to the event log."""
    for decision in decisions:
        if decision.get("kind") != planner.UI_TEMPLATE_KIND:
            continue
        payload = {"question": decision["q"], "answer": decision["a"],
                   "option_id": decision.get("option_id")}
        cur.execute(
            """insert into events (ticket_id, kind, payload, actor)
               values (%s,'human.ui_template_selected',%s::jsonb,'human:ui')""",
            (ticket_id, json.dumps(payload)))


def create_ticket(conn, data: dict) -> dict:
    """Save a draft, holding unresolved UI decisions at the spec-lint gate.

    Raise ValueError on bad input so the client shows a clear message.
    """
    title = (data.get("title") or "").strip()
    goal = (data.get("goal") or "").strip()
    if not title:
        raise ValueError("title is required")
    if not goal:
        raise ValueError("goal is required (spec-lint rejects a ticket without one)")
    files = [f.strip() for f in (data.get("files") or "").split(",") if f.strip()]
    difficulty = data.get("difficulty") if data.get("difficulty") in DIFFICULTIES else "medium"
    irreversible = bool(data.get("irreversible"))
    repo = (data.get("repo") or "").strip()
    stack_choice = _stack_choice(data.get("stack"))
    decisions = planner.normalize_answers(data.get("answers"))

    spec = {"goal": goal, "difficulty": difficulty}
    if data.get("ui_review_pending"):
        spec["ui_review_pending"] = True
    if decisions:
        spec["decisions"] = decisions
    if files:
        spec["files"] = files
    if repo:                                    # where a live run generates the code
        p = Path(repo)
        if p.exists() and not p.is_dir():
            raise ValueError(f"'{repo}' is a file, not a folder")
        if data.get("git_init"):                # opt in to isolation (git worktree flow)
            git_init(p)
        # A git repo builds in an isolated worktree; any other folder is edited in
        # place (plain mode) and created if it doesn't exist yet.
        profile = projects.detect(p, stack_choice)
        projects.validate_files(files, profile.stack)
        if profile.is_new:
            files = list(dict.fromkeys([*files, *profile.shared_files]))
            spec["files"] = files
        spec.update({"repo": str(profile.root), "stack": profile.stack,
                     "project_checks": [item["run"] for item in profile.checks]})
        shared = [f for f in files if f in set(profile.shared_files)]
        if shared:
            spec["shared_files"] = shared
        acceptance = profile.acceptance()
    else:
        acceptance = [{"kind": "review", "approver": "agent:reviewer"}]
    if irreversible:
        acceptance.append({"kind": "human_approval", "required": True})
    risk = {"level": "high" if irreversible else "low", "irreversible": irreversible}

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(r"""select coalesce(max(substring(id from '^UI-(\d+)$')::int), 0) + 1 as n
                        from tickets where id ~ '^UI-\d+$'""")
        tid = f"UI-{cur.fetchone()['n']}"
        cur.execute(
            """insert into tickets (id, type, title, created_by, spec, acceptance, budget, risk)
               values (%s,'feature',%s,'human:ui',%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb)""",
            (tid, title, json.dumps(spec), json.dumps(acceptance),
             json.dumps(BUDGET), json.dumps(risk)))
        cur.execute("insert into events (ticket_id, kind, actor) values (%s,'ticket.created','human:ui')",
                    (tid,))
        _record_ui_template_decisions(cur, tid, decisions)
        if spec.get("ui_review_pending"):
            cur.execute("""insert into events (ticket_id, kind, actor)
                           values (%s,'ticket.ui_review_pending','human:ui')""", (tid,))
    conn.commit()
    # 'git' reflects the mode a live build will use: isolated worktree vs edit-in-place.
    return {"id": tid, "git": bool(repo and (Path(repo) / ".git").exists()),
            "ui_review_pending": bool(spec.get("ui_review_pending"))}


def create_agent(conn, data: dict) -> str:
    """Register (or update) a builder agent in the marketplace roster. The
    reputation jsonb carries the sim bidding profile: optimism (how much it
    underbids) and per-difficulty true cost. rep starts at 1.0 (trusted)."""
    aid = (data.get("id") or "").strip()
    model = (data.get("model") or "").strip()
    if not aid:
        raise ValueError("agent id is required")
    if not model:
        raise ValueError("model is required")

    def num(key: str, default: float) -> float:
        try:
            return float(data.get(key, default))
        except (TypeError, ValueError):
            return default

    reputation = {
        "rep": 1.0,
        "optimism": max(0.1, min(1.0, num("optimism", 1.0))),
        "true_cost": {"easy": num("easy", 0.05), "medium": num("medium", 0.10),
                      "hard": num("hard", 0.15)},
    }
    base = (data.get("base_url") or "").strip()
    if base:                                    # per-agent OpenAI-compatible endpoint
        reputation["base_url"] = base
    specialty = agent_profiles.normalize_specialty(data.get("specialty"))
    role = agent_profiles.agent_role(specialty)
    with conn.cursor() as cur:
        # Re-registering keeps the agent's hooks: they are operator gates, not profile.
        cur.execute(
            """insert into agents (id, role, model, reputation, active, specialty)
               values (%s, %s, %s, %s::jsonb, true, %s)
               on conflict (id) do update
                 set role = excluded.role, model = excluded.model,
                     reputation = excluded.reputation, active = true,
                     specialty = excluded.specialty""",
            (aid, role, model, json.dumps(reputation), specialty))
        _agent_event(cur, "agent.registered", aid,
                     {"model": model, "role": role, "specialty": specialty,
                      "base_url": base or None})
    conn.commit()
    # The API key is never stored in the DB — it's read from this env var (or the
    # global AGENT_TRACKER_OPENAI_KEY). Tell the operator which one to set.
    return {"id": aid,
            "key_env": (runners.key_env_for(aid)
                        if base and runners.provider_of(model) != "ollama" else None)}


def register_ollama(conn) -> dict:
    """Detect the local Ollama server and enroll its best installed coding model."""
    return create_agent(conn, ollama_live.agent_values(ollama_live.health(force=True)))


def _agent_event(cur, kind: str, aid: str, payload: dict) -> None:
    """Roster changes are human interventions on the fleet, so they are audited
    in the same event log as ticket work (with no ticket attached)."""
    cur.execute("""insert into events (ticket_id, kind, payload, actor)
                   values (null, %s, %s::jsonb, 'human:ui')""",
                (kind, json.dumps({"agent": aid, **payload})))


def delete_agent(conn, aid: str) -> None:
    with conn.cursor() as cur:
        cur.execute("delete from agents where id = %s", (aid,))
        if cur.rowcount:
            _agent_event(cur, "agent.removed", aid, {})
    conn.commit()


def _locked_agent(cur, aid: str) -> dict:
    cur.execute("select id, role, specialty, hooks from agents where id = %s for update", (aid,))
    row = cur.fetchone()
    if row is None:
        raise ValueError(f"no such agent: {aid}")
    return row


def update_agent(conn, data: dict) -> dict:
    """Change an agent's type. Tickets already dispatched keep the type they were
    given; the new one applies from the agent's next dispatch."""
    aid = (data.get("id") or "").strip()
    specialty = agent_profiles.normalize_specialty(data.get("specialty"))
    role = agent_profiles.agent_role(specialty)
    with conn.cursor(row_factory=dict_row) as cur:
        row = _locked_agent(cur, aid)
        if row["specialty"] != specialty or row.get("role") != role:
            cur.execute("update agents set role = %s, specialty = %s where id = %s",
                        (role, specialty, aid))
            _agent_event(cur, "agent.type_changed", aid,
                         {"from": row["specialty"], "to": specialty, "role": role})
    conn.commit()
    return {"id": aid, "specialty": specialty}


def add_agent_hook(conn, data: dict) -> dict:
    """Attach a command to an agent's gates. It runs on the agent's next dispatch;
    tickets already in flight keep the hooks they were dispatched with."""
    aid = (data.get("agent") or "").strip()
    hook = agent_profiles.make_hook(data.get("when"), data.get("run"), data.get("timeout"))
    with conn.cursor(row_factory=dict_row) as cur:
        row = _locked_agent(cur, aid)
        hooks = list(row["hooks"] or [])
        if len(hooks) >= agent_profiles.MAX_HOOKS_PER_AGENT:
            raise ValueError(f"{aid} already has {len(hooks)} hooks; remove one first")
        hooks.append(hook)
        cur.execute("update agents set hooks = %s::jsonb where id = %s", (json.dumps(hooks), aid))
        _agent_event(cur, "agent.hook_added", aid, {"hook": hook})
    conn.commit()
    return {"id": aid, "hook": hook}


def delete_agent_hook(conn, aid: str, hook_id: str) -> dict:
    with conn.cursor(row_factory=dict_row) as cur:
        row = _locked_agent(cur, aid)
        hooks = list(row["hooks"] or [])
        kept = [h for h in hooks if h.get("id") != hook_id]
        if len(kept) == len(hooks):
            raise ValueError(f"{aid} has no hook {hook_id}")
        removed = next(h for h in hooks if h.get("id") == hook_id)
        cur.execute("update agents set hooks = %s::jsonb where id = %s", (json.dumps(kept), aid))
        _agent_event(cur, "agent.hook_removed", aid, {"hook": removed})
    conn.commit()
    return {"id": aid, "removed": hook_id}


_cal_lock = threading.Lock()
_calibrating: set[str] = set()


def _merge_reputation(conn, aid: str, patch: dict) -> None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select reputation from agents where id = %s for update", (aid,))
        row = cur.fetchone()
        if row is None:
            return
        rep = dict(row["reputation"] or {})
        rep.update(patch)
        cur.execute("update agents set reputation = %s::jsonb where id = %s",
                    (json.dumps(rep), aid))
    conn.commit()


def _cal_worker(aid: str, model: str, base: str | None) -> None:
    try:
        res = calibrate.run(aid, model, base)
        patch = {"calibration": {**res, "status": "done",
                                 "at": time.strftime("%Y-%m-%d %H:%M:%S")}}
        if res["passed"]:   # a failed run measures nothing worth bidding with
            patch["true_cost"] = res["true_cost"]
            patch["optimism"] = 1.0            # measured, not promised
        else:
            patch["calibration"].pop("true_cost", None)
    except Exception as e:                     # endpoint down, key missing, ...
        patch = {"calibration": {"status": "error", "error": str(e)[:300],
                                 "at": time.strftime("%Y-%m-%d %H:%M:%S")}}
    try:
        with psycopg.connect(DSN) as conn:
            _merge_reputation(conn, aid, patch)
    finally:
        with _cal_lock:
            _calibrating.discard(aid)


def calibrate_agent(conn, aid: str) -> dict:
    """Benchmark a registered agent against its real endpoint (spends a little of
    its model budget) and seed its auction cost profile from the measurement."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select id, model, reputation from agents where id = %s", (aid,))
        a = cur.fetchone()
    if a is None:
        raise ValueError(f"no such agent: {aid}")
    with _cal_lock:
        if aid in _calibrating:
            return {"started": False, "note": f"{aid} is already calibrating"}
        _calibrating.add(aid)
    _merge_reputation(conn, aid, {"calibration": {"status": "running",
                                                  "at": time.strftime("%Y-%m-%d %H:%M:%S")}})
    base = (a["reputation"] or {}).get("base_url")
    threading.Thread(target=_cal_worker, args=(aid, a["model"], base), daemon=True).start()
    return {"started": True}


def _planner_proposer(conn) -> tuple[object, list[dict]]:
    """Roster-aware, stateful proposer for one planning request.

    If a provider reaches capacity during stack selection, later decomposition
    calls in the same request stay on the selected fallback instead of retrying
    the exhausted account.
    """
    routing = {"assignee": "planner-1",
               "model": os.environ.get("AGENT_TRACKER_PLANNER_MODEL"),
               "endpoint": {}}
    with conn.cursor(row_factory=dict_row) as cur:
        routing["provider_fallbacks"] = orch.provider_failover_routes(
            cur, {"spec": {"difficulty": "medium"}}, routing,
            roles=("planner", "builder"))
    failovers: list[dict] = []

    def propose(prompt: str) -> str:
        captured: list[dict] = []
        text = runners.run_planner(prompt, routing, captured.append)
        if captured:
            failover = captured[-1]
            failovers.extend(captured)
            selected = failover["to"]
            routing.update({"assignee": selected.get("agent_id"),
                            "model": selected.get("model"),
                            "endpoint": selected.get("endpoint") or {},
                            "provider_fallbacks": failover.get("remaining") or []})
        return text

    return propose, failovers


def _record_planner_failovers(conn, failovers: list[dict],
                              ticket_id: str | None = None) -> None:
    if not failovers:
        return
    with conn.cursor() as cur:
        for failover in failovers:
            orch.record_provider_failover(
                cur, ticket_id, {"provider_failover": failover})


def epic_questions(conn, data: dict) -> dict:
    """Stage one of planning: the planner agent reads the epic and asks the human
    the questions whose answers would most change the plan (language, storage,
    architecture...). UI-only mode exposes the same visual-direction gate to
    direct tickets. One LLM call; no ticket writes until the decision is made."""
    goal = (data.get("goal") or "").strip()
    if not goal:
        raise ValueError("epic goal is required")
    ui_only = bool(data.get("ui_only"))
    n = 1 if ui_only else max(1, min(8, int(data.get("max_questions") or 5)))
    propose, failovers = _planner_proposer(conn)
    questions = planner.interview(goal, propose, n, ui_only=ui_only)
    if ui_only:
        questions = [q for q in questions
                     if q.get("kind") == planner.UI_TEMPLATE_KIND][:1]
    _record_planner_failovers(conn, failovers)
    conn.commit()
    return {"questions": questions}


def plan_epic(conn, data: dict) -> dict:
    """The planner agent (design §5): decompose an epic into linked child tickets.
    The epic is a done record; its children flow through the fleet, the dispatcher
    parallelizing independents and serializing dependents via blocked_by."""
    goal = (data.get("goal") or "").strip()
    if not goal:
        raise ValueError("epic goal is required")
    answers = planner.normalize_answers(data.get("answers"))
    repo = (data.get("repo") or "").strip() or None
    stack_choice = _stack_choice(data.get("stack"), allow_planner=True)
    if repo:
        p = Path(repo)
        if p.exists() and not p.is_dir():
            raise ValueError(f"'{repo}' is a file, not a folder")
        if data.get("git_init"):
            git_init(p)
        repo = str(p.expanduser().resolve())
    max_tickets = max(1, min(20, int(data.get("max_tickets") or 6)))

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(r"""select coalesce(max(substring(id from '^EPIC-(\d+)$')::int), 0) + 1 as n
                        from tickets where id ~ '^EPIC-\d+$'""")
        epic_id = f"EPIC-{cur.fetchone()['n']}"

    propose, failovers = _planner_proposer(conn)
    tickets = planner.plan(epic_id, goal, propose, repo, max_tickets, answers, stack_choice)
    if not tickets:
        raise ValueError("the planner produced no tickets")
    resolved_stack = (tickets[0].get("spec") or {}).get("stack")

    with conn.cursor() as cur:
        planner_actor = (f"agent:{failovers[-1]['to'].get('agent_id')}"
                         if failovers else "agent:planner-1")
        espec = {"goal": goal}
        if repo:
            espec["repo"] = repo
            if resolved_stack:
                espec["stack"] = resolved_stack
        if answers:            # the interview's decisions travel with the epic
            espec["decisions"] = answers
        cur.execute(
            """insert into tickets (id, type, title, created_by, state, spec, acceptance, budget, risk)
               values (%s,'epic',%s,'human:ui','done',%s::jsonb,'[]'::jsonb,%s::jsonb,'{}'::jsonb)""",
            (epic_id, goal[:80], json.dumps(espec), json.dumps(BUDGET)))
        for failover in failovers:
            orch.record_provider_failover(
                cur, epic_id, {"provider_failover": failover})
        cur.execute("""insert into events (ticket_id, kind, payload, actor)
                       values (%s,'epic.planned',%s::jsonb,%s)""",
                    (epic_id, json.dumps({"tickets": [t["id"] for t in tickets]}),
                     planner_actor))
        _record_ui_template_decisions(cur, epic_id, answers)
        for t in tickets:
            links = {"blocks": [], "blocked_by": t["blocked_by"], "relates": []}
            cur.execute(
                """insert into tickets (id, type, title, parent_id, created_by, spec, acceptance, budget, risk, links)
                   values (%s,'feature',%s,%s,'human:ui',%s::jsonb,%s::jsonb,%s::jsonb,
                           '{"level":"low","irreversible":false}'::jsonb,%s::jsonb)""",
                (t["id"], t["title"], epic_id, json.dumps(t["spec"]),
                 json.dumps(t["acceptance"]), json.dumps(BUDGET), json.dumps(links)))
            cur.execute("insert into events (ticket_id, kind, actor) values (%s,'ticket.created',%s)",
                        (t["id"], planner_actor))
    conn.commit()
    if repo:  # seed the project's CONTEXT.md so the first builder already knows the decisions
        with conn.cursor(row_factory=dict_row) as cur:
            context.refresh_for_ticket(cur, {"id": epic_id, "spec": espec})
    return {"epic": epic_id, "tickets": [t["id"] for t in tickets],
            "stack": resolved_stack}


def epic_detail(conn, epic_id: str) -> dict:
    """The epic's dependency graph: children with their states, footprints and
    blocked_by links — everything the DAG view needs, refreshed per poll so the
    wave of parallel work is visible moving through the plan."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select id, title, spec from tickets where id = %s and type = 'epic'",
                    (epic_id,))
        e = cur.fetchone()
        if e is None:
            raise ValueError(f"no such epic: {epic_id}")
        cur.execute("""select id, title, state,
                              coalesce(links->'blocked_by', '[]'::jsonb) as blocked_by,
                              coalesce(spec->'files', '[]'::jsonb) as files,
                              spec->>'goal' as goal,
                              execution->>'assignee' as assignee
                       from tickets where parent_id = %s order by id""", (epic_id,))
        children = cur.fetchall()
    live = _run_state["live"]
    return {"epic": {"id": e["id"], "goal": (e["spec"] or {}).get("goal") or e["title"],
                     "decisions": (e["spec"] or {}).get("decisions") or []},
            "children": children,
            "building": [c["id"] for c in children if c["id"] in live]}


def analytics(conn) -> dict:
    """Cost actuals from the ledger — what the marketplace's reputation numbers are
    approximating, made visible: spend split by role, per-agent cost per SHIPPED
    ticket (the metric that matters), and the tickets burning the most money."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""select coalesce(sum(usd),0)::float as usd,
                              coalesce(sum(tokens),0)::bigint as tokens from spend_ledger""")
        totals = cur.fetchone()
        cur.execute("""select count(*) filter (where state = 'done')::int as done,
                              count(*) filter (where state = 'escalated')::int as escalated
                       from tickets where type <> 'epic'""")
        counts = cur.fetchone()
        cur.execute("""select role, sum(usd)::float as usd, sum(tokens)::bigint as tokens
                       from spend_ledger group by role order by role""")
        by_role = cur.fetchall()
        cur.execute("""select t.execution->>'assignee' as agent,
                              count(distinct t.id) filter (where t.state = 'done')::int as shipped,
                              count(distinct t.id)::int as worked,
                              sum(s.usd)::float as usd,
                              max((t.execution->>'attempt')::int)::int as max_attempts
                       from spend_ledger s join tickets t on t.id = s.ticket_id
                       where t.execution->>'assignee' is not null and s.role = 'builder'
                       group by 1 order by usd desc""")
        agents = cur.fetchall()
        for a in agents:  # $ per shipped ticket — the honest efficiency number
            a["per_shipped"] = round(a["usd"] / a["shipped"], 4) if a["shipped"] else None
        cur.execute("""select s.ticket_id as id, t.state, sum(s.usd)::float as usd,
                              count(distinct s.attempt)::int as attempts
                       from spend_ledger s join tickets t on t.id = s.ticket_id
                       group by 1, 2 order by usd desc limit 5""")
        top = cur.fetchall()
    per_shipped = round(totals["usd"] / counts["done"], 4) if counts["done"] else None
    return {"totals": {**totals, "done": counts["done"], "escalated": counts["escalated"],
                       "per_shipped": per_shipped},
            "by_role": by_role, "agents": agents, "top_tickets": top}


def load_demo(conn) -> None:
    reset(conn)
    with conn.cursor() as cur:
        for tid, title, diff, files, sim in DEMO:
            spec = {"goal": title, "difficulty": diff, "files": files}
            if sim:
                spec["sim"] = sim
            cur.execute(
                """insert into tickets (id, type, title, created_by, spec, acceptance, budget, risk)
                   values (%s,'feature',%s,'human:ui',%s::jsonb,%s::jsonb,%s::jsonb,
                           '{"level":"low","irreversible":false}'::jsonb)""",
                (tid, title, json.dumps(spec), json.dumps(ACCEPT), json.dumps(BUDGET)))
            cur.execute("insert into events (ticket_id, kind, actor) values (%s,'ticket.created','human:ui')",
                        (tid,))
    conn.commit()


# Every table that belongs to a board, children before the tickets they reference.
BOARD_TABLES = ("events", "transitions_log", "spend_ledger", "kb_entries", "lint_rules", "tickets")
ARCHIVES = sandbox.ROOT / "archives"


def reset(conn) -> None:
    with conn.cursor() as cur:
        for table in BOARD_TABLES:
            cur.execute(f"delete from {table}")
    conn.commit()
    # Ticket ids restart after a reset (EPIC-1, ...), so run artifacts of the DELETED
    # tickets must go too — otherwise a new ticket inherits a namesake's transcripts.
    import shutil
    for d in (sandbox.RUNS, sandbox.SANDBOXES):
        if d.exists():
            for child in d.iterdir():
                shutil.rmtree(child, ignore_errors=True)


def _archive_summary(tables: dict) -> dict:
    tickets = [t for t in tables["tickets"] if t.get("type") != "epic"]
    states: dict[str, int] = {}
    for ticket in tickets:
        states[ticket["state"]] = states.get(ticket["state"], 0) + 1
    times = sorted(str(e["created_at"]) for e in tables["events"] if e.get("created_at"))
    return {"tickets": len(tickets), "states": states,
            "epics": [{"id": t["id"], "title": t["title"]}
                      for t in tables["tickets"] if t.get("type") == "epic"][:50],
            "events": len(tables["events"]),
            "spend_usd": round(sum(float(r.get("usd") or 0) for r in tables["spend_ledger"]), 4),
            "first_event": times[0] if times else None, "last_event": times[-1] if times else None}


def archive_board(conn, data: dict) -> dict:
    """Keep the whole board, then start a new one (Reset keeps nothing).

    Every board table's rows are saved as one board_archives row. Each live git
    sandbox's work, uncommitted edits included, is committed and tagged in its
    project repo as archive/board-<n>/<ticket>, and run transcripts move to
    archives/board-<n>/runs. Then the board is cleared like a reset. Registered
    agents and their reputation are not part of a board and stay."""
    if _run_state["sim"] or _run_state["live"]:
        running = "a run" if _run_state["sim"] else "builds of " + ", ".join(sorted(_run_state["live"]))
        raise ValueError(f"{running} is in progress; wait for it to finish or stop it, then archive")
    name = " ".join(str(data.get("name") or "").split())[:120] or time.strftime("Board %Y-%m-%d %H:%M")
    import shutil
    with conn.cursor(row_factory=dict_row) as cur:
        tables = {}
        for table in BOARD_TABLES:
            cur.execute(f"select coalesce(json_agg(row_to_json(x)), '[]'::json) as rows from {table} x")
            tables[table] = cur.fetchone()["rows"]
        summary = _archive_summary(tables)
        cur.execute("""insert into board_archives (name, summary, data)
                       values (%s, %s::jsonb, %s::jsonb) returning id""",
                    (name, json.dumps(summary), json.dumps(tables, default=str)))
        archive_id = cur.fetchone()["id"]

        tags, problems = [], []
        for ticket in tables["tickets"]:
            if not sandbox.worktree_path(ticket["id"]).is_dir():
                continue
            try:
                tag = sandbox.archive(ticket, tag=f"archive/board-{archive_id}/{ticket['id'].lower()}")
            except Exception as exc:  # noqa: BLE001 — one stuck sandbox must not lose the archive
                problems.append(f"{ticket['id']}: {exc}")
                continue
            if tag:
                tags.append({"ticket": ticket["id"], "repo": str(sandbox.repo_for(ticket)), "tag": tag})
        runs = ARCHIVES / f"board-{archive_id}" / "runs"
        moved = 0
        if sandbox.RUNS.is_dir():
            for child in list(sandbox.RUNS.iterdir()):
                runs.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.move(str(child), str(runs / child.name))
                    moved += 1
                except OSError as exc:
                    problems.append(f"transcripts {child.name}: {exc}")
        summary.update(sandbox_tags=tags, transcripts=str(runs) if moved else None,
                       problems=problems)
        cur.execute("update board_archives set summary = %s::jsonb where id = %s",
                    (json.dumps(summary), archive_id))
        for table in BOARD_TABLES:
            cur.execute(f"delete from {table}")
    conn.commit()
    # Anything left in sandboxes/ (a plain-folder snapshot, a stale directory) belongs
    # to tickets that no longer exist, exactly as after a reset.
    if sandbox.SANDBOXES.exists():
        for child in sandbox.SANDBOXES.iterdir():
            shutil.rmtree(child, ignore_errors=True)
    return {"id": archive_id, "name": name, **summary}


def list_archives(conn) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select id, name, archived_at, summary from board_archives order by id desc")
        return [dict(row) for row in cur.fetchall()]


def archive_export(conn, archive_id: str) -> tuple[str, dict]:
    """One archived board as a downloadable document: (file name, contents)."""
    if not str(archive_id).isdigit():
        raise ValueError("archive id must be a number")
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select id, name, archived_at, summary, data from board_archives where id = %s",
                    (int(archive_id),))
        row = cur.fetchone()
    if row is None:
        raise ValueError(f"no archived board {archive_id}")
    slug = "".join(c if c.isalnum() else "-" for c in row["name"].lower()).strip("-")[:60] or "board"
    return f"board-{row['id']}-{slug}.json", dict(row)


def _drop_dead_dependencies(cur, ticket: dict) -> list[str]:
    """A human re-queue is an explicit decision to run without the dead work: strip
    blocked_by links to abandoned tickets (they can never reach 'done', so the
    dispatch gate would hold this ticket forever) and log the edit as an event."""
    links = dict(ticket.get("links") or {})
    deps = [d for d in (links.get("blocked_by") or []) if d]
    if not deps:
        return []
    cur.execute("select id from tickets where id = any(%s) and state = 'abandoned'",
                (deps,))
    dead = sorted(r["id"] for r in cur.fetchall())
    if not dead:
        return []
    links["blocked_by"] = [d for d in deps if d not in dead]
    cur.execute("update tickets set links = %s::jsonb where id = %s",
                (json.dumps(links), ticket["id"]))
    cur.execute("""insert into events (ticket_id, kind, payload, actor)
                   values (%s, 'ticket.dependency_dropped', %s::jsonb, 'human:ui')""",
                (ticket["id"], json.dumps({"dropped": dead,
                                           "reason": "abandoned dependency; human re-queued"})))
    return dead


def resolve(conn, ticket_id: str) -> None:
    """Human unblocks an escalated ticket: raise its budget and send it back to ready."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select id, spec, execution, links from tickets where id = %s",
                    (ticket_id,))
        ticket = cur.fetchone()
        if ticket is None:
            raise ValueError(f"no such ticket: {ticket_id}")
        _drop_dead_dependencies(cur, ticket)
        resume = sandbox.resumable(ticket)
        cur.execute("""update tickets
                       set budget = budget || '{"tokens":999999999,"wall_clock_minutes":999999,
                                                "cost_usd_cap":99999}'
                       where id = %s""", (ticket_id,))
        cur.execute("insert into events (ticket_id, kind, actor) values (%s,'human.signoff','human:ui')",
                    (ticket_id,))
        cur.execute("select transition_ticket(%s,'human_resolved','human:ui',%s::jsonb)",
                    (ticket_id, json.dumps({"execution": {"resume_sandbox": resume}})))
    conn.commit()


def update_ticket(conn, data: dict) -> dict:
    """Human edits at the two human-owned gates — draft (fix what lint rejects) and
    escalated (fix the spec that got the ticket stuck). The DB trigger enforces the
    same rule, so this can't drift. Every change lands in the event log; optionally
    re-queues an escalated ticket in the same call."""
    tid = (data.get("id") or "").strip()
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select * from tickets where id = %s", (tid,))
        t = cur.fetchone()
        if t is None:
            raise ValueError(f"no such ticket: {tid}")
        if t["state"] not in ("draft", "escalated"):
            raise ValueError(f"{tid} is {t['state']} — edits are allowed only in draft or escalated")

        spec, budget, changed = dict(t["spec"] or {}), dict(t["budget"] or {}), {}
        goal = (data.get("goal") or "").strip()
        if goal and goal != spec.get("goal"):
            spec["goal"] = changed["goal"] = goal
        ui_direction = (data.get("ui_direction") or "").strip()
        if spec.get("ui_review_pending") and ui_direction:
            decision = {"q": "Which visual direction (or no UI changes)?",
                        "a": ui_direction, "kind": planner.UI_TEMPLATE_KIND,
                        "option_id": "manual"}
            spec["decisions"] = changed["decisions"] = [
                *(spec.get("decisions") or []), decision]
            spec.pop("ui_review_pending")
            changed["ui_review_pending"] = False
            _record_ui_template_decisions(cur, tid, [decision])
        if "files" in data:
            files = [f.strip() for f in (data.get("files") or "").split(",") if f.strip()]
            if files != (spec.get("files") or []):
                spec["files"] = changed["files"] = files
        if data.get("difficulty") in DIFFICULTIES and data["difficulty"] != spec.get("difficulty"):
            spec["difficulty"] = changed["difficulty"] = data["difficulty"]
        if "agent" in data:  # pin (or unpin) who builds this — outranks the auction
            aid = (data.get("agent") or "").strip()
            if aid:
                cur.execute("select 1 from agents where id = %s and active", (aid,))
                if cur.fetchone() is None:
                    raise ValueError(f"agent '{aid}' is not registered — add it in the Agents panel")
                if spec.get("agent") != aid:
                    spec["agent"] = changed["agent"] = aid
            elif spec.pop("agent", None) is not None:
                changed["agent"] = "auto"
        if data.get("cost_cap") is not None and float(data["cost_cap"]) != budget.get("cost_usd_cap"):
            budget["cost_usd_cap"] = changed["cost_usd_cap"] = float(data["cost_cap"])
        if data.get("attempts") and int(data["attempts"]) != budget.get("attempts"):
            budget["attempts"] = changed["attempts"] = int(data["attempts"])
        if data.get("tokens_m") is not None:  # the dimension that binds for $0 agents
            tokens = int(float(data["tokens_m"]) * 1_000_000)
            if tokens > 0 and tokens != budget.get("tokens"):
                budget["tokens"] = changed["tokens"] = tokens

        if changed:
            cur.execute("update tickets set spec = %s::jsonb, budget = %s::jsonb where id = %s",
                        (json.dumps(spec), json.dumps(budget), tid))
            cur.execute("""insert into events (ticket_id, kind, payload, actor)
                           values (%s,'ticket.spec_edited',%s::jsonb,'human:ui')""",
                        (tid, json.dumps(changed)))
        requeued, dropped = False, []
        if data.get("requeue") and t["state"] == "escalated":
            dropped = _drop_dead_dependencies(cur, t)
            resume = sandbox.resumable(t)
            cur.execute("select transition_ticket(%s,'human_resolved','human:ui',%s::jsonb)",
                        (tid, json.dumps({"execution": {"resume_sandbox": resume}})))
            requeued = True
    conn.commit()
    return {"id": tid, "changed": sorted(changed), "requeued": requeued,
            "dropped_deps": dropped}


def abandon(conn, ticket_id: str) -> None:
    """Human closes an escalated ticket for good (the state machine's other exit).
    The abandon side effect runs right away: the sandbox is archived (branch head
    tagged, worktree removed) instead of waiting for the next orchestrator run."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select transition_ticket(%s,'human_abandoned','human:ui')", (ticket_id,))
        orch.sweep_abandoned(cur)
    conn.commit()


STOPPABLE_STATES = ("in_progress", "verifying", "in_review", "blocked")


def request_stop(conn, ticket_id: str) -> dict:
    """Human stops in-flight agent work on one ticket. The event is the durable
    signal every orchestrator process polls (so a UI stop reaches a CLI-owned
    build too); the local cancel kills any runner THIS process owns, which makes
    the stop land in seconds. The sandbox is preserved for the human gate."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select state from tickets where id = %s", (ticket_id,))
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"no such ticket: {ticket_id}")
        if row["state"] not in STOPPABLE_STATES:
            raise ValueError(f"{ticket_id} is {row['state']} — nothing to stop")
        cur.execute("""insert into events (ticket_id, kind, payload, actor)
                       values (%s, 'human.stop_requested', '{}'::jsonb, 'human:ui')""",
                    (ticket_id,))
    conn.commit()
    killed = cancellation.cancel(ticket_id)
    return {"id": ticket_id, "killed_local_runner": killed}


def _use(backend, pool_) -> None:
    """Point the orchestrator's module globals at a backend + its matching pool."""
    orch.BACKEND, orch.POOL = backend, pool_


def _start_sim() -> bool:
    """A sim run is exclusive — it swaps the shared backend, so it can't overlap a
    live build or another sim run."""
    with _run_lock:
        if _run_state["sim"] or _run_state["live"]:
            return False
        _run_state["sim"] = True
        _use(_SIM_BACKEND, _SIM_POOL)
    return True


def _start_live_many(ids: list[str]) -> bool:
    """Reserve a set of tickets for live building. Live builds run concurrently with
    each other (shared live pool), but never alongside a sim run, and a ticket can't
    be building twice. The first live build flips the shared backend to live."""
    with _run_lock:
        if _run_state["sim"] or not ids or any(i in _run_state["live"] for i in ids):
            return False
        if not _run_state["live"]:      # first live build this session owns the swap
            _LIVE_POOL.reset()
            _use(_LIVE_BACKEND, _LIVE_POOL)
        _run_state["live"].update(ids)
    return True


def _start_live(ticket_id: str) -> bool:
    return _start_live_many([ticket_id])


def _finish_sim() -> None:
    with _run_lock:
        _run_state["sim"] = False
        if not _run_state["live"]:
            _use(_SIM_BACKEND, _SIM_POOL)   # restore sim once nothing live remains


def _finish_live_many(ids: list[str]) -> None:
    with _run_lock:
        _run_state["live"].difference_update(ids)
        if not _run_state["live"] and not _run_state["sim"]:
            _use(_SIM_BACKEND, _SIM_POOL)


def _finish_live(ticket_id: str) -> None:
    _finish_live_many([ticket_id])


def _sim_loop() -> None:
    try:
        with psycopg.connect(DSN) as conn:
            idle = 0
            while idle < 3:
                moves = orch.tick(conn)
                idle = idle + 1 if moves == 0 else 0
                time.sleep(0.55 if moves else 0.4)  # paced so the board is watchable
    finally:
        _finish_sim()


def start_run() -> bool:
    if not _start_sim():
        return False
    threading.Thread(target=_sim_loop, daemon=True).start()
    return True


def _live_loop(ticket_id: str) -> None:
    """Drive ONE ticket through the LIVE backend (real agents) into its target folder.
    The slow steps run in the shared live pool, so this thread only advances *its* ticket
    and yields while the agent works — several of these run at once, building concurrently.
    Keeps polling while work is in flight (a tick can make no move mid-build); stops only
    when the ticket is terminal or a wall-clock deadline passes."""
    deadline = time.time() + BUDGET["wall_clock_minutes"] * 60
    try:
        with psycopg.connect(DSN) as conn:
            while time.time() < deadline:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute("select * from tickets where id = %s", (ticket_id,))
                    t = cur.fetchone()
                    if t is None or t["state"] in ("done", "abandoned", "escalated"):
                        break
                    try:
                        moved = orch.advance(cur, t)
                        conn.commit()
                    except Exception as e:
                        conn.rollback()
                        print(f"[build-live {ticket_id}] {e}")
                        break
                # No transition and no work queued for this ticket ⇒ it's genuinely stuck
                # (lint/dispatcher hold, or waiting on human sign-off). Stop rather than
                # spin to the deadline. Mid-build, a tick makes no move but has a job.
                if not moved and not orch.POOL.has(ticket_id):
                    break
                time.sleep(0.2)
    finally:
        _finish_live(ticket_id)


def start_live_build(ticket_id: str) -> bool:
    if not ticket_id or not _start_live(ticket_id):
        return False
    threading.Thread(target=_live_loop, args=(ticket_id,), daemon=True).start()
    return True


def _fleet_loop(epic_id: str, ids: list[str]) -> None:
    """Drive ALL of an epic's children through the LIVE backend at once — the payoff
    of planner + dispatcher + pool combined. One sweep advances every non-terminal
    child by at most one transition; the slow steps land in the shared live pool, so
    independent children build concurrently while blocked ones wait in ready (the
    dispatchable view gates them until their deps are done)."""
    deadline = time.time() + BUDGET["wall_clock_minutes"] * 60
    try:
        with psycopg.connect(DSN) as conn:
            while time.time() < deadline:
                moves = 0
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(
                        "select * from tickets where parent_id = %s "
                        "and state::text != all(%s) order by priority, created_at",
                        (epic_id, orch.WAITING_ON_OTHERS))
                    rows = cur.fetchall()
                    if not rows:
                        break               # every child reached a terminal state
                    for t in rows:
                        try:
                            moves += orch.advance(cur, t)
                            conn.commit()   # per child — one crash can't undo siblings
                        except Exception as e:
                            conn.rollback()
                            print(f"[build-epic {epic_id}] {t['id']}: {e}")
                # No transition anywhere and no work in flight for any child ⇒ the
                # remainder is stuck (lint hold / human sign-off / outside conflict).
                if moves == 0 and not any(orch.POOL.has(i) for i in ids):
                    break
                time.sleep(0.2)
    finally:
        _finish_live_many(ids)


def start_epic_build(conn, epic_id: str) -> dict:
    """One click: build the whole epic live. Reserves every unfinished child and
    lets the fleet loop run them — in parallel where the plan allows."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("select 1 from tickets where id = %s and type = 'epic'", (epic_id,))
        if cur.fetchone() is None:
            raise ValueError(f"no such epic: {epic_id}")
        cur.execute("select id from tickets where parent_id = %s "
                    "and state::text != all(%s) order by id",
                    (epic_id, orch.WAITING_ON_OTHERS))
        ids = [r["id"] for r in cur.fetchall()]
    if not ids:
        return {"started": False, "note": "nothing to build — every child is finished"}
    if not _start_live_many(ids):
        return {"started": False, "note": "busy — a sim run is active or a child is already building"}
    threading.Thread(target=_fleet_loop, args=(epic_id, ids), daemon=True).start()
    return {"started": True, "tickets": ids}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status: int = 200) -> None:
        self._send(status, json.dumps(obj, default=str).encode(), "application/json")

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:
        blocked = request_blocked(self.headers, "GET")
        if blocked:
            self._send(403, f"forbidden: {blocked}".encode(), "text/plain")
            return
        path = urlparse(self.path).path
        if path == "/":
            self._send(200, INDEX_PATH.read_text(encoding="utf-8").encode(),
                       "text/html; charset=utf-8")
        elif path == "/api/state":
            with psycopg.connect(DSN) as conn:
                self._json(snapshot(conn))
        elif path == "/api/ticket/detail":
            with psycopg.connect(DSN) as conn:
                self._json(ticket_detail(conn, parse_qs(urlparse(self.path).query).get("id", [""])[0]))
        elif path == "/api/epic/detail":
            try:
                with psycopg.connect(DSN) as conn:
                    self._json(epic_detail(conn, parse_qs(urlparse(self.path).query).get("id", [""])[0]))
            except ValueError as e:
                self._json({"error": str(e)}, status=404)
            except Exception as e:
                self._json({"error": str(e)}, status=500)
        elif path == "/api/analytics":
            with psycopg.connect(DSN) as conn:
                self._json(analytics(conn))
        elif path == "/api/archives":
            with psycopg.connect(DSN) as conn:
                self._json({"ok": True, "archives": list_archives(conn)})
        elif path == "/api/archive/download":
            try:
                with psycopg.connect(DSN) as conn:
                    filename, document = archive_export(
                        conn, parse_qs(urlparse(self.path).query).get("id", [""])[0])
            except ValueError as e:
                self._json({"ok": False, "error": str(e)}, status=404)
                return
            self._send(200, json.dumps(document, default=str, indent=1).encode(), "application/json",
                       {"Content-Disposition": f'attachment; filename="{filename}"'})
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        blocked = request_blocked(self.headers, "POST")
        if blocked:
            self._json({"ok": False, "error": "forbidden: " + blocked}, status=403)
            return
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)
        try:
            with psycopg.connect(DSN) as conn:
                if path == "/api/ticket":
                    self._json({"ok": True, **create_ticket(conn, self._body())})
                elif path == "/api/epic":
                    self._json({"ok": True, **plan_epic(conn, self._body())})
                elif path == "/api/epic/questions":
                    self._json({"ok": True, **epic_questions(conn, self._body())})
                elif path == "/api/agent":
                    self._json({"ok": True, **create_agent(conn, self._body())})
                elif path == "/api/agent/ollama":
                    self._json({"ok": True, **register_ollama(conn)})
                elif path == "/api/agent/update":
                    self._json({"ok": True, **update_agent(conn, self._body())})
                elif path == "/api/agent/hook":
                    self._json({"ok": True, **add_agent_hook(conn, self._body())})
                elif path == "/api/agent/hook/delete":
                    self._json({"ok": True, **delete_agent_hook(
                        conn, qs.get("agent", [""])[0], qs.get("hook", [""])[0])})
                elif path == "/api/agent/delete":
                    delete_agent(conn, qs.get("id", [""])[0]); self._json({"ok": True})
                elif path == "/api/agent/calibrate":
                    self._json({"ok": True, **calibrate_agent(conn, qs.get("id", [""])[0])})
                elif path == "/api/pickfolder":
                    self._json({"ok": True, **pick_folder()})
                elif path == "/api/environment/start":
                    self._json({"ok": True, **start_environment(conn, self._body())})
                elif path == "/api/market":
                    orch.MARKET = qs.get("on", ["0"])[0] == "1"
                    self._json({"ok": True, "market": orch.MARKET})
                elif path == "/api/demo":
                    load_demo(conn); self._json({"ok": True})
                elif path == "/api/reset":
                    reset(conn); self._json({"ok": True})
                elif path == "/api/archive":
                    self._json({"ok": True, **archive_board(conn, self._body())})
                elif path == "/api/resolve":
                    resolve(conn, qs.get("id", [""])[0]); self._json({"ok": True})
                elif path == "/api/ticket/update":
                    self._json({"ok": True, **update_ticket(conn, self._body())})
                elif path == "/api/abandon":
                    abandon(conn, qs.get("id", [""])[0]); self._json({"ok": True})
                elif path == "/api/stop":
                    self._json({"ok": True, **request_stop(conn, qs.get("id", [""])[0])})
                elif path == "/api/run":
                    self._json({"ok": True, "started": start_run()})
                elif path == "/api/build":
                    self._json({"ok": True, "started": start_live_build(qs.get("id", [""])[0])})
                elif path == "/api/epic/build":
                    self._json({"ok": True, **start_epic_build(conn, qs.get("id", [""])[0])})
                else:
                    self._send(404, b"not found", "text/plain")
        except ValueError as e:
            self._json({"ok": False, "error": str(e)}, status=400)
        except Exception as e:  # surface DB errors to the client instead of a blank 500
            self._json({"ok": False, "error": str(e)}, status=500)

    def log_message(self, *args) -> None:
        pass  # quiet; the orchestrator's own prints are the interesting log


def main() -> None:
    print(f"agent-tracker UI on http://localhost:{PORT}  (DSN {DSN})")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
