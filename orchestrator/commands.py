"""Cross-platform executable resolution for deterministic harness commands."""

from __future__ import annotations

import shutil
import os
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from orchestrator import cancellation


def command_env() -> dict[str, str]:
    """Environment in which the current packaged Python remains executable.

    Desktop/sandbox runtimes may intentionally replace PATH even though the
    application itself is running under a valid bundled interpreter. Legacy
    operator checks such as ``python -m unittest`` still need that interpreter.
    CI is set because nobody is watching a harness check: vitest, jest and similar
    runners start in watch mode without it and never exit.
    """
    env = os.environ.copy()
    runtime_dir = str(Path(sys.executable).resolve().parent)
    entries = (env.get("PATH") or "").split(os.pathsep)
    if not any(entry.lower() == runtime_dir.lower() for entry in entries):
        env["PATH"] = runtime_dir + os.pathsep + (env.get("PATH") or "")
    env["CI"] = "1"
    return env


def run_bounded(command, *, cwd, timeout: float, shell: bool = False,
                env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """subprocess.run whose timeout really ends the command.

    subprocess.run kills only the direct child on timeout, and on Windows then
    waits for output that grandchildren (npm -> node -> vitest) still hold open,
    so one command that never exits wedges the harness forever. Here the whole
    process tree is killed, and stdin is closed so nothing can wait for input.
    Raises subprocess.TimeoutExpired, carrying whatever output was collected.
    """
    proc = subprocess.Popen(command, shell=shell, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace",
                            start_new_session=os.name != "nt")   # POSIX: killable as a group
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        cancellation.kill_tree(proc)
        try:
            exc.stdout, exc.stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass          # a process that escaped the tree still holds the pipes: drop its output
        raise
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def resolve_argv(argv: Sequence[str], cwd: str | Path | None = None) -> list[str]:
    """Resolve argv[0] without enabling a command shell.

    On Windows, package-manager entrypoints are commonly ``npm.cmd``/``npx.cmd``
    while tickets intentionally store the portable names ``npm``/``npx``.
    ``CreateProcess`` does not perform the same PATHEXT lookup as an interactive
    PowerShell session, so give subprocess the absolute shim path.
    """
    command = [str(part) for part in argv]
    if not command:
        raise ValueError("cannot run an empty command")

    executable = command[0]
    local = (Path(cwd) / executable).resolve() if cwd else None
    if local and local.is_file():
        resolved = str(local)
    else:
        resolved = shutil.which(executable)
    if not resolved and executable.lower() in {"python", "python3", "python.exe"}:
        # The application is already running under Python, so its interpreter
        # is the safest deterministic fallback in a packaged desktop runtime.
        resolved = sys.executable
    if not resolved:
        raise FileNotFoundError(
            f"command not found: {executable!r}; install it or add its executable/shim to PATH")
    command[0] = resolved
    return command
