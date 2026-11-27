"""The planner agent (design doc section 5).

Instead of a human writing every ticket, you state an epic ("build a calculator
library with a CLI") and the planner decomposes it into a small set of buildable
tickets with predicted file footprints and dependency links. The conflict-aware
dispatcher then parallelizes the independent ones and serializes the dependent
ones — the epic flows through the fleet on its own.

The decomposition itself is an LLM call (`propose_fn`), kept injectable so the
insertion/validation harness is testable without a model. `sim_propose` is a
deterministic stand-in; `runners.run_planner` is the real agent.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from orchestrator import projects

DIFFICULTIES = {"easy", "medium", "hard"}
KINDS = ("foundation", "slice", "integration")
PLANNER_STACK = "planner"
UI_TEMPLATE_KIND = "ui_template"
UI_TEMPLATE_LAYOUTS = {
    "dashboard", "sidebar", "landing", "editorial", "cards", "workspace",
}


def _norm(s: str) -> str:
    return (s or "").strip().lower()


def interview_prompt(goal: str, max_questions: int = 5,
                     ui_only: bool = False) -> str:
    """Ask for the human decisions that must bind the work contract.

    UI-bearing work gets a mandatory visual-direction gate with 2-3 concrete
    templates. ``ui_only`` reuses that gate for a directly-created ticket without
    asking the broader epic-planning questions.
    """
    scope = (
        "Only decide whether the requested outcome includes a user-facing visual UI. "
        "If it does, return the UI template question described below; otherwise return "
        "an empty array. Do not ask any other questions."
        if ui_only else
        "Ask the human the clarifying questions whose answers would most change the "
        "plan — architecture, language/runtime, storage and which database if any, "
        "integrations, and scope boundaries."
    )
    return (
        "You are the planner in an agent-run issue tracker. Before decomposing the "
        f"epic below into tickets, produce clarifying questions. {scope}\n\n"
        f"## Epic\n{goal}\n\n"
        f"Return ONLY a JSON array (no prose, no markdown) of at most {max_questions} "
        'questions, ordered by how much the answer changes the plan. Each element: '
        '{"q": the question in one sentence, "why": what the answer decides, '
        '"suggest": a sensible default answer or option id, "kind": "text" or '
        '"ui_template", "options": []}. For a normal text question, options must be []. '
        "If the requested outcome includes any user-facing visual UI (web page, app "
        "screen, dashboard, game interface, desktop GUI, or similar), ALWAYS make the "
        "first question kind ui_template and provide exactly 2 or 3 distinct, concrete "
        "template examples tailored to the product. Do this even when the prompt names "
        "a visual style; include that direction as the suggested option so the human "
        "still owns the choice. Each UI option must be "
        '{"id": "short-stable-id", "name": "short display name", '
        '"description": "one sentence describing layout, hierarchy, and tone", '
        '"layout": "dashboard"|"sidebar"|"landing"|"editorial"|"cards"|"workspace"}. '
        "For that question, suggest must equal one option id. Do not produce a UI "
        "template question for API-only, backend-only, library, or CLI work. Other than "
        "the mandatory UI choice, only ask what the epic leaves genuinely undecided; "
        "if it has no UI and is already specific enough, return []."
    )


def parse_questions(text: str) -> list[dict]:
    """The interview's JSON array — empty is legitimate (the epic was specific)."""
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        excerpt = " ".join((text or "").strip().split())[:240]
        raise ValueError("planner did not return a JSON array of questions" +
                         (f": {excerpt}" if excerpt else " (empty response)"))
    qs = json.loads(m.group(0))
    if not isinstance(qs, list):
        raise ValueError("planner returned a non-list for questions")
    out = []
    for q in qs:
        if not isinstance(q, dict) or not (q.get("q") or "").strip():
            continue
        item = {"q": q["q"].strip(), "why": (q.get("why") or "").strip(),
                "suggest": (q.get("suggest") or "").strip()}
        if _norm(q.get("kind")) == UI_TEMPLATE_KIND:
            raw_options = q.get("options") or []
            if not isinstance(raw_options, list) or not 2 <= len(raw_options) <= 3:
                raise ValueError("a UI template question must contain 2 or 3 options")
            options = []
            seen_ids = set()
            for option in raw_options:
                if not isinstance(option, dict):
                    raise ValueError("each UI template option must be an object")
                oid = _norm(option.get("id")).replace(" ", "-")
                name = (option.get("name") or "").strip()
                description = (option.get("description") or "").strip()
                layout = _norm(option.get("layout"))
                if not oid or not name or not description:
                    raise ValueError("each UI template option needs id, name, and description")
                if oid in seen_ids:
                    raise ValueError(f"duplicate UI template option id: {oid}")
                if layout not in UI_TEMPLATE_LAYOUTS:
                    raise ValueError(f"unsupported UI template layout: {layout or '(empty)'}")
                seen_ids.add(oid)
                options.append({"id": oid, "name": name, "description": description,
                                "layout": layout})
            suggested = _norm(item["suggest"])
            if suggested not in seen_ids:
                suggested = options[0]["id"]
            item.update({"kind": UI_TEMPLATE_KIND, "options": options,
                         "suggest": suggested})
        out.append(item)
    return out


