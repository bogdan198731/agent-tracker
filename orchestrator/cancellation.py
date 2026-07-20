"""Human stop control for in-flight agent work.

A stop is two things. The durable half is the `human.stop_requested` event in the
DB — any orchestrator process sees it on its next sweep and applies the state
transition, so a stop clicked in the UI reaches a build owned by a CLI-launched
orchestrator too. The process-local half lives here: every runner registers its
live subprocess per ticket, and cancel() kills the whole tree, so a stop lands in
seconds instead of after the step's timeout. The ticket's sandbox worktree is
preserved (frozen for the human gate) and the discarded step's spend was already
metered — stopping never loses audit data or paid work.
"""

from __future__ import annotations

import os
import subprocess
import threading

_LOCK = threading.Lock()
_PROCS: dict[str, set] = {}        # ticket_id -> live runner Popen handles
_CANCELLED: set[str] = set()       # tickets whose current step must abort


class BuildCancelled(RuntimeError):
    """Raised by loop-based runners (no subprocess to kill) on a human stop."""


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill a runner and its children — CLIs spawn node/shell subprocesses."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    else:  # pragma: no cover - Windows is the primary deployment
        import signal
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()   # not a group leader (spawned without start_new_session)


def register(ticket_id: str | None, proc: subprocess.Popen) -> None:
    """Track a live runner so a stop can kill it. No-op for ticketless calls
    (planning, calibration). If the stop raced the spawn, honor it immediately."""
    if not ticket_id:
        return
    with _LOCK:
        _PROCS.setdefault(ticket_id, set()).add(proc)
        raced = ticket_id in _CANCELLED
    if raced:
        kill_tree(proc)


def unregister(ticket_id: str | None, proc: subprocess.Popen) -> None:
    if not ticket_id:
        return
    with _LOCK:
        _PROCS.get(ticket_id, set()).discard(proc)


def cancelled(ticket_id: str | None) -> bool:
    with _LOCK:
        return ticket_id in _CANCELLED


def clear(ticket_id: str) -> None:
    """The stop was honored (state transition applied) — forget the local mark."""
    with _LOCK:
        _CANCELLED.discard(ticket_id)


def cancel(ticket_id: str) -> bool:
    """Mark the ticket stopped and kill any live runner THIS process owns.
    Idempotent. Returns whether a registered runner was actually killed."""
    with _LOCK:
        _CANCELLED.add(ticket_id)
        procs = list(_PROCS.get(ticket_id, ()))
    for proc in procs:
        kill_tree(proc)
    return bool(procs)
