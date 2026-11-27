"""Real agent invocation via the Claude Code CLI (`claude -p`, headless mode).

Uses the locally authenticated Claude Code install — no API key handling here.
Each call returns the result text plus what the budget guard needs (cost, turns).
The CLI is the same engine the Agent SDK drives; swap this module for the SDK
(see workers.spawn_real_builder) when you want streaming or in-process hooks.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time

from . import cancellation

BUILDER_TOOLS = "Read,Edit,Write,Glob,Grep"
PYTHON_TEST_TOOL = "Bash(python -m unittest*)"  # the default toy repo and Python projects
REVIEWER_TOOLS = "Read,Glob,Grep"  # adversarial reviewer: look, don't touch
# A worker's turns scale with the ticket: a hard ticket reads a whole project and
# writes hundreds of lines, and every tool call — refused ones included — is a turn.
WORKER_TURNS = {"easy": 25, "medium": 40, "hard": 60}
# A step never gets less than this, even when the wall-clock budget is nearly
# gone — a guaranteed-timeout call would only burn tokens for nothing. The
# budget guard still fires right after, so the overshoot is bounded by a minute.
MIN_STEP_SECONDS = 60


def step_timeout(ticket: dict, default: int) -> int:
    """A step's timeout fits the ticket's REMAINING wall-clock budget (attached
    by the orchestrator at dispatch as execution.budget_remaining), instead of a
    flat default that can overshoot the cap by a whole step. Shared by every
    runner lane; tickets without the attachment keep the default."""
    remaining = ((ticket.get("execution") or {}).get("budget_remaining") or {}).get("seconds")
    if remaining is None:
        return default
    return max(MIN_STEP_SECONDS, min(default, int(remaining)))


def worker_turns(ticket: dict) -> int:
    difficulty = ((ticket.get("spec") or {}).get("difficulty")
                  or (ticket.get("execution") or {}).get("difficulty"))
    return WORKER_TURNS.get(difficulty, WORKER_TURNS["medium"])


def worker_timeout(ticket: dict) -> int:
    """Room for every turn (about 20 s each), still capped by the remaining budget."""
    return step_timeout(ticket, max(600, worker_turns(ticket) * 20))


def _context_edit_rule(ticket: dict) -> str:
    if "CONTEXT.md" in (ticket.get("spec") or {}).get("files", []):
        return ("CONTEXT.md is explicitly owned by this ticket. Make only the documented "
                "in-footprint update required by the goal; preserve all fleet-maintained content.")
    return "Never edit CONTEXT.md — the fleet maintains it."


def worker_tools(ticket: dict) -> str:
    """Permit only deterministic checks already authorized by ticket acceptance.

    The harness runs these commands regardless, so letting the worker reproduce them
    adds no new command category. Arguments are restricted to shell-inert tokens before
    adding a Claude Bash prefix permission; operator shell commands remain harness-only.
    """
    from . import projects

    tools = [BUILDER_TOOLS]
    stack = (ticket.get("spec") or {}).get("stack")
    if stack not in projects.KNOWN_STACKS or stack == "python":
        tools.append(PYTHON_TEST_TOOL)   # a Node or Go project has no use for it
    safe_arg = re.compile(r"^[A-Za-z0-9_@%+=:./\\-]+$")
    for item in ticket.get("acceptance", []):
        stage = item.get("stage") or ("setup" if item.get("kind") == "setup" else "verify")
        argv = item.get("argv")
        if (stage != "verify" or not isinstance(argv, list) or not argv
                or not all(isinstance(arg, str) and safe_arg.fullmatch(arg) for arg in argv)):
            continue
        command = " ".join(argv)
        permission = f"Bash({command}*)"
        if permission not in tools:
            tools.append(permission)
    return ",".join(tools)


def tool_rules(allowed_tools: str, turns: int) -> str:
    """The Claude lane's exact grants, stated up front: a refused call still costs a turn."""
    commands = [item.strip()[len("Bash("):-1].rstrip("*").strip()
                for item in allowed_tools.split(",") if item.strip().startswith("Bash(")]
    listed = "\n".join(f"  - `{command}`" for command in commands) or "  - (none)"
    return ("\n## Tools in this run\n"
            f"- You have {turns} turns. Every tool call is a turn, including a refused one.\n"
            "- Inspect files with Read, Glob and Grep; change them with Edit and Write.\n"
            "- The only shell commands allowed are these, run as written from the working "
            "directory — no `cd … &&` prefix, no pipes, and no other command (ls, cat, grep, "
            "find, node -e, npx…):\n" + listed + "\n"
            "- Anything else is refused. The harness runs setup and every acceptance check "
            "after you finish. If turns run low, finish your edits: unfinished work left in "
            "the sandbox is still verified by the gates.\n")