def interview(goal: str, propose_fn, max_questions: int = 5,
              ui_only: bool = False) -> list[dict]:
    return parse_questions(propose_fn(interview_prompt(goal, max_questions, ui_only)))


def normalize_answers(raw_answers: list[dict] | None) -> list[dict]:
    """Normalize human answers for prompt injection and durable storage.

    UI selection metadata is retained so the event log and ticket spec can
    attribute the chosen template, while provider prompts continue to consume
    the neutral question/answer pair.
    """
    answers = []
    for raw in raw_answers or []:
        if not isinstance(raw, dict):
            continue
        question = (raw.get("q") or "").strip()
        answer = (raw.get("a") or "").strip()
        if not question or not answer:
            continue
        decision = {"q": question, "a": answer}
        if _norm(raw.get("kind")) == UI_TEMPLATE_KIND:
            decision["kind"] = UI_TEMPLATE_KIND
            option_id = _norm(raw.get("option_id")).replace(" ", "-")
            if option_id:
                decision["option_id"] = option_id
        answers.append(decision)
    return answers


def stack_prompt(goal: str, answers: list[dict] | None = None) -> str:
    """Ask the planning agent to select the bootstrap profile for an empty repo."""
    decided = "\n".join(f"- {a['q']}: {a['a']}" for a in (answers or [])
                        if (a.get("a") or "").strip())
    stacks = ", ".join(sorted(projects.KNOWN_STACKS))
    return (
        "You are choosing the implementation stack for a brand-new project in an "
        "agent-run issue tracker. Select the best supported stack for the requested "
        "outcome and any binding human decisions. Browser games and general "
        "TypeScript/JavaScript applications normally use node unless the goal "
        "specifically calls for Angular or Astro.\n\n"
        f"## Epic\n{goal}\n"
        + (f"\n## Human decisions (binding)\n{decided}\n" if decided else "")
        + f"\nSupported stacks: {stacks}.\n"
        'Return ONLY one JSON object: {"stack":"one supported stack",'
        '"reason":"one short sentence"}.'
    )


def parse_stack_decision(text: str) -> str:
    """Parse and validate the planner's new-project stack decision."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("planner did not return a stack decision object")
    data = json.loads(m.group(0))
    stack = _norm(data.get("stack")) if isinstance(data, dict) else ""
    if stack not in projects.KNOWN_STACKS:
        raise ValueError(
            f"planner selected unsupported project stack {stack or '(empty)'}; "
            f"choose one of: {', '.join(sorted(projects.KNOWN_STACKS))}"
        )
    return stack


def choose_stack(goal: str, answers: list[dict] | None, propose_fn) -> str:
    return parse_stack_decision(propose_fn(stack_prompt(goal, answers)))


def decomposition_prompt(goal: str, repo: str | None = None, max_tickets: int = 6,
                         answers: list[dict] | None = None,
                         profile: projects.ProjectProfile | None = None) -> str:
    decided = "\n".join(f"- {a['q']}\n  answer: {a['a']}"
                        for a in (answers or []) if (a.get("a") or "").strip())
    bootstrap = projects.bootstrap_files(profile) if profile else ()
    new_project_rule = (
        "\nThis repository is empty, so the foundations ticket also scaffolds the project "
        f"and must own at least one bootstrap file ({', '.join(bootstrap)}).\n"
        if bootstrap else "")
    return (
        "You are the planner in an agent-run issue tracker. Decompose the epic below "
        "into the FEWEST tickets that deliver it. Separate AI agents build the tickets, "
        "and every handoff loses context, so split only where parts are truly separate. "
        "Each ticket must be small enough for one agent to finish in one run.\n\n"
        f"## Epic\n{goal}\n"
        + (f"\n## Target repo\n{repo}\n" if repo else "")
        + (f"\n## Verified project facts (binding)\n{projects.describe(profile)}\n"
           if profile else "")
        + (f"\n## Decisions (binding — the human answered these)\n{decided}\n" if decided else "")
        + "\n## Plan shape (the harness enforces it)\n"
        "- A small epic is ONE slice ticket. Otherwise:\n"
        '- First, one "foundation" ticket settles everything the other tickets share, so '
        "nobody has to guess: the language and module style, the shared data types with "
        "their exact names and ids, the file layout, the entry point with one extension "
        "point each slice registers into (so slices mostly add their own files), and the "
        "test setup. Its goal names these contracts concretely. In an existing repo it "
        "adds only what is missing.\n"
        '- Then "slice" tickets. Each delivers one behavior a user can see or call, END TO '
        "END: its logic, its screen or API, its wiring and its tests. Never split by layer "
        "(logic in one ticket, its screen in another).\n"
        '- With two or more slices, the last ticket is the "integration" ticket. It depends '
        "on every slice, owns the remaining wiring, and its goal states the complete user "
        "journey that must work end to end.\n"
        "- Agents work OFFLINE in a sandbox: no internet, no downloads, no accounts or API "
        "keys. Every goal must be achievable by editing files and running the project's own "
        "tools. When a decision calls for external assets (licensed art, tilesets, fonts, "
        "sounds) or services, the goal asks for a generated placeholder the code can swap "
        "later and says the real asset is a human follow-up; never make a goal require the "
        "real asset.\n"
        + new_project_rule
        + f"\nReturn ONLY a JSON array (no prose, no markdown) of at most {max_tickets} "
        'tickets. Each element is an object: {"kind": "foundation"|"slice"|"integration", '
        '"title": short label, "goal": outcome-oriented sentences a test could check, '
        'ending with what "done" looks like, "files": [file paths this ticket will create '
        'or edit], "shared_files": [integration entrypoints from the verified facts this '
        'ticket must edit], "difficulty": "easy"|"medium"|"hard", "blocked_by": [titles '
        "of tickets that must finish first]}. The harness makes every ticket depend on "
        "the foundation and the integration ticket depend on every slice; use blocked_by "
        "between slices only for a real dependency. Never invent paths from a different "
        "framework."
    )


def parse_plan(text: str) -> list[dict]:
    """Pull the JSON array of tickets out of the model's reply, tolerant of fences."""
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        raise ValueError("planner did not return a JSON array")
    plan = json.loads(m.group(0))
    if not isinstance(plan, list) or not plan:
        raise ValueError("planner returned an empty or non-list plan")
    return plan


