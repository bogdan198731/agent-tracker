"""Reliable Codex CLI lane with live events, hard failures and provider limits."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import cancellation

_SANDBOX_BIN = Path.home() / ".codex" / ".sandbox-bin" / "codex.exe"
_CODEX_SLOTS = threading.BoundedSemaphore(max(1, int(os.environ.get("AGENT_TRACKER_CODEX_WIP", "1"))))
_HEALTH_LOCK = threading.Lock()
_HEALTH_CACHE: tuple[float, dict] | None = None
_SANDBOX_FAILURE_MARKERS = (
    "orchestrator_helper_launch_failed",
    "codex-windows-sandbox-setup.exe is missing",
    "sandbox helper itself is unavailable",
    "fs sandbox helper failed",
)


class CodexError(RuntimeError):
    """The CLI returned an error; partial final output is never treated as success."""

    def __init__(self, message: str, *, seconds: float = 0, tokens: int = 0,
                 queue_seconds: float = 0):
        super().__init__(message)
        self.seconds = seconds
        self.tokens = tokens
        self.queue_seconds = queue_seconds


class CodexTimeout(CodexError):
    """The whole Codex process tree exceeded its ticket timeout."""


def retryable(exc: BaseException) -> bool:
    """Only transient CLI failures consume another automatic attempt."""
    if isinstance(exc, CodexTimeout):
        return True
    text = str(exc).lower()
    return isinstance(exc, CodexError) and any(marker in text for marker in
        ("429", "rate limit", "temporarily unavailable", "connection reset",
         "connection aborted", "service unavailable", "exit 502", "exit 503"))


def codex_exe() -> str:
    override = os.environ.get("AGENT_TRACKER_CODEX_EXE")
    # Codex Desktop may export its WindowsApps package path as an override even
    # though Windows denies that alias to child/background processes. Treat that
    # particular value as a last-resort candidate, not a trusted explicit path.
    packaged_override = bool(override and "\\windowsapps\\" in override.lower())
    if override and not packaged_override:
        return override
    # The Microsoft Store app execution alias returned by PATH can exist while
    # service/background processes are forbidden to execute it (WinError 5).
    # Codex Desktop installs a normal executable specifically for sandboxed and
    # child-process use; prefer it when present.
    if _SANDBOX_BIN.is_file():
        return str(_SANDBOX_BIN)
    if override:
        return override
    exe = shutil.which("codex")
    if exe:
        if exe.lower().endswith(".ps1"):
            cmd = exe[:-4] + ".cmd"
            if os.path.exists(cmd):
                exe = cmd
        return exe
    raise CodexError("codex CLI not found on PATH; install it or set AGENT_TRACKER_CODEX_EXE")


def split_model(model: str | None) -> str | None:
    return model.split("/", 1)[1] or None if model and "/" in model else None


def _usage_from_events(stdout: str) -> dict:
    """Return the largest complete usage snapshot rather than one arbitrary counter."""
    best = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0,
            "total_tokens": 0}

    def visit(value) -> None:
        nonlocal best
        if isinstance(value, dict):
            keys = set(value)
            if keys & {"total_tokens", "tokens_used", "input_tokens", "output_tokens"}:
                input_tokens = int(value.get("input_tokens") or 0)
                output_tokens = int(value.get("output_tokens") or 0)
                cached = int(value.get("cached_input_tokens") or 0)
                total = int(value.get("total_tokens") or value.get("tokens_used") or
                            (input_tokens + output_tokens))
                if total >= best["total_tokens"]:
                    best = {"input_tokens": input_tokens, "output_tokens": output_tokens,
                            "cached_input_tokens": cached, "total_tokens": total}
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    for line in stdout.splitlines():
        try:
            visit(json.loads(line))
        except json.JSONDecodeError:
            continue
    if not best["total_tokens"]:
        hits = [int(n) for n in re.findall(
            r'"(?:total_tokens|tokens_used)"\s*:\s*(\d+)', stdout)]
        best["total_tokens"] = max(hits, default=0)
    return best


def _tokens_from_events(stdout: str) -> int:
    """Backward-compatible helper used by tests and downstream imports."""
    return _usage_from_events(stdout)["total_tokens"]


def _append(log: Path | None, line: str) -> None:
    if not log:
        return
    try:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(line.rstrip() + "\n")
    except OSError:
        pass


def _brief(value: str, limit: int = 240) -> str:
    value = " ".join((value or "").split())
    return value if len(value) <= limit else value[:limit] + "…"


def _event_summary(line: str) -> str:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return _brief(line)
    kind = event.get("type") or event.get("event") or "event"
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    detail = (item.get("command") or item.get("text") or event.get("message") or
              event.get("error") or "")
    usage = _usage_from_events(line)
    suffix = f" · {usage['total_tokens']} tokens" if usage["total_tokens"] else ""
    return f"{kind}{': ' + _brief(str(detail)) if detail else ''}{suffix}"


def _last_message(stdout: str) -> str:
    messages: list[str] = []

    def visit(value) -> None:
        if isinstance(value, dict):
            if value.get("type") in ("agent_message", "message") and isinstance(value.get("text"), str):
                messages.append(value["text"])
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    for line in stdout.splitlines():
        try:
            visit(json.loads(line))
        except json.JSONDecodeError:
            continue
    return messages[-1].strip() if messages else ""


def _reported_failure(stdout: str) -> str:
    """The failure Codex reported in its JSON event stream (a usage limit, an API
    error). That is the real reason an exec failed: stderr often holds only
    unrelated warnings, such as an MCP server failing to refresh its OAuth token."""
    reasons: list[str] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") not in ("error", "turn.failed"):
            continue
        error = event.get("error")
        message = event.get("message") or (error.get("message") if isinstance(error, dict) else error)
        if isinstance(message, str) and message.strip() and message.strip() not in reasons:
            reasons.append(message.strip())
    return " ".join(reasons)


_kill_tree = cancellation.kill_tree  # one tree-kill implementation for every runner


def _diagnostic(blob: str) -> str:
    lower = blob.lower()
    if "state_5.sqlite" in lower or (".codex" in lower and "permission" in lower):
        return (" Codex cannot write its home state. Run the tracker outside a read-only "
                "desktop sandbox or point CODEX_HOME to a writable directory.")
    if "not logged in" in lower or "login" in lower and "required" in lower:
        return " Authenticate once with `codex login`, then retry."
    return ""


def _sandbox_failure(blob: str) -> str | None:
    """Recognize tool infrastructure failures that Codex may exit 0 after reporting."""
    lower = blob.lower()
    if any(marker in lower for marker in _SANDBOX_FAILURE_MARKERS):
        return ("Codex Windows sandbox infrastructure failed; no agent edits can be "
                "trusted. Ensure codex-windows-sandbox-setup.exe, "
                "codex-command-runner.exe, and codex-code-mode-host.exe are beside "
                "the selected codex.exe.")
    return None


def _missing_companions(exe: str) -> list[str]:
    """The Desktop child-process copy must carry the helpers shipped with Codex."""
    path = Path(exe)
    if path.parent.name.lower() != ".sandbox-bin":
        return []
    required = ("codex-windows-sandbox-setup.exe", "codex-command-runner.exe",
                "codex-code-mode-host.exe")
    return [name for name in required if not (path.parent / name).is_file()]


def _codex_env() -> dict[str, str]:
    """Expose the tracker's fast search tool to Codex's PowerShell subprocesses."""
    env = os.environ.copy()
    rg = shutil.which("rg")
    if rg:
        rg_dir = str(Path(rg).parent)
        current = env.get("PATH", "")
        if rg_dir.lower() not in {p.lower() for p in current.split(os.pathsep)}:
            env["PATH"] = rg_dir + os.pathsep + current
    return env


def default_timeout() -> int:
    return int(os.environ.get("AGENT_TRACKER_CODEX_TIMEOUT", "900"))


def run_codex(prompt: str, cwd: str, sandbox: str = "workspace-write",
              model: str | None = None, timeout: int | None = None,
              log: Path | None = None, ticket_id: str | None = None) -> dict:
    """Run Codex, stream JSONL to a ticket log, and fail closed on every CLI error."""
    exe = codex_exe()
    timeout = timeout or default_timeout()
    fd, output_name = tempfile.mkstemp(prefix="codex_last_", suffix=".txt")
    os.close(fd)
    out = Path(output_name)

    def cleanup_output() -> None:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
    argv = [exe, "exec", "--ephemeral", "--color", "never", "--json",
            "-s", sandbox, "-C", str(cwd), "-o", str(out), "-"]
    # Ticket worktrees are Git repos; calibration/planning folders may not be.
    if not (Path(cwd) / ".git").exists():
        argv.insert(2, "--skip-git-repo-check")
    selected_model = split_model(model)
    if selected_model:
        argv += ["-m", selected_model]

    queued_at = time.monotonic()
    with _CODEX_SLOTS:
        queue_seconds = time.monotonic() - queued_at
        started = time.monotonic()
        if log:
            log.write_text(f"# Codex live log\n\nmodel: {selected_model or 'CLI default'}\n",
                           encoding="utf-8")
            _append(log, f"queued: {queue_seconds:.2f}s")
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        kwargs = {"start_new_session": True} if os.name != "nt" else {}
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", creationflags=creationflags,
                env=_codex_env(), **kwargs,
            )
        except OSError as exc:
            cleanup_output()
            hint = (" Set AGENT_TRACKER_CODEX_EXE to a directly executable codex.exe "
                    "path; Microsoft Store WindowsApps aliases may reject background "
                    "processes.") if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) == 5 else ""
            raise CodexError(f"could not start Codex CLI '{exe}': {exc}.{hint}",
                             queue_seconds=queue_seconds) from exc
        except Exception:
            cleanup_output()
            raise
        cancellation.register(ticket_id, proc)  # a human stop kills this tree
        stdout_lines: list[str] = []
        stderr_lines: list[str] = []

        def drain(stream, target: list[str], prefix: str) -> None:
            for line in iter(stream.readline, ""):
                target.append(line)
                _append(log, f"{prefix}{_event_summary(line) if not prefix else _brief(line)}")
            stream.close()

        readers = [
            threading.Thread(target=drain, args=(proc.stdout, stdout_lines, ""), daemon=True),
            threading.Thread(target=drain, args=(proc.stderr, stderr_lines, "stderr: "), daemon=True),
        ]
        for reader in readers:
            reader.start()
        assert proc.stdin is not None
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_tree(proc)
            proc.wait(timeout=20)
            cleanup_output()
            elapsed = time.monotonic() - started
            used = _usage_from_events("".join(stdout_lines))["total_tokens"]
            raise CodexTimeout(
                f"codex exec timed out after {timeout}s; process tree terminated",
                seconds=elapsed, tokens=used, queue_seconds=queue_seconds) from exc
        finally:
            cancellation.unregister(ticket_id, proc)
            for reader in readers:
                reader.join(timeout=10)

        seconds = time.monotonic() - started
        stdout, stderr = "".join(stdout_lines), "".join(stderr_lines)
        infrastructure_error = _sandbox_failure(stderr + "\n" + stdout)
        if infrastructure_error:
            cleanup_output()
            raise CodexError(infrastructure_error, seconds=seconds,
                             tokens=_usage_from_events(stdout)["total_tokens"],
                             queue_seconds=queue_seconds)
        if proc.returncode != 0:
            blob = (stderr or stdout).strip()
            reported = _reported_failure(stdout)
            detail = f"{reported}\n{blob[-500:]}" if reported else blob[-800:]
            cleanup_output()
            raise CodexError(f"codex exec failed (exit {proc.returncode}): {detail}"
                             + _diagnostic(blob), seconds=seconds,
                             tokens=_usage_from_events(stdout)["total_tokens"],
                             queue_seconds=queue_seconds)
        text = out.read_text(encoding="utf-8", errors="replace").strip() if out.exists() else ""
        text = text or _last_message(stdout)
        if not text:
            cleanup_output()
            raise CodexError("codex exec succeeded but produced no final agent message")
        usage = _usage_from_events(stdout)
        _append(log, f"\n## complete\nseconds: {seconds:.2f} · tokens: {usage['total_tokens']}")
        result = {
            "text": text,
            "usd": 0.0,
            "tokens": usage["total_tokens"],
            "token_usage": usage,
            "turns": 1,
            "is_error": False,
            "seconds": seconds,
            "queue_seconds": queue_seconds,
            "exit_code": proc.returncode,
            "model": selected_model or "codex-default",
            "cli_version": health().get("version"),
        }
        cleanup_output()
        return result
    # no return outside the provider slot


def _probe(args: list[str], timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def health(force: bool = False, ttl: int = 60) -> dict:
    """Cached CLI/version/auth diagnostic suitable for the local dashboard."""
    global _HEALTH_CACHE
    now = time.monotonic()
    with _HEALTH_LOCK:
        if not force and _HEALTH_CACHE and now - _HEALTH_CACHE[0] < ttl:
            return dict(_HEALTH_CACHE[1])
        try:
            exe = codex_exe()
            missing = _missing_companions(exe)
            if missing:
                raise CodexError("Codex child-process installation is incomplete; missing: "
                                 + ", ".join(missing))
            version_proc = _probe([exe, "--version"])
            version = (version_proc.stdout or version_proc.stderr).strip().splitlines()
            if version_proc.returncode != 0:
                raise CodexError("version probe failed: " + " ".join(version)[-300:])
            auth_proc = _probe([exe, "login", "status"])
            auth_text = (auth_proc.stdout or auth_proc.stderr).strip()
            ok = auth_proc.returncode == 0
            result = {"ok": ok, "version": version[0] if version else "unknown",
                      "authenticated": ok, "path": exe,
                      "error": None if ok else (auth_text[-300:] or "Codex is not authenticated")}
        except (OSError, subprocess.TimeoutExpired, CodexError) as exc:
            result = {"ok": False, "version": None, "authenticated": False,
                      "path": None, "error": str(exc)}
        _HEALTH_CACHE = (now, result)
        return dict(result)


def _sandbox_verification_rule() -> str:
    return (
        "\n\n## Codex sandbox verification rule\n"
        "- The outer Agent Tracker harness runs setup and every acceptance command after "
        "you return; its result is authoritative.\n"
        "- You may run a relevant check once while developing. If it fails because the "
        "sandbox cannot execute or spawn a process (for example `spawn EPERM`, permission "
        "denied, operation not permitted, or a sandbox policy error), stop retrying it.\n"
        "- Do not change worker counts, invoke lower-level compilers, start a browser or "
        "server, or seek alternate execution paths for that environment failure. Inspect "
        "the source, report that verification is deferred to the harness, and finish.\n"
    )


def run_builder(ticket: dict, worktree: str, model: str | None = None) -> dict:
    from . import agents_live, sandbox as ticket_sandbox
    log = ticket_sandbox.transcript_path(ticket["id"], ticket["execution"].get("attempt", 1),
                                         "builder-log")
    prompt = agents_live.builder_prompt(ticket, worktree) + _sandbox_verification_rule()
    return run_codex(prompt, worktree, sandbox="workspace-write", model=model,
                     timeout=agents_live.step_timeout(ticket, default_timeout()),
                     log=log, ticket_id=ticket["id"])


def run_test_author(ticket: dict, worktree: str, model: str | None = None) -> dict:
    from . import agents_live, sandbox as ticket_sandbox
    log = ticket_sandbox.transcript_path(ticket["id"], ticket["execution"].get("attempt", 1),
                                         "tester-log")
    prompt = agents_live.test_author_prompt(ticket, worktree) + _sandbox_verification_rule()
    return run_codex(prompt, worktree, sandbox="workspace-write", model=model,
                     timeout=agents_live.step_timeout(ticket, default_timeout()),
                     log=log, ticket_id=ticket["id"])


def run_reviewer(ticket: dict, worktree: str, diff: str, model: str | None = None) -> dict:
    from . import agents_live, sandbox as ticket_sandbox
    log = ticket_sandbox.transcript_path(ticket["id"], ticket["execution"].get("attempt", 1),
                                         "reviewer-log")
    res = run_codex(agents_live.reviewer_prompt(ticket, diff), worktree,
                    sandbox="read-only", model=model,
                    timeout=agents_live.step_timeout(ticket, default_timeout()),
                    log=log, ticket_id=ticket["id"])
    return {**res, "verdict": agents_live.parse_verdict(
                res["text"], explicit_approval=agents_live.needs_explicit_approval(ticket, diff)),
            "notes": res["text"]}


def run_recovery(ticket: dict, worktree: str, issue: str,
                 model: str | None = None) -> dict:
    from . import agents_live, sandbox as ticket_sandbox
    log = ticket_sandbox.transcript_path(ticket["id"], ticket["execution"].get("attempt", 1),
                                         "recovery-log")
    prompt = agents_live.recovery_prompt(ticket, issue) + _sandbox_verification_rule()
    res = run_codex(prompt, worktree, sandbox="workspace-write", model=model,
                    timeout=agents_live.step_timeout(ticket, default_timeout()),
                    log=log, ticket_id=ticket["id"])
    return {**res, "action": agents_live.parse_recovery(res["text"]),
            "contract_valid": agents_live.recovery_contract_valid(res["text"]),
            "notes": res["text"]}
