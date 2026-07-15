"""Conflict-aware, WIP-limited scheduling — in-memory, zero cost (design doc 8.5).

    python scheduling_demo.py

Uses the exact `dispatcher.may_dispatch()` the real DB loop uses. Shows disjoint
tickets running in parallel while tickets touching the same files serialize, and
an unknown-footprint ticket taking the fleet exclusively. Ends with a Gantt so
you can read the overlaps directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from orchestrator import dispatcher

WIP = 2


@dataclass
class Job:
    id: str
    files: set[str]
    work: int
    state: str = "ready"          # ready -> active -> done
    remaining: int = 0
    start: int = 0
    end: int = 0
    label: str = field(default="")


JOBS = [
    Job("AUTH-1", {"auth.py", "session.py"}, work=2),
    Job("BILL-1", {"billing.py"}, work=2),
    Job("AUTH-2", {"auth.py"}, work=2),          # overlaps AUTH-1 -> must wait
    Job("UI-1", {"ui.py"}, work=1),
    Job("MIGRATE", set(), work=1),               # unknown footprint -> exclusive
]


def run(jobs: list[Job], wip: int) -> int:
    tick = 0
    while any(j.state != "done" for j in jobs):
        tick += 1
        events: list[str] = []
        for j in jobs:                            # progress the fleet
            if j.state == "active":
                j.remaining -= 1
                if j.remaining == 0:
                    j.state, j.end = "done", tick
                    events.append(f"done {j.id}")
        for j in jobs:                            # dispatch by priority (list order)
            if j.state != "ready":
                continue
            inflight = [(a.id, a.files) for a in jobs if a.state == "active"]
            ok, why = dispatcher.may_dispatch(j.files, inflight, wip)
            if ok:
                j.state, j.remaining, j.start = "active", j.work, tick
                events.append(f"dispatch {j.id} {sorted(j.files) or '{unknown}'}")
            else:
                events.append(f"hold {j.id} ({why})")
        active = [j.id for j in jobs if j.state == "active"]
        print(f"tick {tick}: " + "  |  ".join(events))
        print(f"         in flight: {', '.join(active) or '-'}")
    return tick


def gantt(jobs: list[Job], last: int) -> None:
    print("\nschedule (# = in flight):")
    width = max(len(j.id) for j in jobs)
    header = " " * (width + 2) + "".join(f"{i:<2}" for i in range(1, last + 1))
    print(header)
    for j in jobs:
        cells = "".join("# " if j.start <= i < j.end else ". " for i in range(1, last + 1))
        print(f"  {j.id:<{width}} {cells} {sorted(j.files) or '{unknown}'}")


def main() -> None:
    print(f"conflict-aware scheduling, WIP limit = {WIP}\n")
    last = run(JOBS, WIP)
    gantt(JOBS, last)
    a1 = next(j for j in JOBS if j.id == "AUTH-1")
    a2 = next(j for j in JOBS if j.id == "AUTH-2")
    b1 = next(j for j in JOBS if j.id == "BILL-1")
    overlaps = lambda x, y: x.start < y.end and y.start < x.end
    print("\nchecks:")
    print(f"  AUTH-1 vs AUTH-2 (share auth.py): overlap = {overlaps(a1, a2)}  (want False)")
    print(f"  AUTH-1 vs BILL-1 (disjoint):      overlap = {overlaps(a1, b1)}  (want True)")


if __name__ == "__main__":
    main()