def _kind(value) -> str:
    kind = _norm(str(value or ""))
    return kind if kind in KINDS else "slice"


def _shape(proposed: list[dict], bootstrap: set[str]) -> list[dict]:
    """Enforce the plan shape: foundation first, slices, integration last.

    Parallel tickets planned up front each guess the contracts they share (ids,
    module style, how pieces register), and a vertical slice beats a layer: EPIC-2's
    ten layered tickets each passed while the game they formed was never wired. So
    every ticket waits for the foundation that settles those contracts, and one
    integration ticket, which waits for every slice, owns the whole journey."""
    tickets = [dict(p, kind=_kind(p.get("kind"))) for p in proposed]
    if bootstrap and not any(t["kind"] == "foundation" for t in tickets):
        # an older-style scaffold ticket (unblocked, owning a bootstrap file) is the foundation
        for t in tickets:
            if bootstrap & set(t.get("files") or []) and not (t.get("blocked_by") or []):
                t["kind"] = "foundation"
                break
    foundations = [t for t in tickets if t["kind"] == "foundation"]
    integrations = [t for t in tickets if t["kind"] == "integration"]
    slices = [t for t in tickets if t["kind"] == "slice"]
    if len(foundations) > 1 or len(integrations) > 1:
        raise ValueError("a plan has at most one foundation ticket and one integration ticket")
    if bootstrap and not (foundations and bootstrap & set(foundations[0].get("files") or [])):
        raise ValueError("a new project plan needs a foundation ticket that scaffolds it by owning "
                         f"one of: {', '.join(sorted(bootstrap))}")
    if len(slices) >= 2 and not (foundations and integrations):
        raise ValueError(f"a plan with {len(slices)} slices needs a foundation ticket first and "
                         "an integration ticket last, so shared contracts are settled before the "
                         "slices and one ticket owns the whole journey")
    if integrations and not slices:
        raise ValueError("an integration ticket needs slices to integrate")

    foundation = foundations[0].get("title") if foundations else None
    for t in slices:
        t["blocked_by"] = list(dict.fromkeys(
            ([foundation] if foundation else []) + list(t.get("blocked_by") or [])))
    if foundations:
        foundations[0]["blocked_by"] = []
    if integrations:
        integrations[0]["blocked_by"] = [t.get("title") for t in [*foundations, *slices]]
    return [*foundations, *slices, *integrations]