# The reviewer reads the diff inline, so one scaffolding commit (a framework
# skeleton plus its lockfile) can exceed the model's prompt limit outright —
# UI-3 produced 3.5 MB. Generated files collapse to a line and the remainder is
# capped; the reviewer already has read-only tools to inspect the working tree.
MAX_REVIEW_DIFF_CHARS = 120_000
GENERATED_FILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
                   "Cargo.lock", "composer.lock", "Gemfile.lock", "go.sum")
GENERATED_SUFFIXES = (".lock", ".min.js", ".min.css", ".map", ".snap")


def _diff_path(section: str) -> str:
    head = section.splitlines()[0] if section else ""
    match = re.match(r"diff --git a/(.+?) b/", head)
    return match.group(1) if match else head[:80]


def _is_generated(path: str) -> bool:
    return path.rsplit("/", 1)[-1] in GENERATED_FILES or path.endswith(GENERATED_SUFFIXES)


def review_diff(diff: str, footprint=(), max_chars: int = MAX_REVIEW_DIFF_CHARS) -> str:
    """The diff, shrunk to what a reviewer can actually read.

    Generated files (lockfiles, minified bundles, source maps) collapse to a
    single line and the ticket's own file footprint is kept first, so the budget
    goes to hand-written code. Everything dropped is listed by name: a reviewer
    must never conclude "absent from the diff" means "unchanged" — it verifies
    findings against the working tree anyway.
    """
    sections = re.split(r"(?m)^(?=diff --git )", diff)
    preamble = sections.pop(0) if sections and not sections[0].startswith("diff --git ") else ""
    if not sections:
        return diff

    owned = {path.replace("\\", "/") for path in (footprint or ())}
    # Priority decides what fits in the budget; the diff itself stays in its
    # original order, so an already-small diff is passed through untouched.
    priority = sorted(range(len(sections)),
                      key=lambda i: (_diff_path(sections[i]) not in owned, len(sections[i])))
    kept: set[int] = set()
    notes: dict[int, str] = {}
    used = len(preamble)
    for index in priority:
        section = sections[index]
        path, lines = _diff_path(section), section.count("\n")
        if _is_generated(path):
            notes[index] = f"{path} ({lines} lines, generated file — body omitted)"
        elif used + len(section) > max_chars:
            notes[index] = f"{path} ({lines} lines, omitted — diff budget reached)"
        else:
            kept.add(index)
            used += len(section)

    trimmed = [notes[index] for index in sorted(notes)]
    shown = preamble + "".join(section for index, section in enumerate(sections)
                               if index in kept)
    if trimmed:
        shown += ("\n[diff trimmed for review] These files changed but are not shown in "
                  "full. Read them in the working tree before relying on them:\n"
                  + "\n".join(f"- {note}" for note in trimmed) + "\n")
    return shown


class TurnBudgetExhausted(RuntimeError):
    """The worker used every turn it was given before it finished.

    The edits it made are still in the sandbox, so the backend sends them through
    the deterministic gates instead of discarding the run's work.
    """


class PermissionDenialExhausted(TurnBudgetExhausted):
    """The worker burned its turn budget on tool calls the harness refuses.

    Not a crash and not transient: the ticket asks for something the worker is
    not permitted to do (or points it outside its sandbox). A retry — or a
    recovery agent, which runs with the same grants — would hit the same wall,
    so the denied calls become feedback and the ticket goes to a human.
    """

    def __init__(self, message: str, denials: list[dict]):
        super().__init__(message)
        self.denials = denials


