"""The reviewer reads the diff inline, so a scaffolding commit (framework skeleton
plus lockfile) could exceed the model's prompt limit and crash the review gate.
The diff is shrunk to hand-written code, and whatever is dropped is named so the
reviewer knows to read it in the working tree instead of assuming it unchanged."""

import unittest

from orchestrator import agents_live


def section(path: str, lines: int = 3) -> str:
    body = "".join(f"+line {i}\n" for i in range(lines))
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n{body}"


class ReviewDiff(unittest.TestCase):
    def test_small_diff_is_untouched(self):
        diff = section("src/app/app.component.ts") + section("src/app/app.routes.ts")

        self.assertEqual(agents_live.review_diff(diff), diff)

    def test_generated_files_collapse_to_a_named_line(self):
        diff = section("src/app/landing.component.ts") + section("package-lock.json", 13_000)

        shown = agents_live.review_diff(diff)

        self.assertIn("landing.component.ts", shown)
        self.assertNotIn("+line 9000", shown)                 # lockfile body dropped
        self.assertIn("package-lock.json", shown)             # but named
        self.assertIn("generated file", shown)
        self.assertIn("diff trimmed for review", shown)

    def test_budget_keeps_the_ticket_footprint_first(self):
        diff = (section("vendor/huge.ts", 4_000)
                + section("src/app/app.component.ts", 5))

        shown = agents_live.review_diff(diff, footprint=["src/app/app.component.ts"],
                                        max_chars=2_000)

        self.assertIn("src/app/app.component.ts", shown)
        self.assertIn("+line 3", shown)                       # footprint body survives
        self.assertIn("vendor/huge.ts (", shown)              # the bulky one is named
        self.assertIn("diff budget reached", shown)
        self.assertLess(len(shown), 4_000)

    def test_lockfile_only_diff_still_reports_what_changed(self):
        shown = agents_live.review_diff(section("yarn.lock", 5_000))

        self.assertIn("yarn.lock", shown)
        self.assertIn("generated file", shown)

    def test_empty_diff_passes_through(self):
        self.assertEqual(agents_live.review_diff(""), "")

    def test_reviewer_prompt_uses_the_shrunk_diff(self):
        ticket = {"id": "T-1", "title": "t", "acceptance": [],
                  "spec": {"goal": "g", "files": ["src/app/app.component.ts"]},
                  "execution": {}}
        diff = section("src/app/app.component.ts") + section("package-lock.json", 13_000)

        prompt = agents_live.reviewer_prompt(ticket, diff)

        self.assertIn("src/app/app.component.ts", prompt)
        self.assertIn("generated file", prompt)
        self.assertLess(len(prompt), 50_000)


if __name__ == "__main__":
    unittest.main()