def build_tickets(epic_id: str, proposed: list[dict], repo: str | None = None,
                  profile: projects.ProjectProfile | None = None) -> list[dict]:
    """Turn proposed tickets into insertable rows: the enforced plan shape, stable
    ids, resolved dependency links (title -> id), footprints, and the gate."""
    if repo and profile is None:
        profile = projects.detect(repo)
    profile = profile or projects.ProjectProfile("unspecified", None)
    proposed = _shape(proposed, set(projects.bootstrap_files(profile)))
    ids = {_norm(p.get("title")): f"{epic_id}-{i}" for i, p in enumerate(proposed, 1)}
    out = []
    for i, p in enumerate(proposed, 1):
        if not (p.get("goal") or "").strip():
            raise ValueError(f"planned ticket '{p.get('title', '?')}' has no goal")
        tid = f"{epic_id}-{i}"
        files = [str(f).strip() for f in (p.get("files") or []) if str(f).strip()]
        shared = [str(f).strip() for f in (p.get("shared_files") or []) if str(f).strip()]
        projects.validate_files([*files, *shared], profile.stack)
        known_shared = set(profile.shared_files)
        shared = list(dict.fromkeys([*shared, *(f for f in files if f in known_shared)]))
        spec = {"goal": p["goal"].strip(), "kind": p["kind"],
                "difficulty": p.get("difficulty") if p.get("difficulty") in DIFFICULTIES else "medium",
                "files": files,
                "stack": profile.stack,
                "project_checks": [item["run"] for item in profile.checks]}
        if shared:
            spec["shared_files"] = shared
        if repo:
            spec["repo"] = str(Path(repo).expanduser().resolve())
        blocked = [ids[_norm(b)] for b in (p.get("blocked_by") or [])
                   if _norm(b) in ids and ids[_norm(b)] != tid]
        out.append({
            "id": tid, "title": (p.get("title") or tid).strip(), "parent_id": epic_id,
            "spec": spec, "blocked_by": blocked,
            "acceptance": profile.acceptance(),
        })
    return out


def plan(epic_id: str, goal: str, propose_fn, repo: str | None = None,
         max_tickets: int = 6, answers: list[dict] | None = None,
         stack_hint: str | None = None) -> list[dict]:
    """Ask the model to decompose the epic (honoring any interview answers), then
    validate + link the tickets."""
    if stack_hint == PLANNER_STACK:
        if not repo:
            raise ValueError("planner-selected new projects require a target folder")
        hint = choose_stack(goal, answers, propose_fn)
    else:
        hint = stack_hint or projects.hint_from_answers(answers)
    profile = projects.detect(repo, hint) if repo else None
    prompt = decomposition_prompt(goal, repo, max_tickets, answers, profile)
    try:
        tickets = build_tickets(epic_id, parse_plan(propose_fn(prompt)), repo, profile)
    except ValueError as first:   # one corrected attempt, told exactly what was wrong
        retry = (f"{prompt}\n\n## Your previous plan was rejected\n{first}\n"
                 "Return the corrected JSON array only.")
        try:
            tickets = build_tickets(epic_id, parse_plan(propose_fn(retry)), repo, profile)
        except ValueError as second:
            raise ValueError(f"the planner's plan was rejected twice: {second}") from second
    decisions = normalize_answers(answers)
    if decisions:
        for ticket in tickets:
            ticket["spec"]["decisions"] = [dict(d) for d in decisions]
    return tickets


def sim_interview(_prompt: str) -> str:
    """Deterministic stand-in for the interview call."""
    return json.dumps([
        {"q": "What language should the implementation use?",
         "why": "decides the toolchain and test runner", "suggest": "Python 3, stdlib only"},
        {"q": "Does it need persistent storage?",
         "why": "adds a storage ticket and a schema decision", "suggest": "no database, in-memory"},
    ])


def sim_propose(_prompt: str) -> str:
    """Deterministic stand-in for a model — the enforced shape: a foundation that
    settles the shared contract, two slices that build on it in parallel, and an
    integration ticket that owns the whole journey."""
    return json.dumps([
        {"kind": "foundation", "title": "calculator core",
         "goal": "calc/__init__.py defines OPERATIONS, a dict from operator name to "
                 "function, that operation modules register into",
         "files": ["calc/__init__.py"], "difficulty": "easy", "blocked_by": []},
        {"kind": "slice", "title": "addition", "goal": "calc/add.py registers add(a, b)",
         "files": ["calc/add.py"], "difficulty": "easy", "blocked_by": []},
        {"kind": "slice", "title": "subtraction", "goal": "calc/sub.py registers sub(a, b)",
         "files": ["calc/sub.py"], "difficulty": "easy", "blocked_by": []},
        {"kind": "integration", "title": "cli",
         "goal": "cli.py runs any registered operation: `python cli.py add 2 3` prints 5",
         "files": ["cli.py"], "difficulty": "medium", "blocked_by": []},
    ])
