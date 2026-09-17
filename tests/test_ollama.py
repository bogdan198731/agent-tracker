"""Ollama discovery, roster enrollment, and provider routing."""

import io
import json
import os
import unittest
import urllib.error
from unittest import mock

from orchestrator import migrate, ollama_live, runners


class Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def read(self):
        return json.dumps(self.payload).encode()


class Discovery(unittest.TestCase):
    def setUp(self):
        ollama_live._health_cache = None

    def tearDown(self):
        ollama_live._health_cache = None

    def test_discovers_and_prefers_installed_coding_model(self):
        payload = {"models": [{"name": "gemma3:latest"},
                              {"model": "gpt-oss:20b"}]}
        with mock.patch("orchestrator.ollama_live.urllib.request.urlopen",
                        return_value=Response(payload)):
            result = ollama_live.health(force=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["model"], "gpt-oss:20b")
        self.assertEqual(result["base_url"], "http://127.0.0.1:11434/v1")

    def test_configured_missing_model_is_not_eligible(self):
        payload = {"models": [{"name": "gemma3:latest"}]}
        with mock.patch.dict(os.environ,
                             {"AGENT_TRACKER_OLLAMA_MODEL": "missing:latest"}), \
             mock.patch("orchestrator.ollama_live.urllib.request.urlopen",
                        return_value=Response(payload)):
            result = ollama_live.health(force=True)
        self.assertFalse(result["ok"])
        self.assertIn("not installed", result["error"])

    def test_installed_model_that_cannot_load_is_not_healthy(self):
        tags = Response({"models": [{"model": "gpt-oss:20b"}]})
        broken = urllib.error.HTTPError(
            "http://127.0.0.1:11434/api/show", 500, "Internal Server Error", {},
            io.BytesIO(b'{"error": "tensor \\"blk.0.ffn_down_exps.weight\\" size overflow"}'))
        with mock.patch.dict(os.environ, {"AGENT_TRACKER_OLLAMA_MODEL": ""}), \
             mock.patch("orchestrator.ollama_live.urllib.request.urlopen",
                        side_effect=[tags, broken]):
            result = ollama_live.health(force=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["model"], "gpt-oss:20b")
        self.assertIn("cannot be loaded", result["error"])
        self.assertIn("size overflow", result["error"])
        self.assertIn("ollama pull gpt-oss:20b", result["error"])

    def test_roster_prefix_is_removed_on_the_wire(self):
        self.assertEqual(runners.provider_of("ollama/gpt-oss:20b"), "ollama")
        self.assertEqual(runners.provider_model("ollama/gpt-oss:20b"), "gpt-oss:20b")
        self.assertEqual(
            runners.endpoint_base("ollama/gpt-oss:20b"),
            "http://127.0.0.1:11434/v1",
        )
        self.assertEqual(
            runners.provider_key(
                "ollama/gpt-oss:20b",
                {"base": "http://127.0.0.1:11434/v1"}),
            "ollama:127.0.0.1:11434",
        )


class Cursor:
    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def execute(self, sql, params):
        self.calls.append((sql, params))


class Connection:
    def __init__(self):
        self.cur = Cursor()

    def cursor(self):
        return self.cur


class Enrollment(unittest.TestCase):
    def test_migration_enrolls_detected_model_without_overwriting_customization(self):
        conn = Connection()
        info = {"ok": True, "model": "gpt-oss:20b",
                "base_url": "http://127.0.0.1:11434/v1"}
        with mock.patch("orchestrator.ollama_live.health", return_value=info):
            agent = migrate.register_ollama(conn)
        sql, params = conn.cur.calls[0]
        self.assertEqual(agent["model"], "ollama/gpt-oss:20b")
        self.assertIn("on conflict (id) do nothing", sql.lower())
        self.assertEqual(params[:2], ("ollama", "ollama/gpt-oss:20b"))
        self.assertEqual(json.loads(params[2])["base_url"],
                         "http://127.0.0.1:11434/v1")

    def test_migration_skips_an_unavailable_server(self):
        conn = Connection()
        with mock.patch("orchestrator.ollama_live.health",
                        return_value={"ok": False, "error": "offline"}):
            self.assertIsNone(migrate.register_ollama(conn))
        self.assertEqual(conn.cur.calls, [])


if __name__ == "__main__":
    unittest.main()
