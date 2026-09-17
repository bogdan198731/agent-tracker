"""Execution backends: the same state machine, two ways to do the real work.

The orchestrator loop is identical for both; only the effect-producing steps
(build, CI, review, merge) differ. SimBackend uses spec.sim.* hints and costs
nothing; LiveBackend spawns real Claude workers in a git worktree and runs the
acceptance commands as the CI gate. Select with AGENT_TRACKER_LIVE=1.

Every method takes the ticket dict freshly loaded from the DB, so backends hold
no per-ticket state — the worktree (on disk) and the execution zone (in the DB)
carry everything across ticks.
"""

from __future__ import annotations

from . import agents_live, rails, runners, sandbox, test_author, workers  # noqa: F401 (agents_live kept for compat)


class SimBackend:
    live = False

    def dispatch_routing(self, ticket: dict) -> dict:
        return workers.choose_builder(ticket)

    def prepare_sandbox(self, ticket: dict) -> None:
        pass  # no filesystem side effects in simulation

    def build(self, ticket: dict) -> dict:
        r = workers.build(ticket)
        return {"tokens": r["tokens"], "usd": r["usd"],
                "diff_nonempty": r["outcome"] != "budget_blowup",
                "note": r["outcome"], "seconds": 0, "changed_files": []}

    def run_checks(self, ticket: dict) -> tuple[bool, list[str]]:
        return rails.run_checks(ticket), []

    def review(self, ticket: dict) -> dict:
        return {"verdict": workers.review(ticket), "notes": "", "usd": 0.0, "tokens": 0}

    def recover(self, ticket: dict) -> dict:
        action = ticket["spec"].get("sim", {}).get("recovery", "needs_human")
        return {"action": action, "resolved": action in ("repaired", "retry"),
                "notes": f"simulated recovery: {action}", "usd": 0.0, "tokens": 0,
                "seconds": 0, "changed_files": []}

    def merge(self, ticket: dict) -> dict:
        return {"green": True, "failures": [], "rolled_back": False}

    def cleanup(self, ticket: dict) -> None:
        pass