def denial_message(denials: list, allowed_tools: str) -> str:
    """The denied calls, deduplicated with retry counts, as actionable feedback.

    Entries are CLI-shaped dicts, but older/other CLI versions report plain
    strings — both render.
    """
    counts: dict[str, int] = {}
    for denial in denials:
        if isinstance(denial, dict):
            tool_input = denial.get("tool_input") or {}
            call = tool_input.get("command") or json.dumps(tool_input, ensure_ascii=False)[:120]
            key = f"{denial.get('tool_name', 'tool')}: {call}"
        else:
            key = str(denial)
        counts[key] = counts.get(key, 0) + 1
    listed = "\n".join(f"- {key}" + (f"  (tried {n}x)" if n > 1 else "")
                       for key, n in counts.items())
    return ("The previous attempt spent its whole turn budget on tool calls this harness "
            f"refuses:\n{listed}\n"
            f"Permitted tools were: {allowed_tools}\n"
            "Setup and acceptance commands are run by the harness after the worker returns, "
            "and paths outside the sandbox worktree are never reachable. Do not retry a "
            "denied call: edit files, then finish and let the harness verify.")


def _claude_argv() -> list[str]:
    exe = shutil.which("claude")
    if exe is None:
        raise RuntimeError("claude CLI not found on PATH")
    # npm installs shims; subprocess can exec .exe directly but .cmd/.ps1
    # need a shell host. Prefer the .cmd next to a .ps1 shim.
    if exe.lower().endswith(".ps1"):
        cmd = exe[:-4] + ".cmd"
        if os.path.exists(cmd):
            exe = cmd
    if exe.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe]
    return [exe]


def run_claude(prompt: str, cwd: str, allowed_tools: str,
               model: str | None = None, max_turns: int = 25,
               timeout: int = 600, json_schema: dict | None = None,
               ticket_id: str | None = None) -> dict:
    # --allowedTools grants permissions but does not remove other tools from the
    # model's tool list. Keep the advertised built-ins aligned with the grants so
    # Claude cannot spend turns requesting a tool that will inevitably be denied.
    visible_tools = ",".join(dict.fromkeys(
        item.strip().split("(", 1)[0]
        for item in allowed_tools.split(",") if item.strip()
    ))
    argv = _claude_argv() + [
        "-p",
        # Workers must not inherit the operator's personal plugins, hooks, or
        # MCP servers. Besides making runs non-reproducible, an ambient tool can
        # be advertised to the model while remaining outside allowed_tools;
        # repeated denied calls then consume the entire turn budget.
        "--safe-mode",
        "--output-format", "json",
        "--permission-mode", "acceptEdits",
        "--max-turns", str(max_turns),
        "--tools", visible_tools,
        "--allowedTools", allowed_tools,
    ]
    if model:
        argv += ["--model", model]
    if json_schema:
        argv += ["--json-schema", json.dumps(json_schema, separators=(",", ":"))]
    started = time.monotonic()
    # Popen instead of subprocess.run so a human stop can kill the CLI tree
    # mid-build; behavior on timeout matches run() (kill, then re-raise).
    proc = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=cwd, text=True, encoding="utf-8", errors="replace",
    )
    cancellation.register(ticket_id, proc)
    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        cancellation.kill_tree(proc)
        proc.wait(timeout=20)
        raise
    finally:
        cancellation.unregister(ticket_id, proc)
    if not stdout.strip():
        raise RuntimeError(f"claude produced no output (exit {proc.returncode}): "
                           f"{stderr.strip()[:500]}")
    data = json.loads(stdout)
    usage = data.get("usage") or {}
    spent = {
        "usd": float(data.get("total_cost_usd") or 0.0),
        "tokens": int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0),
        "turns": data.get("num_turns", 0),
        "seconds": time.monotonic() - started,
    }
    if proc.returncode != 0 or data.get("is_error"):
        error = _cli_failure(data, proc.returncode, stderr, allowed_tools)
        # A failed run still spent tokens, money and time: carry them so the
        # budget meters failures too, and a loop of them hits the cap.
        for key, value in spent.items():
            setattr(error, key, value)
        raise error
    structured = data.get("structured_output")
    return {
        "text": (json.dumps(structured, ensure_ascii=False) if structured is not None
                 else data.get("result", "") or ""),
        **spent,
        "is_error": False,
    }


