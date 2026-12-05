"""Transport rules (api-contract.md §1-2, §5): ordering of checks, strict
bodies, cookies, CSRF/Origin, throttle, capabilities, access settings."""

import http.client
import json
import socket
import ssl
import threading
import unittest

from domain_manager import CAPABILITIES, server
from tests.helpers import HAS_OPENSSL, InstanceCase, PASSWORD, request

SITES = "/api/v1/sites"


class Ordering(InstanceCase):
    def test_401_before_everything_else(self):
        for method, path in (("GET", "/api/v1/auth/me"), ("GET", SITES), ("POST", SITES),
                             ("GET", f"{SITES}/whatever"), ("POST", "/api/v1/schedules/preview"),
                             ("GET", "/api/v1/settings/access"), ("POST", "/api/v1/auth/logout")):
            status, body, _, _ = request(self.app, method, path, raw=b"{bad", origin="https://evil")
            self.assertEqual((status, body["error"]["code"]), (401, "unauthenticated"), (method, path))

    def test_unknown_paths_are_401_until_signed_in_then_404_405(self):
        self.assertEqual(request(self.app, "GET", "/api/v1/nope")[0], 401)
        self.assertEqual(request(self.app, "DELETE", SITES)[0], 401)
        self.assertEqual(request(self.app, "GET", "/api/v1/auth/login")[0], 405)   # login path is public
        self.signed_in()
        self.assertEqual(self.call("GET", "/api/v1/nope")[0], 404)
        status, _, headers, _ = self.call("DELETE", SITES)
        self.assertEqual((status, dict(headers)["Allow"]), (405, "GET, POST"))

    def test_origin_then_csrf_for_state_changes(self):
        self.signed_in()
        body = {"request_id": "origin-test-000001", "hostname": "example.com"}
        for origin in ("https://evil.example", "https://127.0.0.1:9444", None):
            status, answer, _, _ = self.call("POST", SITES, body, origin=origin)
            self.assertEqual((status, answer["error"]["code"]), (403, "origin_refused"), origin)
        status, answer, _, _ = self.call("POST", SITES, body, headers={"sec-fetch-site": "cross-site"})
        self.assertEqual(answer["error"]["code"], "origin_refused")
        for csrf in (None, "wrong"):
            status, answer, _, _ = self.call("POST", SITES, body, csrf=csrf)
            self.assertEqual((status, answer["error"]["code"]), (403, "csrf_failed"))
        self.assertEqual(self.call("POST", SITES, body, headers={"sec-fetch-site": "same-origin"})[0], 201)


class Bodies(InstanceCase):
    def setUp(self):
        super().setUp()
        self.signed_in()

    def test_strict_json(self):
        cases = [
            (b'{"request_id":"dup-key-request-01","hostname":"a.com","hostname":"b.com"}', 400),
            (b'{"request_id":"nan-request-000001","hostname":"a.com","x":NaN}', 400),
            (b'[]', 400), (b'not json', 400), (b'\xff\xfe', 400),
            (b'{"request_id":"unknown-key-00001","hostname":"a.com","extra":1}', 400),
            (b'{"hostname":"a.com"}', 400),
            (b'{"request_id":"short","hostname":"a.com"}', 400),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.call("POST", SITES, raw=raw)[0], expected)
        self.assertEqual(self.call("POST", SITES, raw=b"{}", content_type="text/plain")[0], 415)
        self.assertEqual(self.call("POST", SITES, raw=b" " * 70000)[0], 413)

    def test_expected_revision_strict_integer(self):
        site = self.create()
        for value in (True, 1.0, "1", 0, -1, None):
            status, body, _, _ = self.call("POST", f"{SITES}/{site['site_id']}/stop",
                                           {"request_id": "strict-rev-000001", "expected_revision": value})
            self.assertEqual((status, body["error"]["code"]), (400, "invalid_request"), value)

    def test_preview_bounded_and_structured(self):
        ok = self.call("POST", "/api/v1/schedules/preview", {"timezone": "UTC", "schedule": "0 0 29 2 *",
                                                             "count": 2})[1]
        self.assertEqual(len(ok["next_runs"]), 2)
        self.assertFalse(ok["no_run_within_window"])
        for body, field in (({"timezone": "UTC", "schedule": "0 0 30 2 *"}, "schedule"),
                            ({"timezone": "Atlantis/Main", "schedule": "* * * * *"}, "timezone")):
            status, answer, _, _ = self.call("POST", "/api/v1/schedules/preview", body)
            self.assertEqual((status, list(answer["error"]["fields"])), (422, [field]))
        for count in (0, 11, True, "3"):
            self.assertEqual(self.call("POST", "/api/v1/schedules/preview",
                                       {"timezone": "UTC", "schedule": "* * * * *", "count": count})[0], 400)