class LiveBackend:
    live = True

    def dispatch_routing(self, ticket: dict) -> dict:
        return workers.choose_builder(ticket)

    def prepare_sandbox(self, ticket: dict) -> None:
        sandbox.prepare(ticket)

    def build(self, ticket: dict) -> dict:
        attempt = ticket["execution"].get("attempt", 1)
        wt = sandbox.workdir(ticket)
        out_of_turns = None
        try:
            res = runners.run_builder(ticket, str(wt))  # claude CLI or OpenAI-compatible
        except agents_live.TurnBudgetExhausted as exc:
            # Out of turns mid-work. What it edited is still in the sandbox: let the
            # deterministic gates judge it instead of throwing the run's work away.
            out_of_turns = exc
            res = {"text": str(exc), "turns": getattr(exc, "turns", 0) or 0,
                   **{key: getattr(exc, key, 0) or 0 for key in ("tokens", "usd", "seconds")}}
        sandbox.save_transcript(ticket["id"], attempt, "builder", res["text"])
        setup_green, setup_failures = sandbox.run_setup(ticket, wt)
        if not setup_green:
            failure = RuntimeError("project setup failed after scaffolding:\n" +
                                   "\n\n".join(setup_failures))
            for key in ("tokens", "usd", "seconds"):   # the build before it was still paid for
                setattr(failure, key, res.get(key, 0))
            raise failure
        diff_nonempty = sandbox.commit(ticket, attempt)
        if out_of_turns is not None and not diff_nonempty:
            raise out_of_turns          # nothing to verify: the failure stands as it was
        note = (f"out of turns after {res['turns']} turns; verifying the unfinished work"
                if out_of_turns is not None else f"{res['turns']} turns, ${res['usd']:.2f}")
        return {"tokens": res["tokens"], "usd": res["usd"],
                "diff_nonempty": diff_nonempty, "incomplete": out_of_turns is not None,
                "note": note,
                "text": res["text"], "changed_files": sandbox.changed_files(ticket),
                **{k: res[k] for k in
                   ("seconds", "queue_seconds", "token_usage", "model", "cli_version",
                    "provider_failover")
                   if k in res}}

    def author_tests(self, ticket: dict) -> dict:
        """A QA agent writes the ticket's acceptance tests before the build."""
        return test_author.author(ticket)

    def run_checks(self, ticket: dict) -> tuple[bool, list[str]]:
        restored = test_author.enforce(ticket)   # authored tests back to what QA wrote
        green, failures = sandbox.run_acceptance(ticket)
        if restored and not green:
            failures = [("The acceptance tests written before the build were changed, so the "
                         "harness restored them: " + ", ".join(restored)
                         + ". Make the code pass them as written."), *failures]
        return green, failures

    def review(self, ticket: dict) -> dict:
        wt = sandbox.workdir(ticket)
        attempt = ticket["execution"].get("attempt", 1)
        d = sandbox.review_diff(ticket)
        sandbox.save_transcript(ticket["id"], attempt, "diff", d)  # persist for the detail view
        rev = runners.run_reviewer(ticket, str(wt), d)
        sandbox.save_transcript(ticket["id"], attempt, "reviewer", rev["notes"])
        return {"verdict": rev["verdict"], "notes": rev["notes"],
                "usd": rev["usd"], "tokens": rev["tokens"],
                **{k: rev[k] for k in
                   ("seconds", "queue_seconds", "token_usage", "provider_failover") if k in rev}}

    def recover(self, ticket: dict) -> dict:
        """Give a separate agent one repair/adjudication pass in the frozen sandbox."""
        wt = sandbox.workdir(ticket)
        attempt = ticket["execution"].get("attempt", 1)
        issue = ticket["execution"].get("recovery_issue") or "Unclassified failure"
        previous = ticket["execution"].get("recovery_notes")
        if previous:
            issue += ("\n\nPrevious recovery result did not produce a green build. Do not "
                      "repeat it; use the fresh preflight to correct its diagnosis:\n" +
                      previous[-3000:])
        try:
            preflight_green, preflight_failures = sandbox.run_acceptance(ticket, wt)
            if preflight_green:
                issue += ("\n\nFresh deterministic recovery preflight: PASS. Investigate the "
                          "original failure and return retry only if no repository repair "
                          "is needed.")
            else:
                issue += ("\n\nFresh deterministic recovery preflight: FAIL\n" +
                          "\n\n".join(preflight_failures)[-5000:])
        except Exception as exc:  # the recovery agent should see runner crashes too
            issue += f"\n\nFresh deterministic recovery preflight crashed: {exc}"
        before = sandbox.working_tree_fingerprint(ticket)
        res = runners.run_recovery(ticket, str(wt), issue)
        sandbox.save_transcript(ticket["id"], attempt, "recovery", res["notes"])
        action = res["action"]
        notes = res["notes"]
        changed_during_recovery = before != sandbox.working_tree_fingerprint(ticket)
        if not res.get("contract_valid", True) and changed_during_recovery:
            # Some headless agents still ask permission for a command they cannot run and
            # omit the final marker after making a useful edit. Do not grant approval based
            # on prose: classify the edit only as a candidate repair, then force it through
            # setup, deterministic CI, and the independent reviewer below.
            action = "repaired"
            notes += ("\n\nHarness note: recovery changed the sandbox but omitted its final "
                      "marker; treating the edit as a candidate repair and validating it.")
        elif action == "repaired" and not changed_during_recovery:
            action = "retry"
            notes += ("\n\nHarness note: no durable repository edit was detected. Changes "
                      "inside ignored/generated paths do not count as a repair; verification "
                      "will run, and a later recovery cycle will receive this history.")
        resolved = action in ("repaired", "retry")
        setup_failures: list[str] = []
        if resolved:
            setup_green, setup_failures = sandbox.run_setup(ticket, wt)
            if not setup_green:
                resolved, action = False, "needs_human"
            else:
                sandbox.commit(ticket, attempt)
        if setup_failures:
            notes += "\n\nRecovery setup failed:\n" + "\n\n".join(setup_failures)
        return {"action": action, "resolved": resolved, "notes": notes,
                "usd": res["usd"], "tokens": res["tokens"],
                "changed_files": sandbox.changed_files(ticket),
                **{k: res[k] for k in
                   ("seconds", "queue_seconds", "token_usage", "model", "cli_version",
                    "provider_failover")
                   if k in res}}

    def merge(self, ticket: dict) -> dict:
        return sandbox.integrate(ticket)

    def cleanup(self, ticket: dict) -> None:
        sandbox.teardown(ticket)


def select(live: bool):
    return LiveBackend() if live else SimBackend()