def _cli_failure(data: dict, returncode: int, stderr: str, allowed_tools: str) -> RuntimeError:
    denials = data.get("permission_denials") or []
    out_of_turns = (data.get("subtype") == "error_max_turns"
                    or data.get("terminal_reason") == "max_turns")
    # Out of turns WITH denials is a permission/spec defect, not a crash:
    # report what was refused instead of a raw CLI diagnostic.
    if denials and out_of_turns:
        # Keep the CLI's own terminal state in the text: operators grep for it,
        # and it distinguishes this from a turn budget simply being too small.
        terminal = data.get("subtype") or data.get("terminal_reason")
        return PermissionDenialExhausted(
            f"{denial_message(denials, allowed_tools)}\n(CLI terminal state: {terminal})",
            denials)
    detail = str(data.get("result") or data.get("error") or "").strip()
    if not detail:
        diagnostic = {k: data.get(k) for k in
                      ("subtype", "api_error_status", "stop_reason", "terminal_reason",
                       "permission_denials") if data.get(k) not in (None, "", [])}
        detail = json.dumps(diagnostic, ensure_ascii=False) if diagnostic else ""
    detail = detail or stderr.strip() or "Claude returned no diagnostic"
    kind = TurnBudgetExhausted if out_of_turns else RuntimeError
    return kind(f"claude failed (exit {returncode}): {detail[:700]}")


# Where a planned ticket sits in its epic (orchestrator/planner.py enforces the shape).
PLAN_PLACES = {
    "foundation": ("This is the epic's foundation ticket. Every other ticket builds on the "
                   "contracts its goal names (types, ids, file layout, the extension point "
                   "slices register into, test setup), so implement them exactly as named and "
                   "keep them small and stable. Do not build the features of later tickets."),
    "slice": ("This is one slice of the epic, built on the foundation ticket's contracts. "
              "Deliver its behavior end to end, register it through the existing extension "
              "point, and do not change shared contracts: other slices depend on them."),
    "integration": ("This is the epic's integration ticket. Every slice is merged. Make the "
                    "complete user journey in the goal work end to end, fixing any gap "
                    "between slices; the gate checks the journey, not just the parts."),
}


def builder_prompt(ticket: dict, worktree: str | None = None) -> str:
    """The ticket, rendered as the builder's whole world (provider-agnostic).

    `worktree` is the sandbox the worker actually runs in. Naming it keeps
    builders from reaching for the spec's own repo path, which is outside the
    sandbox and denied.
    """
    from . import agent_profiles, context, sandbox, test_author, workers  # render_prompt: the ticket IS the prompt

    role = agent_profiles.specialty_instructions((ticket.get("execution") or {}).get("specialty"))
    place = PLAN_PLACES.get((ticket.get("spec") or {}).get("kind"))
    here = f" ({worktree})" if worktree else ""
    prompt = workers.render_prompt(ticket) + (
        "\n\n## Your role on this fleet\n" + role if role else "") + (
        "\n\n## This ticket's place in the epic\n" + place if place else "") + (
        "\n\n## Harness rules\n"
        f"- Your working directory IS this ticket's sandbox worktree{here}; work only here.\n"
        "- It already holds the project's files and installed dependencies. Repository "
        "paths mentioned anywhere in this ticket refer to the original project, are not "
        "reachable from the sandbox, and must never be opened — use relative paths.\n"
        "- You run unattended: nobody reads or answers questions until you finish. Never "
        "stop to ask what to do or which option to take — decide within the ticket's goal, "
        "constraints and decisions, and do the work. Finishing with no changes means you "
        "verified the goal is already met, and an independent reviewer checks that claim.\n"
        "- There is no internet access: nothing can be downloaded or installed beyond what "
        "the harness set up. If the goal needs an external asset or service, build a clearly "
        "named placeholder and say so in your final message.\n"
        "- Keep context focused: inspect the ticket footprint and directly related source/tests. "
        "Do not recursively read .git, node_modules, target, dist, build, coverage, runs, "
        "transcripts, caches, or generated artifacts. Summarize command failures instead of "
        "re-reading complete logs.\n"
        "- Make the acceptance checks pass. Do not commit — the harness commits.\n"
        "- Run an exact acceptance command when your tools permit it; do not ask the "
        "operator for permission. If a command is denied, do not repeatedly retry or seek "
        "an alternate shell—the outer harness runs it authoritatively after you return.\n"
        "- Do not touch anything listed under non-goals.\n"
        f"- {_context_edit_rule(ticket)}\n"
        "- Stay inside this ticket's file footprint (the `files` list). Shared files "
        "(entry points, wiring, configs) belong to the ticket that lists them — other "
        "tickets merge in parallel, and out-of-footprint edits cause merge conflicts.\n"
    )
    prompt += test_author.prompt_section(ticket)
    ctx = context.for_prompt(sandbox.repo_for(ticket))
    if ctx:  # the project's living memory: decisions, module map, known issues
        prompt += "\n## Project context (CONTEXT.md, maintained by the fleet)\n" + ctx + "\n"
    feedback = ticket["execution"].get("feedback", [])
    if feedback:
        prompt += "\n## Feedback from previous attempt (fix this)\n" + feedback[-1]
    return prompt


