"""schema.sql seeds transition legality as data and state_machine.py mirrors it
in Python; each file claims to be kept in sync with the other, but nothing
verified that until now. A drifted row would not corrupt the board (the DB
re-checks legality), but it would wedge tickets at runtime: the orchestrator
would request a transition the database refuses. This test fails at commit time
instead."""

import re
import unittest
from pathlib import Path

from orchestrator import migrate
from orchestrator.state_machine import TRANSITIONS

ROOT = Path(__file__).resolve().parent.parent

# Every (from_state, to_state, trigger, actor-kind) the pure state machine allows.
PYTHON_TABLE = {(t.from_state.value, t.to_state.value, t.trigger.value, t.actor.value)
                for t in TRANSITIONS}


def sql_transition_rows(sql: str) -> list[tuple[str, str, str, str]]:
    """All rows inserted into allowed_transitions anywhere in the given SQL."""
    rows: list[tuple[str, str, str, str]] = []
    for block in re.findall(r"insert into allowed_transitions[^;]*;", sql, re.S):
        block = re.sub(r"--[^\n]*", "", block)          # strip SQL comments
        rows += re.findall(
            r"\('([a-z_]+)',\s*'([a-z_]+)',\s*'([a-z_]+)',\s*'([a-z_]+)'\)", block)
    return rows


class SchemaMatchesStateMachine(unittest.TestCase):
    def setUp(self):
        sql = (ROOT / "schema.sql").read_text(encoding="utf-8")
        self.schema_rows = sql_transition_rows(sql)
        self.assertTrue(self.schema_rows, "parser found no allowed_transitions seed")

    def test_seed_equals_the_python_table(self):
        schema = set(self.schema_rows)
        self.assertEqual(
            schema, PYTHON_TABLE,
            "\nonly in schema.sql: %s\nonly in state_machine.py: %s" % (
                sorted(schema - PYTHON_TABLE), sorted(PYTHON_TABLE - schema)))

    def test_seed_has_no_duplicate_dispatch_keys(self):
        # The table's primary key is (from_state, trigger_name); a duplicate in
        # the seed would abort the whole schema on a fresh database.
        keys = [(row[0], row[2]) for row in self.schema_rows]
        self.assertEqual(sorted(set(keys)), sorted(keys))

    def test_migrations_converge_on_the_same_table(self):
        # migrate.py retrofits rows onto databases created before an addition;
        # every row it applies must exist verbatim in the fresh-DB seed, so old
        # and new installations end up with the identical legality table.
        migrate_rows = set(sql_transition_rows(migrate.DDL))
        self.assertTrue(migrate_rows, "parser found no migration transition rows")
        self.assertLessEqual(
            migrate_rows, set(self.schema_rows),
            "migrate.py inserts rows the schema seed does not have: %s"
            % sorted(migrate_rows - set(self.schema_rows)))


if __name__ == "__main__":
    unittest.main()