class Sessions(InstanceCase):
    def test_login_cookie_flags_me_capabilities_logout(self):
        status, body, headers, _ = request(self.app, "POST", "/api/v1/auth/login",
                                           {"username": "admin", "password": PASSWORD})
        cookie_header = dict(headers)["Set-Cookie"]
        for flag in ("__Host-dm_session=", "Path=/", "Secure", "HttpOnly", "SameSite=Strict"):
            self.assertIn(flag, cookie_header)
        self.assertNotIn("Domain=", cookie_header)
        self.cookie, self.csrf = cookie_header.split(";")[0].split("=", 1)[1], body["csrf_token"]
        me = self.call("GET", "/api/v1/auth/me")[1]
        self.assertEqual(me["capabilities"], {"monitoring_active": False, "delivery": False,
                                              "hostname_activation": False, "purge": False})
        self.assertEqual(me["capabilities"], CAPABILITIES)
        status, _, headers, _ = self.call("POST", "/api/v1/auth/logout", {})
        self.assertEqual(status, 204)
        self.assertIn("Max-Age=0", dict(headers)["Set-Cookie"])
        self.assertEqual(self.call("GET", "/api/v1/auth/me")[0], 401)

    def test_login_failures_and_throttle(self):
        status, body, _, _ = request(self.app, "POST", "/api/v1/auth/login",
                                     {"username": "admin", "password": "nope"}, origin="https://evil")
        self.assertEqual((status, body["error"]["code"]), (403, "origin_refused"))
        for _ in range(5):
            status, body, _, _ = request(self.app, "POST", "/api/v1/auth/login",
                                         {"username": "admin", "password": "wrong password!!"})
            self.assertEqual(body["error"]["code"], "invalid_credentials")
        status, body, headers, _ = request(self.app, "POST", "/api/v1/auth/login",
                                           {"username": "admin", "password": PASSWORD})
        self.assertEqual((status, body["error"]["code"]), (429, "too_many_attempts"))
        self.assertGreater(int(dict(headers)["Retry-After"]), 0)
        status, body, _, _ = request(self.app, "POST", "/api/v1/auth/login",
                                     {"username": "nobody", "password": PASSWORD},
                                     headers={})
        self.assertEqual(status, 429)   # same client address is throttled too


@unittest.skipUnless(HAS_OPENSSL, "openssl command not installed")
class TlsServer(InstanceCase):
    """A real HTTPS server on loopback with a generated certificate."""
    with_tls = True

    def setUp(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        from tests.helpers import Instance
        from domain_manager import api
        self.inst = Instance(with_tls=True, port=self.port)
        self.app = api.App(self.inst.db, self.inst.config)
        conf = self.inst.config
        self.server = server.Server(("127.0.0.1", self.port), self.app,
                                    server.tls_context(conf["tls"]["cert"], conf["tls"]["key"]),
                                    frontend=self.inst.dir / "no-frontend")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.ctx = ssl.create_default_context(cafile=conf["tls"]["cert"])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.inst.close()

    def http(self, method, path, body=None, headers=None):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ctx, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, dict(response.getheaders()), data

    def test_certificate_ip_san_verifies(self):
        status, headers, _ = self.http("GET", "/api/v1/auth/me")
        self.assertEqual(status, 401)
        for name, value in (("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                            ("X-Frame-Options", "DENY")):
            self.assertEqual(headers[name], value)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])

    def test_host_must_match_origin(self):
        status, _, data = self.http("GET", "/api/v1/auth/me", headers={"Host": f"localhost:{self.port}"})
        self.assertEqual((status, json.loads(data)["error"]["code"]), (400, "bad_host"))

    def test_login_and_create_over_tls_and_static_absent(self):
        origin = self.inst.config["origin"]
        status, headers, data = self.http("POST", "/api/v1/auth/login",
                                          json.dumps({"username": "admin", "password": PASSWORD}),
                                          {"Content-Type": "application/json", "Origin": origin})
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";")[0]
        csrf = json.loads(data)["csrf_token"]
        status, _, data = self.http("POST", SITES, json.dumps({"request_id": "tls-create-000001",
                                                               "hostname": "example.com"}),
                                    {"Content-Type": "application/json", "Origin": origin,
                                     "Cookie": cookie, "X-CSRF-Token": csrf})
        self.assertEqual(status, 201, data)
        access = json.loads(self.http("GET", "/api/v1/settings/access", headers={"Cookie": cookie})[2])
        self.assertEqual(access["tls"]["subject_alt_names"], ["IP:127.0.0.1"])
        self.assertEqual(access["capabilities"]["monitoring_active"], False)
        self.assertRegex(access["tls"]["sha256_fingerprint"], r"^([0-9A-F]{2}:){31}[0-9A-F]{2}$")
        status, _, data = self.http("GET", "/")
        self.assertEqual((status, data), (404, b"The browser UI is not installed.\n"))
        status, _, _ = self.http("GET", "/../config.json")
        self.assertEqual(status, 404)

    def test_oversized_and_chunked_bodies_refused_before_reading(self):
        origin = self.inst.config["origin"]
        status, _, data = self.http("POST", "/api/v1/auth/login", b"x" * 10,
                                    {"Content-Length": "999999", "Content-Type": "application/json",
                                     "Origin": origin})
        self.assertEqual(status, 413)
        # Origin is checked from headers before framing (api-contract.md §1).
        status, _, data = self.http("POST", "/api/v1/auth/login", b"x" * 10,
                                    {"Content-Length": "999999", "Content-Type": "application/json"})
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