def test_author_prompt(ticket: dict, worktree: str | None = None) -> str:
    """The QA agent's assignment: acceptance tests from the goal, before any code exists."""
    from . import context, sandbox, workers

    spec = ticket.get("spec") or {}
    tid = ticket["id"].lower()
    here = f" ({worktree})" if worktree else ""
    prompt = (
        "You are the QA agent in an agent-run issue tracker. No implementation for this "
        "ticket exists yet. Write automated acceptance tests that a correct implementation "
        "of the goal must pass. A different agent implements the goal afterwards, and it "
        "cannot change your tests.\n\n"
        f"## Ticket {ticket['id']}: {ticket.get('title', '')}\n"
        f"Goal: {spec.get('goal', '')}\n"
        f"Constraints: {spec.get('constraints', [])}\n"
        f"Non-goals: {spec.get('non_goals', [])}\n"
        f"Files the implementation is expected to touch: {spec.get('files', [])}\n\n"
        + workers.render_decisions(spec) + "\n\n"
        "## Rules\n"
        f"- Your working directory is this ticket's sandbox{here}; use relative paths.\n"
        "- Read the existing code, tests and test tooling first. Use the tooling the "
        "project already has and add no dependencies.\n"
        "- Write NEW test files only, dedicated to this ticket (for example "
        f"`tests/acceptance/{tid}.test.mjs` or `tests/test_{tid.replace('-', '_')}.py`); the "
        "path must contain `test`. Do not edit existing files and do not write "
        "implementation code: the harness discards anything else.\n"
        "- Test what the goal promises from the outside: observable behavior, public "
        "functions, and the exact values or messages the ticket names. Cover every "
        "\"done when\" condition that can be checked without a browser, network or human.\n"
        "- Make the tests deterministic: no real network, no timing races, and seeded or "
        "injected randomness.\n"
        "- The tests should fail now because the behavior is missing, and pass once the "
        "goal is implemented. Do not assert details the goal leaves open.\n"
        "- You run unattended: nobody answers questions. Decide within the goal and decisions.\n"
        "- End with one final line in exactly this form, naming the command that runs ONLY "
        "your test files from the repository root, without a shell:\n"
        'TEST COMMAND: ["node", "--test", "tests/acceptance/example.test.mjs"]\n'
    )
    ctx = context.for_prompt(sandbox.repo_for(ticket))
    if ctx:
        prompt += "\n## Project context (CONTEXT.md, maintained by the fleet)\n" + ctx + "\n"
    return prompt


def no_diff(diff: str) -> bool:
    """The attempt changed nothing (git mode: empty diff; plain folders: a marker)."""
    return not diff.strip() or "no textual changes detected" in diff.lower()


def needs_explicit_approval(ticket: dict, diff: str) -> bool:
    """Nothing claims the work is finished: the builder changed nothing, or it ran
    out of turns and the harness committed what it had so far."""
    return no_diff(diff) or bool((ticket.get("execution") or {}).get("incomplete_build"))


