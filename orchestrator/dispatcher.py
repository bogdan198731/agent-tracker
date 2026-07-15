"""Conflict-aware, WIP-limited dispatch (design doc section 8.5).

The dispatcher decides which `ready` tickets may enter the fleet:
  * a WIP limit caps how many tickets are in flight at once (the worker pool);
  * a ticket whose predicted file footprint overlaps any in-flight ticket is
    held — disjoint tickets run in parallel, overlapping ones serialize, which
    keeps the merge queue from thrashing at high parallelism.

`may_dispatch` is a pure predicate with no I/O, so the real DB loop, the
in-memory scheduling demo, and the unit tests all share one source of truth.
The footprint is `spec.files` (planner-annotated; refined by history in a fuller
build). An empty footprint means "unknown" — treated conservatively as needing
exclusive access rather than assumed disjoint.
"""

from __future__ import annotations

import os

WIP_LIMIT = int(os.environ.get("AGENT_TRACKER_WIP", "2"))

# States that occupy a worker slot and hold a file footprint.
ACTIVE_STATES = ("queued", "in_progress", "verifying", "in_review", "approved", "merging")


def footprint(ticket: dict) -> set[str]:
    """Predicted files plus explicitly shared integration entrypoints."""
    spec = ticket.get("spec") or {}
    return set(spec.get("files") or []) | set(spec.get("shared_files") or [])


def may_dispatch(candidate: set[str],
                 inflight: list[tuple[str, set[str]]],
                 wip_limit: int = WIP_LIMIT) -> tuple[bool, str]:
    """Can a ready ticket with `candidate` footprint be dispatched now?

    inflight: (ticket_id, footprint) for every currently active ticket.
    Returns (ok, reason) — reason explains a hold for logs/visualization.
    """
    active = len(inflight)
    if active >= wip_limit:
        return False, f"WIP {active}/{wip_limit} full"
    if not candidate:
        if active:
            return False, "unknown footprint — needs exclusive access"
        return True, "clear (exclusive, unknown footprint)"
    for tid, fp in inflight:
        clash = candidate & fp
        if clash:
            return False, f"conflicts with {tid} on {', '.join(sorted(clash))}"
    return True, "clear"
