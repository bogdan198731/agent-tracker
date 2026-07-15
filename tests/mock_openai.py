"""A stdlib mock of an OpenAI-compatible /chat/completions endpoint.

It is a deterministic stand-in for a real model: it inspects the conversation
and drives the function-calling protocol our runner speaks — write the fix, run
the tests, then finish — so the OpenAI-compatible runner can be exercised
end-to-end with no API key. The 'reviewer' branch (detected by the review-gate
prompt) just approves; the 'planner' branch returns a canned decomposition.

For concurrency tests: `fixes` selects a per-ticket fix by matching a substring
of the conversation, `delay` makes each builder call take real time, and `peak`
records the maximum number of builder requests being served simultaneously —
direct proof that two agents were running at once.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n) or b"{}")
        messages = req.get("messages", [])
        blob = " ".join(m.get("content") or "" for m in messages
                        if isinstance(m.get("content"), str)).lower()

        if "clarifying questions" in blob:             # planner interview: ask two
            out = self._final(json.dumps([
                {"q": "What language should the implementation use?",
                 "why": "decides the toolchain and test runner",
                 "suggest": "Python 3, stdlib only"},
                {"q": "Does it need persistent storage?",
                 "why": "adds a storage ticket and a schema decision",
                 "suggest": "no database, in-memory"}]))
        elif "decompose the epic" in blob:             # planner: return a JSON plan
            out = self._final(json.dumps([
                {"title": "add module", "goal": "implement add(a,b) in addmod.py",
                 "files": ["addmod.py"], "difficulty": "easy", "blocked_by": []},
                {"title": "sub module", "goal": "implement sub(a,b) in submod.py",
                 "files": ["submod.py"], "difficulty": "easy", "blocked_by": []},
                {"title": "cli", "goal": "cli.py imports add and sub",
                 "files": ["cli.py"], "difficulty": "medium",
                 "blocked_by": ["add module", "sub module"]}]))
        elif "review gate" in blob:                    # reviewer: approve
            out = self._final("Logic matches the goal within its constraints.\nVERDICT: approve")
        else:                                          # builder: write → test → done
            out = self._builder(messages, blob)

        body = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _builder(self, messages, blob):
        srv = self.server
        with srv.lock:                                 # track concurrent builder service
            srv.active += 1
            srv.peak = max(srv.peak, srv.active)
        try:
            if srv.delay:
                time.sleep(srv.delay)
            fix = next((f for f in srv.fixes if f["match"] in blob), srv.fix)
            called = {tc["function"]["name"] for m in messages if m.get("role") == "assistant"
                      for tc in (m.get("tool_calls") or [])}
            if "write_file" not in called:
                return self._call("write_file", {"path": fix["path"], "content": fix["content"]})
            if "run_tests" not in called:
                return self._call("run_tests", {})
            return self._final("Implemented the function; the test suite passes.")
        finally:
            with srv.lock:
                srv.active -= 1

    def _call(self, name, args):
        return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_" + name, "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}]}}],
            "usage": {"total_tokens": 120}}

    def _final(self, text):
        return {"choices": [{"message": {"role": "assistant", "content": text}}],
                "usage": {"total_tokens": 40}}


class MockOpenAI:
    """Context manager yielding the base URL of a running mock endpoint."""

    def __init__(self, fix: dict | None = None, fixes: list[dict] | None = None,
                 delay: float = 0.0):
        self.fix = fix or {}
        self.fixes = fixes or []      # [{match, path, content}] — picked by substring of the convo
        self.delay = delay            # seconds per builder call, to make overlap observable

    def __enter__(self) -> str:
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.srv.fix, self.srv.fixes, self.srv.delay = self.fix, self.fixes, self.delay
        self.srv.lock, self.srv.active, self.srv.peak = threading.Lock(), 0, 0
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.srv.server_address[1]}/v1"

    def __exit__(self, *args):
        self.srv.shutdown()
        self.srv.server_close()

    @property
    def peak(self) -> int:
        """Max builder requests served at once — >= 2 proves concurrent builds."""
        return self.srv.peak