def reviewer_prompt(ticket: dict, diff: str) -> str:
    from . import test_author, workers

    spec = ticket["spec"]
    no_change = no_diff(diff)
    incomplete = not no_change and bool((ticket.get("execution") or {}).get("incomplete_build"))
    recovery = (ticket.get("execution") or {}).get("recovery_notes")
    authored = [item["path"] for item in (test_author.record_of(ticket) or {}).get("files") or []]
    return (
        "You are the review gate in an agent-run issue tracker. A different agent "
        "wrote the diff below. The deterministic CI gate has ALREADY run the "
        "acceptance checks and they PASS. Your job is only what CI cannot see: "
        "logic errors against the goal, constraint violations, non-goal violations, "
        "security defects. You are scored on calibration: a confirmed real defect "
        "raises your reputation; requesting changes for style, taste, docstrings, "
        "robustness beyond the spec, or optional improvements LOWERS it. If the "
        "diff satisfies the goal within its constraints, approve.\n\n"
        "## Required review procedure\n"
        "- The diff is only an incremental change locator, not the whole application.\n"
        "- Before reporting a missing behavior, use your read-only tools to search the "
        "CURRENT working tree, including inherited files, global styles, configuration, "
        "and existing components. Never infer absence merely because code is absent from "
        "the diff.\n"
        "- A blocking finding must be verified in the current working tree. Do not block "
        "on speculative language such as 'likely', 'if', or 'not shown'.\n"
        "- For every blocking finding, include a separate line in exactly this form: "
        "EVIDENCE: relative/path:line - concrete current-state defect. Use repository-"
        "relative paths and a real line number or line range (src/app.ts:40 or "
        "src/app.ts:40-52). Findings without this evidence are non-blocking.\n\n"
        + ("This attempt has no diff: the builder changed nothing. Inspect the current "
           "repository state and the passing acceptance results to decide whether the "
           "requested outcome already exists. It passes ONLY on an explicit final "
           "`VERDICT: approve` after you have verified the whole goal is met; if any part "
           "of the goal is unmet, request changes (EVIDENCE lines are welcome but not "
           "required here).\n\n"
           if no_change else "")
        + ("The builder ran out of turns before it finished; the harness committed its "
           "unfinished work so the gates can judge it. Check the WHOLE goal against the "
           "current working tree, not only this diff. It passes ONLY on an explicit final "
           "`VERDICT: approve`; if any part of the goal is missing, request changes and "
           "name what is missing.\n\n"
           if incomplete else "")
        + ("Acceptance tests written by a separate QA agent before the build are part of the "
           "passing gate: " + ", ".join(authored) + ". The harness reverts changes to them; "
           "block code that special-cases or bypasses them.\n\n"
           if authored else "")
        + f"## Ticket {ticket['id']}: {ticket['title']}\n"
        f"Goal: {spec.get('goal', '')}\n"
        f"Constraints: {spec.get('constraints', [])}\n"
        f"Non-goals: {spec.get('non_goals', [])}\n\n"
        + workers.render_decisions(spec) + "\n\n"
        + ("## Recovery-agent report (independently verify; do not trust blindly)\n"
           + recovery[-3000:] + "\n\n" if recovery else "")
        + "## Diff under review\n```diff\n"
        + review_diff(diff, spec.get("files") or []) + "\n```\n\n"
        "Reply with your findings and any EVIDENCE lines, then a final line that is "
        "EXACTLY either\n"
        "VERDICT: approve\nor\nVERDICT: changes"
    )


def parse_verdict(text: str, explicit_approval: bool = False) -> str:
    """Accept only concrete review rejections — unless nothing claims completion.

    Deterministic checks have already passed at this gate, so an unsubstantiated or
    malformed model response must not consume every retry and wedge the fleet.  A
    rejection is blocking only when it follows the evidence contract in the prompt
    (a line or a line range: `path:41` or `path:41-60`).

    `explicit_approval` is the opposite case (see needs_explicit_approval): a no-diff
    attempt, or a builder that ran out of turns. Passing checks prove nothing about
    work that was never done — a builder that only asked a question still passes an
    unchanged suite — so the work stands only on the reviewer's explicit final approval.
    """
    verdicts = re.findall(r"(?im)^VERDICT:\s*(approve|changes)\s*$", text)
    if explicit_approval:
        return "approve" if verdicts and verdicts[-1].lower() == "approve" else "changes"
    if not verdicts or verdicts[-1].lower() == "approve":
        return "approve"
    evidence = re.search(
        r"(?im)^EVIDENCE:\s+(?![A-Za-z]:[\\/])[^\r\n:]+(?:[\\/][^\r\n:]+)*"
        r":\d+(?:\s*[-–]\s*\d+)?\s+[-–—]\s+\S",
        text,
    )
    return "changes" if evidence else "approve"


