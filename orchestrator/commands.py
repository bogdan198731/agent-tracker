"""Cross-platform executable resolution for deterministic harness commands."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Sequence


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
    if not resolved:
        raise FileNotFoundError(
            f"command not found: {executable!r}; install it or add its executable/shim to PATH")
    command[0] = resolved
    return command
