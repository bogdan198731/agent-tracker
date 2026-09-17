"""Archive keeps a board before starting a new one; Reset keeps nothing."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from ui import server
except SystemExit:  # psycopg missing: the server module refuses to import
    server = None

BOARD = {
    "events": [{"seq": 1, "ticket_id": "UI-1", "kind": "ticket.created", "created_at": "2026-09-17T09:00:00"},
               {"seq": 2, "ticket_id": "UI-1", "kind": "ticket.state_changed", "created_at": "2026-09-17T10:30:00"}],
    "transitions_log": [{"id": 1, "ticket_id": "UI-1"}],
    "spend_ledger": [{"ticket_id": "UI-1", "usd": 0.25}, {"ticket_id": "UI-2", "usd": "1.5"}],
    "kb_entries": [], "lint_rules": [],
    "tickets": [{"id": "EPIC-1", "type": "epic", "title": "Pokemon game", "state": "draft", "spec": {}},
                {"id": "UI-1", "type": "feature", "title": "map", "state": "done", "spec": {}},
                {"id": "UI-2", "type": "feature", "title": "boss", "state": "escalated",
                 "spec": {"repo": "D:/Test/Pokemon7"}}],
}


class _Cur:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        sql = self.calls[-1][0]
        if "json_agg" in sql:
            table = sql.rsplit(" from ", 1)[1].split()[0]
            return {"rows": BOARD[table]}
        if "returning id" in sql:
            return {"id": 7}
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _conn(cur):
    conn = mock.MagicMock()
    conn.cursor.return_value = cur
    return conn


@unittest.skipIf(server is None, "the dashboard server needs psycopg")
class ArchiveBoard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.tmp.name)
        self.runs, self.sandboxes, self.archives = root / "runs", root / "sandboxes", root / "archives"
        (self.runs / "ui-2").mkdir(parents=True)
        (self.runs / "ui-2" / "attempt1_builder.md").write_text("built the boss fight", encoding="utf-8")
        (self.sandboxes / "ui-2").mkdir(parents=True)          # a live sandbox
        (self.sandboxes / "stale").mkdir()                       # debris from a deleted ticket
        self.patches = [mock.patch.object(server.sandbox, "RUNS", self.runs),
                        mock.patch.object(server.sandbox, "SANDBOXES", self.sandboxes),
                        mock.patch.object(server, "ARCHIVES", self.archives),
                        mock.patch.dict(server._run_state, {"sim": False, "live": set()})]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.tmp.cleanup()

    def test_a_running_board_cannot_be_archived(self):
        cur = _Cur()
        server._run_state["live"] = {"UI-2"}
        with self.assertRaisesRegex(ValueError, "builds of UI-2 is in progress"):
            server.archive_board(_conn(cur), {"name": "x"})
        self.assertEqual(cur.calls, [])

    def test_the_board_is_kept_then_cleared(self):
        cur = _Cur()
        with mock.patch.object(server.sandbox, "archive", return_value="archive/board-7/ui-2") as archive:
            result = server.archive_board(_conn(cur), {"name": "  Pokemon   board  "})
        self.assertEqual((result["id"], result["name"]), (7, "Pokemon board"))
        self.assertEqual((result["tickets"], result["events"], result["spend_usd"]), (2, 2, 1.75))
        self.assertEqual(result["states"], {"done": 1, "escalated": 1})
        self.assertEqual(result["epics"], [{"id": "EPIC-1", "title": "Pokemon game"}])
        self.assertEqual(result["first_event"], "2026-09-17T09:00:00")

        sql = [s for s, _ in cur.calls]
        saved = sql.index(next(s for s in sql if s.startswith("insert into board_archives")))
        first_delete = sql.index(next(s for s in sql if s.startswith("delete from")))
        self.assertLess(saved, first_delete)                      # kept before anything is deleted
        self.assertEqual([s.split()[-1] for s in sql if s.startswith("delete from")],
                         list(server.BOARD_TABLES))
        stored = json.loads(next(p for s, p in cur.calls if s.startswith("insert into board_archives"))[2])
        self.assertEqual(stored["tickets"], BOARD["tickets"])

        archive.assert_called_once()
        self.assertEqual(archive.call_args.kwargs["tag"], "archive/board-7/ui-2")
        self.assertEqual(result["sandbox_tags"][0]["tag"], "archive/board-7/ui-2")
        kept = self.archives / "board-7" / "runs" / "ui-2" / "attempt1_builder.md"
        self.assertEqual(kept.read_text(encoding="utf-8"), "built the boss fight")
        self.assertEqual(list(self.runs.iterdir()), [])
        self.assertEqual(list(self.sandboxes.iterdir()), [])
        self.assertEqual(result["problems"], [])

    def test_a_stuck_sandbox_is_reported_not_lost(self):
        cur = _Cur()
        with mock.patch.object(server.sandbox, "archive", side_effect=RuntimeError("worktree locked")):
            result = server.archive_board(_conn(cur), {})
        self.assertTrue(result["name"].startswith("Board "))
        self.assertEqual(result["problems"], ["UI-2: worktree locked"])
        self.assertTrue(any(s.startswith("delete from tickets") for s, _ in cur.calls))

    def test_an_export_is_named_after_the_board(self):
        cur = _Cur()
        row = {"id": 3, "name": "Pokémon / sprint 2", "archived_at": "2026-09-17", "summary": {}, "data": {}}
        cur.fetchone = lambda: row
        name, document = server.archive_export(_conn(cur), "3")
        self.assertEqual(name, "board-3-pokémon---sprint-2.json")
        self.assertEqual(document["name"], "Pokémon / sprint 2")
        with self.assertRaises(ValueError):
            server.archive_export(_conn(cur), "3; drop table tickets")


if __name__ == "__main__":
    unittest.main()
