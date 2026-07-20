"""The dashboard only obeys itself: cross-site browser requests are refused.

The server binds to loopback, but a hostile page in the operator's browser can
still fire cross-site POSTs at localhost (/api/build spends real money), and
DNS rebinding can point a remote origin's requests at 127.0.0.1. The guard:
Host must be loopback on every request; a present Origin/Referer on a POST
must be loopback too; header-free clients (curl, scripts) are untouched."""

import unittest
from unittest import mock

from ui import server


class RequestBlocked(unittest.TestCase):
    def test_cross_site_post_is_refused(self):
        blocked = server.request_blocked(
            {"Host": "localhost:8000", "Origin": "https://evil.example"}, "POST")
        self.assertIn("evil.example", blocked)

    def test_referer_is_checked_when_origin_is_absent(self):
        blocked = server.request_blocked(
            {"Host": "localhost:8000", "Referer": "https://evil.example/attack.html"},
            "POST")
        self.assertIn("evil.example", blocked)

    def test_dns_rebinding_is_refused_even_on_get(self):
        blocked = server.request_blocked({"Host": "evil.example:8000"}, "GET")
        self.assertIn("evil.example", blocked)

    def test_the_dashboard_itself_is_allowed(self):
        for origin in ("http://localhost:8000", "http://127.0.0.1:8000",
                       "http://[::1]:8000"):
            self.assertIsNone(server.request_blocked(
                {"Host": "localhost:8000", "Origin": origin}, "POST"), origin)

    def test_header_free_clients_are_untouched(self):
        self.assertIsNone(server.request_blocked({}, "POST"))
        self.assertIsNone(server.request_blocked({}, "GET"))

    def test_cross_site_origin_on_get_reads_nothing_extra(self):
        # GETs are same-origin readable only via rebinding, which Host catches;
        # a plain cross-origin GET (e.g. an <img> probe) stays allowed but the
        # browser cannot read the response without CORS headers, which we never
        # send. The POST rule is what guards the side effects.
        self.assertIsNone(server.request_blocked(
            {"Host": "localhost:8000", "Origin": "https://evil.example"}, "GET"))


class HandlerIntegration(unittest.TestCase):
    def test_cross_site_post_never_reaches_the_database(self):
        handler = object.__new__(server.Handler)
        handler.path = "/api/build?id=T-1"
        handler.headers = {"Host": "localhost:8000", "Origin": "https://evil.example"}
        handler._json = mock.Mock()
        with mock.patch.object(server.psycopg, "connect") as connect:
            handler.do_POST()
        connect.assert_not_called()
        (payload,), kwargs = handler._json.call_args
        self.assertFalse(payload["ok"])
        self.assertEqual(kwargs["status"], 403)

    def test_rebound_get_serves_nothing(self):
        handler = object.__new__(server.Handler)
        handler.path = "/"
        handler.headers = {"Host": "evil.example:8000"}
        handler._send = mock.Mock()
        handler.do_GET()
        status = handler._send.call_args.args[0]
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