_EVIDENCE_PATH = re.compile(r"(?im)^EVIDENCE:\s+(.+?):\d+")
_FINDING_HEADING = re.compile(r"(?m)^#{2,}\s*(.+?)\s*$")


def same_finding(previous: str | None, current: str | None) -> bool:
    """Whether a new rejection repeats one a recovery pass was meant to fix.

    Compared by the files the EVIDENCE lines cite (the wording changes between
    reviews, the evidence does not), else by the finding headings. A repeat means
    the recovery pass did not move the reviewer, so a human must decide: EPIC-1-2
    paid for six recovery passes against one unmeetable requirement."""
    def paths(text: str) -> set[str]:
        return {m.strip().replace("\\", "/").lower() for m in _EVIDENCE_PATH.findall(text or "")}

    def headings(text: str) -> set[str]:
        return {" ".join(m.lower().split()) for m in _FINDING_HEADING.findall(text or "")}

    before, after = paths(previous), paths(current)
    if before and after:
        return after <= before
    if not before and not after:
        return bool(headings(previous)) and headings(previous) == headings(current)
    return False


def recovery_prompt(ticket: dict, issue: str) -> str:
    """Give a bounded recovery agent the failing ticket and its concrete evidence."""
    from . import context, sandbox, test_author, workers

    prompt = workers.render_prompt(ticket) + (
        "\n\n## Recovery assignment\n"
        "You are the recovery agent, not the original builder or final reviewer. This "
        "ticket is about to be escalated. You have ONE bounded pass to inspect the full "
        "current working tree and the failure evidence below.\n\n"
        f"### Failure evidence\n{issue[-5000:]}\n\n"
        "Classify the failure and take only a safe, concrete action:\n"
        "- If it is a real implementation defect you can resolve within the ticket's "
        "scope, edit the existing sandbox and finish with `RECOVERY: repaired`.\n"
        "- If the implementation already satisfies the goal, the rejection is false, "
        "or an environment-only failure should be retried by the outer harness, make no "
        "unnecessary code changes and finish with `RECOVERY: retry`.\n"
        "- If requirements are ambiguous, credentials/external authority are missing, "
        "the action is irreversible or security-sensitive, or no safe repair is clear, "
        "finish with `RECOVERY: needs_human`.\n"
        "\n### Build-system recovery policy\n"
        "Reproducible local build and test failures are repair work, not automatic human "
        "escalations. Inspect the exact failing command, its output, the relevant source "
        "imports, package/build manifests, lockfiles, test configuration, and the project's "
        "existing conventions. In particular:\n"
        "- When a referenced package or test environment is missing (for example Vitest "
        "selects `jsdom` but the manifest does not declare it), either declare the correct "
        "runtime/dev dependency in the appropriate manifest or restore the configuration "
        "that matches the project's existing test strategy. Choose the smallest change "
        "supported by repository evidence; do not guess by adding several packages.\n"
        "- Repair incorrect test-runner settings, module paths, platform command shims, "
        "generated configuration, and stale manifest/lockfile relationships when they are "
        "the concrete cause. Tooling files required for the ticket to build are in recovery "
        "scope even when the planner omitted them from the predicted file footprint.\n"
        "- For a post-merge failure, the harness may already have merged the repo's current "
        "integration branch into this ticket sandbox. Treat the combined tree as the "
        "authoritative reproduction. "
        "Cross-ticket incompatibilities in inherited source, tests, manifests, and shared "
        "configuration are repairable within this recovery pass. Preserve both the ticket's "
        "goal and already-merged sibling behavior; choose one project-consistent convention "
        "instead of restoring an isolated configuration that only passes on the old branch.\n"
        "- Treat a failing generated test as code that must be validated against the ticket "
        "and domain model. Correct an objectively invalid test fixture or assertion, but "
        "never delete, skip, weaken, or broadly rewrite tests merely to obtain green output.\n"
        "- Do not hand-edit generated lockfiles. Edit the source manifest/configuration; the "
        "outer harness runs the declared setup command, refreshes generated dependency "
        "metadata, then runs the exact deterministic checks.\n"
        "- Never repair `node_modules`, `.venv`, `vendor`, build output, caches, or other "
        "ignored/generated directories directly; those edits are disposable and do not "
        "count as a repository repair. For a missing transitive module, inspect the "
        "requesting package's manifest for its expected version and declare the dependency "
        "durably in this project's source manifest.\n"
        "- A transient runner restriction is `retry` only when no repository change is "
        "needed. A reproducible missing dependency or bad configuration is `repaired` after "
        "you make the repository change.\n"
        "Do not ask the operator for permission to run a build or test command. Your tool "
        "access may intentionally exclude that command. Inspect and repair the repository, "
        "then return the required final marker; the outer harness performs authoritative "
        "setup and verification after you return.\n"
        "Inspect inherited files and configuration before deciding. Preserve unrelated "
        "work and never commit. " + _context_edit_rule(ticket) + " Do not weaken tests or acceptance "
        "checks. The harness will run deterministic verification and an independent "
        "reviewer after any resolved outcome.\n\n"
        "End with exactly one plain-text final line, without Markdown backticks: "
        "RECOVERY: repaired, RECOVERY: retry, or RECOVERY: needs_human."
    ) + test_author.prompt_section(ticket)
    ctx = context.for_prompt(sandbox.repo_for(ticket))
    if ctx:
        prompt += "\n\n## Project context\n" + ctx
    return prompt


