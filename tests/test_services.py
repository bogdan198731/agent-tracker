"""Host services are explicit, bounded contracts that gate model dispatch."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import sandbox, services
from ui import server


def spec(**overrides):
    value = {
        "id": "database",
        "start": ["docker", "compose", "up", "-d"],
        "check": {"tcp": {"host": "127.0.0.1", "port": 25432}},
        "auto_start": True,
        "startup_timeout": 5,
    }
    value.update(overrides)
    return services.parse([value])[0]


class Contract(unittest.TestCase):
    def test_parses_safe_service_shapes(self):
        database, backend = services.parse([
            {"id": "database", "start": ["docker", "compose", "up", "-d"],
             "check": {"tcp": {"host": "127.0.0.1", "port": 5432}},
             "auto_start": True},
            {"id": "backend", "mode": "process", "start": ["node", "server.js"],
             "check": {"http": "http://localhost:8080/health"}},
        ])
        self.assertEqual(database.start[-2:], ("up", "-d"))
        self.assertEqual(backend.mode, "process")

    def test_refuses_unknown_keys_remote_health_and_shell_strings(self):
        bad = [
            {"id": "db", "start": ["docker"], "check": ["ok"], "previewOrigins": []},
            {"id": "db", "start": ["docker"],
             "check": {"http": "https://example.com/health"}},
            {"id": "db", "start": "docker compose up -d", "check": ["ok"]},
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                services.parse([value])

    def test_failure_classifier_names_the_owner(self):
        self.assertEqual(services.classify_failure("Access is denied"), "host_permission")
        self.assertEqual(services.classify_failure("EADDRINUSE"), "port_conflict")
        self.assertEqual(services.classify_failure("command not found"), "tool_missing")


class HealthAndAdmission(unittest.TestCase):
    def setUp(self):
        services._CACHE.clear()

    def test_command_health_check_is_real_and_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            check = services.parse([{
                "id": "ready", "start": [sys.executable, "-c", "pass"],
                "check": [sys.executable, "-c", "print('ready')"],
            }])[0]
            result = services.status(td, (check,), max_age=0)[0]
        self.assertTrue(result["healthy"])
        self.assertIn("ready", result["detail"])

    def test_auto_start_rechecks_until_ready(self):
        red = {"id": "database", "healthy": False, "code": "service_unavailable",
               "detail": "connection refused", "required": True}
        green = {**red, "healthy": True, "code": None, "detail": "ready"}
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(services, "_health", side_effect=[red, red, green]), \
             mock.patch.object(services, "_start", return_value=None) as start, \
             mock.patch.object(services.time, "sleep"):
            result = services.admit(td, (spec(),))
        start.assert_called_once()
        self.assertTrue(result[0]["healthy"])

    def test_required_service_without_auto_start_blocks_before_worker(self):
        red = {"id": "database", "healthy": False, "code": "service_unavailable",
               "detail": "connection refused", "required": True}
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(services, "_health", return_value=red), \
             mock.patch.object(services, "_start") as start:
            with self.assertRaises(services.ServiceFailure) as raised:
                services.admit(td, (spec(auto_start=False),))
        start.assert_not_called()
        self.assertEqual(raised.exception.code, "service_unavailable")

    def test_failed_managed_start_kills_its_process_tree(self):
        red = {"id": "database", "healthy": False, "code": "service_unavailable",
               "detail": "connection refused", "required": True}
        proc = mock.Mock(pid=1234)
        proc.poll.return_value = None
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(services, "_health", return_value=red), \
             mock.patch.object(services, "_start", return_value=proc), \
             mock.patch.object(services.time, "monotonic", side_effect=[0, 6]), \
             mock.patch.object(services.cancellation, "kill_tree") as kill:
            with self.assertRaises(services.ServiceFailure):
                services.ensure(td, spec(mode="process"))
        kill.assert_called_once_with(proc)

    def test_process_identity_is_persisted(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.object(services, "STATE_ROOT", root / "state"):
                services._save_state(root, {"root": str(root), "services": {"api": {"pid": 42}}})
                self.assertEqual(services._load_state(root)["services"]["api"]["pid"], 42)


class SandboxAdmission(unittest.TestCase):
    def test_typed_service_failure_becomes_non_worker_preflight(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ticket = {"id": "SVC-1", "spec": {"repo": str(root)}, "execution": {},
                      "acceptance": []}
            with mock.patch.object(services, "admit", side_effect=services.ServiceFailure(
                    "host_permission", "database", "Docker pipe denied")):
                with self.assertRaises(sandbox.PreflightFailed) as raised:
                    sandbox.prepare(ticket)
            self.assertEqual(raised.exception.code, "host_permission")
            self.assertIn("database", str(raised.exception))


class EnvironmentApi(unittest.TestCase):
    def connection(self, attached=True):
        cur = mock.MagicMock()
        cur.fetchone.return_value = {"attached": 1} if attached else None
        conn = mock.MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        return conn, cur

    def test_human_start_is_limited_to_a_repo_on_the_board_and_audited(self):
        conn, cur = self.connection()
        ready = [{"id": "database", "healthy": True}]
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(services, "start_all", return_value=ready) as start:
            result = server.start_environment(conn, {"repo": td})
        start.assert_called_once_with(str(Path(td).resolve()))
        self.assertEqual(result["services"], ready)
        events = [call for call in cur.execute.call_args_list if "insert into events" in call.args[0]]
        self.assertEqual(len(events), 2)
        self.assertGreaterEqual(conn.commit.call_count, 2)

    def test_unattached_repo_is_refused_without_starting_anything(self):
        conn, _ = self.connection(attached=False)
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(services, "start_all") as start, \
             self.assertRaisesRegex(ValueError, "not attached"):
            server.start_environment(conn, {"repo": td})
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
