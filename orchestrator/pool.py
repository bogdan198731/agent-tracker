"""Async execution pool — run the slow, DB-free backend steps off the tick thread.

The bottleneck in v1 was that `advance()` called `BACKEND.build/review/run_checks`
inline, so the whole board froze while one agent worked: live builds were strictly
one-at-a-time. This pool moves those steps into background workers. The tick thread
stays the *only* writer of ticket state — a worker just produces an effect (call the
agent, run the suite) and hands the result back; the next tick collects it and applies
the transition through `transition_ticket()` exactly as before. So "fifty tickets in
flight" becomes real without weakening the single-writer invariant.

A step is keyed by (ticket_id, attempt, phase): submit once, poll until done, take the
result. In simulation the executor is *inline* — the job runs on submit and completes in
the same tick, so simulated runs behave exactly as they did. In live mode it is a real
thread pool sized to the dispatcher's WIP limit, so disjoint tickets build concurrently.
"""

from __future__ import annotations

import threading
from concurrent.futures import Future, ThreadPoolExecutor


class InlineExecutor:
    """Runs the job synchronously on submit — no threads, no latency, no concurrency.
    Used in simulation and tests so the loop's tick-by-tick behavior is unchanged."""

    def submit(self, fn, *args):
        f: Future = Future()
        try:
            f.set_result(fn(*args))
        except BaseException as e:  # noqa: BLE001 — re-raised to the caller via .result()
            f.set_exception(e)
        return f

    def shutdown(self, wait: bool = True) -> None:
        pass


class ExecutionPool:
    """Tracks one in-flight Future per step key. Only the tick thread mutates the map;
    the lock guards against a second driver thread (e.g. two concurrent live builds)."""

    def __init__(self, executor):
        self._ex = executor
        self._jobs: dict[tuple, Future] = {}
        self._lock = threading.Lock()

    def status(self, key: tuple) -> str:
        """'absent' (never submitted) | 'running' (in flight) | 'ready' (result waiting)."""
        with self._lock:
            f = self._jobs.get(key)
        if f is None:
            return "absent"
        return "ready" if f.done() else "running"

    def submit(self, key: tuple, fn, *args) -> None:
        with self._lock:
            if key not in self._jobs:
                self._jobs[key] = self._ex.submit(fn, *args)

    def take(self, key: tuple):
        """Pop and return the finished job's result (re-raises if the job raised)."""
        with self._lock:
            f = self._jobs.pop(key)
        return f.result()

    def busy(self) -> bool:
        """True while any step is outstanding — running, or finished but not yet
        collected. The loop isn't idle just because a tick made no move: a build may be
        running off-thread, or a result may be sitting ready for the next tick to apply."""
        with self._lock:
            return bool(self._jobs)

    def has(self, ticket_id: str) -> bool:
        """Any uncollected job (running or finished) for this ticket — used by a single
        ticket's driver to tell 'mid-build, keep polling' from 'stuck, stop'."""
        with self._lock:
            return any(k[0] == ticket_id for k in self._jobs)

    def reset(self) -> None:
        with self._lock:
            self._jobs.clear()


def select(live: bool, max_workers: int) -> ExecutionPool:
    executor = ThreadPoolExecutor(max_workers=max(1, max_workers)) if live else InlineExecutor()
    return ExecutionPool(executor)