_RECOVERY_ACTION = re.compile(
    r"(?im)^\s*`?RECOVERY:\s*(repaired|retry|needs_human)`?\s*$"
)


def parse_recovery(text: str) -> str:
    actions = _RECOVERY_ACTION.findall(text)
    return actions[-1].lower() if actions else "needs_human"


def recovery_contract_valid(text: str) -> bool:
    """Whether the recovery worker honored the machine-readable final-line contract."""
    return bool(_RECOVERY_ACTION.findall(text))


def run_builder(ticket: dict, worktree: str, model: str | None = None) -> dict:
    tools, turns = worker_tools(ticket), worker_turns(ticket)
    return run_claude(
        builder_prompt(ticket, worktree) + tool_rules(tools, turns), cwd=worktree,
        allowed_tools=tools, model=model or os.environ.get("AGENT_TRACKER_BUILDER_MODEL"),
        max_turns=turns, timeout=worker_timeout(ticket), ticket_id=ticket["id"],
    )


def run_test_author(ticket: dict, worktree: str, model: str | None = None) -> dict:
    tools, turns = worker_tools(ticket), worker_turns(ticket)
    return run_claude(
        test_author_prompt(ticket, worktree) + tool_rules(tools, turns), cwd=worktree,
        allowed_tools=tools, model=model or os.environ.get("AGENT_TRACKER_TESTER_MODEL"),
        max_turns=turns, timeout=worker_timeout(ticket), ticket_id=ticket["id"],
    )


def run_reviewer(ticket: dict, worktree: str, diff: str, model: str | None = None) -> dict:
    """Cross-examination of the diff. Returns {'verdict': 'approve'|'changes', ...}."""
    result = run_claude(
        reviewer_prompt(ticket, diff), cwd=worktree, allowed_tools=REVIEWER_TOOLS,
        model=model or os.environ.get("AGENT_TRACKER_REVIEWER_MODEL"),
        max_turns=15, timeout=step_timeout(ticket, 600), ticket_id=ticket["id"],
    )
    return {**result, "verdict": parse_verdict(
                result["text"], explicit_approval=needs_explicit_approval(ticket, diff)),
            "notes": result["text"]}


def run_recovery(ticket: dict, worktree: str, issue: str,
                 model: str | None = None) -> dict:
    tools, turns = worker_tools(ticket), worker_turns(ticket)
    result = run_claude(
        recovery_prompt(ticket, issue) + tool_rules(tools, turns), cwd=worktree,
        allowed_tools=tools, model=model or os.environ.get("AGENT_TRACKER_RECOVERY_MODEL"),
        max_turns=turns, timeout=worker_timeout(ticket), ticket_id=ticket["id"],
    )
    return {**result, "action": parse_recovery(result["text"]),
            "contract_valid": recovery_contract_valid(result["text"]),
            "notes": result["text"]}
