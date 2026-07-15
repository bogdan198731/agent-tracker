"""Unit tests for the learning loop: mining and learned-rule enforcement."""

import unittest

from orchestrator import postmortem, rails


def sensitive_ticket():
    return {"id": "SEC-1", "title": "Harden login",
            "spec": {"goal": "rotate tokens", "files": ["auth.py", "login.py"]}}


class Mining(unittest.TestCase):
    def test_always_emits_cited_kb_entry(self):
        learned = postmortem.mine(sensitive_ticket())
        (entry,) = [e for e in learned["kb_entries"] if e["id"] == "kb://sec-1"]
        self.assertEqual(entry["source_ticket"], "SEC-1")
        self.assertEqual(entry["ttl_days"], 90)

    def test_sensitive_files_produce_a_lint_rule(self):
        learned = postmortem.mine(sensitive_ticket())
        (rule,) = learned["lint_rules"]
        self.assertEqual(rule["require_kb"], "kb://sec-1")
        self.assertIn("auth.py", rule["match_files"])
        self.assertIn("login.py", rule["match_files"])

    def test_ordinary_files_produce_no_rule(self):
        learned = postmortem.mine({"id": "T9", "title": "docs", "spec": {"files": ["README.md"]}})
        self.assertEqual(learned["lint_rules"], [])

    def test_multi_attempt_adds_a_gotcha_entry(self):
        learned = postmortem.mine(sensitive_ticket(), attempts=3,
                                  feedback=["CI checks failed: race condition"])
        ids = [e["id"] for e in learned["kb_entries"]]
        self.assertIn("kb://sec-1-gotcha", ids)

    def test_abandoned_ticket_makes_no_rule(self):
        learned = postmortem.mine(sensitive_ticket(), abandoned=True)
        self.assertEqual(learned["lint_rules"], [])


class LearnedRuleEnforcement(unittest.TestCase):
    def setUp(self):
        self.rules = postmortem.mine(sensitive_ticket())["lint_rules"]

    def test_violation_is_flagged(self):
        newcomer = {"id": "SEC-2", "spec": {"goal": "add SSO", "files": ["auth.py"],
                                            "context": [{"path": "auth.py", "reason": "edit"}]}}
        problems = rails.check_learned_rules(newcomer, self.rules)
        self.assertEqual(len(problems), 1)
        self.assertIn("kb://sec-1", problems[0])
        self.assertIn("SEC-1", problems[0])

    def test_linking_the_kb_satisfies_the_rule(self):
        compliant = {"id": "SEC-2", "spec": {"goal": "add SSO", "files": ["auth.py"],
                                             "context": [{"doc": "kb://sec-1"}]}}
        self.assertEqual(rails.check_learned_rules(compliant, self.rules), [])

    def test_disjoint_ticket_is_unaffected(self):
        unrelated = {"id": "T3", "spec": {"goal": "docs", "files": ["README.md"]}}
        self.assertEqual(rails.check_learned_rules(unrelated, self.rules), [])


class ContextLinks(unittest.TestCase):
    def test_extracts_every_reference_form(self):
        ticket = {"spec": {"context": [
            {"doc": "kb://a"}, {"kb": "kb://b"}, {"ticket": "TCK-9"},
            {"path": "x.py", "reason": "no link here"}, "kb://c"]}}
        self.assertEqual(rails.context_links(ticket), {"kb://a", "kb://b", "TCK-9", "kb://c"})


if __name__ == "__main__":
    unittest.main()
