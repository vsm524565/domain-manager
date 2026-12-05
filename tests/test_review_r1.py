"""Regressions for Codex security review R1 (throttle bounds, framing, check
order, absolute deadline, SQLite busy, DST fold order, non-finite numbers)."""

import datetime as dt
import json
import socket
import sqlite3
import ssl
import threading
import time
import unittest
from unittest import mock

from domain_manager import api, auth, jsonbody, schedules, server
from tests.helpers import HAS_OPENSSL, Instance, PASSWORD

UTC = dt.timezone.utc


class ThrottleBounds(unittest.TestCase):
    def make(self, cap=3):
        clock = [0.0]
        return auth.Throttle(clock=lambda: clock[0], max_keys=cap), clock

    def block(self, throttle, key):
        for _ in range(auth.Throttle.LIMIT):
            throttle.failure(key)

    def test_retry_after_never_inserts(self):
        throttle, _ = self.make(cap=3)
        for n in range(12):
            throttle.retry_after("ip:fixed", f"user:u{n}")
        self.assertEqual(throttle.size(), 0)

    def test_unique_usernames_under_a_blocked_address_stay_blocked_and_bounded(self):
        throttle, _ = self.make(cap=3)
        self.block(throttle, "ip:attacker")
        for n in range(50):
            self.assertGreater(throttle.retry_after("ip:attacker", f"user:u{n}"), 0)
        self.assertLessEqual(throttle.size(), 3)

    def test_live_keys_beyond_cap_evict_unblocked_never_blocked(self):
        throttle, clock = self.make(cap=3)
        self.block(throttle, "ip:blocked")
        for n in range(20):
            clock[0] += 1
            throttle.failure(f"user:u{n}")
            self.assertLessEqual(throttle.size(), 3)
        self.assertGreater(throttle.retry_after("ip:blocked"), 0)

    def test_saturated_by_blocked_keys_fails_closed_then_recovers(self):
        throttle, clock = self.make(cap=2)
        self.block(throttle, "ip:a")
        self.block(throttle, "ip:b")
        throttle.failure("ip:c")                       # cannot be tracked
        self.assertEqual(throttle.size(), 2)
        self.assertGreater(throttle.retry_after("ip:new", "user:new"), 0)
        clock[0] += auth.Throttle.WINDOW + 1
        self.assertEqual(throttle.retry_after("ip:new", "user:new"), 0)
        self.assertEqual(throttle.retry_after("ip:a"), 0)

    def test_per_key_history_is_capped(self):
        throttle, _ = self.make()
        for _ in range(100):
            throttle.failure("ip:x")
        self.assertEqual(len(throttle.failures["ip:x"]), auth.Throttle.LIMIT)


class FoldOrdering(unittest.TestCase):
    def test_new_york_fold_first_three(self):
        _, got = schedules.preview("* 1 * * *", "America/New_York", 3,
                                   after=dt.datetime(2026, 11, 1, 4, 59, tzinfo=UTC))
        self.assertEqual(got, ["2026-11-01T01:00:00-04:00", "2026-11-01T01:01:00-04:00",
                               "2026-11-01T01:02:00-04:00"])

    def test_fold_second_pass_follows_first_pass_completely(self):
        _, got = schedules.preview("0,59 1 * * *", "America/New_York", 5,
                                   after=dt.datetime(2026, 11, 1, 4, 0, tzinfo=UTC))
        self.assertEqual(got, ["2026-11-01T01:00:00-04:00", "2026-11-01T01:59:00-04:00",
                               "2026-11-01T01:00:00-05:00", "2026-11-01T01:59:00-05:00",
                               "2026-11-02T01:00:00-05:00"])

    def test_cutoff_inside_the_repeated_hour(self):
        # After 01:30 EDT (05:30Z): the rest of the first pass, then the second pass.
        _, got = schedules.preview("*/30 1 * * *", "America/New_York", 3,
                                   after=dt.datetime(2026, 11, 1, 5, 30, tzinfo=UTC))
        self.assertEqual(got, ["2026-11-01T01:00:00-05:00", "2026-11-01T01:30:00-05:00",
                               "2026-11-02T01:00:00-05:00"])

    def test_chronological_over_many_days(self):
        _, got = schedules.preview("*/7 0-3 * * *", "America/New_York", 60,
                                   after=dt.datetime(2026, 10, 31, 3, 0, tzinfo=UTC))
        instants = [dt.datetime.fromisoformat(g) for g in got]
        self.assertTrue(all(a < b for a, b in zip(instants, instants[1:])))
        self.assertEqual(len(set(instants)), 60)


class FiniteNumbers(unittest.TestCase):
    def test_overflowing_floats_refused_anywhere(self):
        for raw in (b'{"x":1e400}', b'{"x":-1e400}', b'{"a":{"b":[1,2e999]}}', b'{"x":NaN}',
                    b'{"x":Infinity}'):
            with self.subTest(raw=raw), self.assertRaises(jsonbody.BodyError):
                jsonbody.parse(raw, "application/json")
        self.assertEqual(jsonbody.parse(b'{"x":1.5e3}', "application/json"), {"x": 1500.0})


class Busy(unittest.TestCase):
    def test_sqlite_busy_maps_to_503(self):
        def locked():
            raise sqlite3.OperationalError("database is locked")
        status, body, headers = api.App.respond(locked)
        self.assertEqual((status, json.loads(body)["error"]["code"]), (503, "busy"))
        self.assertIn(("Retry-After", "1"), headers)

    def test_other_operational_errors_propagate(self):
        def broken():
            raise sqlite3.OperationalError("no such table: x")
        with self.assertRaises(sqlite3.OperationalError):
            api.App.respond(broken)


@unittest.skipUnless(HAS_OPENSSL, "openssl command not installed")
class RawFraming(unittest.TestCase):
    """Raw TLS sockets against a real server: framing, order, deadline."""

    def setUp(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()
        self.inst = Instance(with_tls=True, port=self.port)
        self.app = api.App(self.inst.db, self.inst.config)
        conf = self.inst.config
        self.server = server.Server(("127.0.0.1", self.port), self.app,
                                    server.tls_context(conf["tls"]["cert"], conf["tls"]["key"]),
                                    frontend=self.inst.dir / "none")
        self.server.deadline = 1.5
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.ctx = ssl.create_default_context(cafile=conf["tls"]["cert"])
        self.host = conf["host"]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.inst.close()

    def connect(self):
        raw = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        return self.ctx.wrap_socket(raw, server_hostname="127.0.0.1")

    def exchange(self, head, body=b"", read_timeout=10):
        sock = self.connect()
        sock.settimeout(read_timeout)
        sock.sendall(head + body)
        data = b""
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        except (socket.timeout, ssl.SSLError, ConnectionError):
            pass
        sock.close()
        status = int(data.split(b" ", 2)[1]) if data.startswith(b"HTTP/") else None
        return status, data

    def login_head(self, extra=b""):
        return (b"POST /api/v1/auth/login HTTP/1.1\r\nHost: " + self.host.encode() +
                b"\r\nOrigin: " + self.inst.config["origin"].encode() +
                b"\r\nContent-Type: application/json\r\n" + extra + b"\r\n")

    def test_malformed_content_length_answered_not_crashed(self):
        for header in (b"Content-Length: \xc2\xb2\r\n", b"Content-Length: " + b"9" * 5000 + b"\r\n",
                       b"Content-Length: 1\r\nContent-Length: 1\r\n", b"Content-Length: -1\r\n",
                       b"Content-Length: 0x10\r\n", b"Transfer-Encoding: chunked\r\n",
                       b"Content-Length: 99999999\r\n"):
            with self.subTest(header=header[:40]):
                status, _ = self.exchange(self.login_head(header))
                self.assertIn(status, (400, 413))
        status, _ = self.exchange(b"GET /api/v1/auth/me HTTP/1.1\r\nHost: " + self.host.encode() + b"\r\n\r\n")
        self.assertEqual(status, 401)          # the server is still serving

    def test_unauthenticated_body_is_never_read(self):
        head = (b"POST /api/v1/sites HTTP/1.1\r\nHost: " + self.host.encode() +
                b"\r\nContent-Type: application/json\r\nContent-Length: 60000\r\n\r\n")
        started = time.monotonic()
        status, data = self.exchange(head)          # body never sent
        self.assertEqual(status, 401)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertIn(b"unauthenticated", data)

    def test_slow_drip_is_cut_at_the_absolute_deadline_and_slot_freed(self):
        # Drip one byte every 0.2 s (each read is well inside the 15 s per-read
        # timeout) for twice the 1.5 s absolute deadline. A server without the
        # deadline would still be waiting: the final read would time out with
        # no answer. With it, the connection is already closed, unanswered.
        sock = self.connect()
        started = time.monotonic()
        request = self.login_head(b"Content-Length: 40\r\n") + b'{"username":"admin","password":"x"}'
        try:
            for byte in request:
                if time.monotonic() - started > 2 * self.server.deadline:
                    break
                sock.send(bytes([byte]))
                time.sleep(0.2)
        except (ssl.SSLError, OSError):
            pass
        sock.settimeout(2)
        try:
            data, outcome = sock.recv(65536), "closed"
        except socket.timeout:
            data, outcome = b"", "still open"
        except (ssl.SSLError, OSError):
            data, outcome = b"", "closed"
        sock.close()
        self.assertEqual(outcome, "closed")
        self.assertFalse(data.startswith(b"HTTP/"), data[:60])
        deadline = time.monotonic() + 3
        while self.server.slots._value != server.MAX_CONNECTIONS and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.server.slots._value, server.MAX_CONNECTIONS)
        status, _ = self.exchange(b"GET /api/v1/auth/me HTTP/1.1\r\nHost: " + self.host.encode() + b"\r\n\r\n")
        self.assertEqual(status, 401)

    def test_slow_tls_handshake_is_cut_at_the_deadline(self):
        # A raw TCP client that sends half a ClientHello and stalls: no TLS
        # session ever completes, so only the absolute deadline can free it.
        raw = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        raw.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03")
        raw.settimeout(2 * self.server.deadline + 2)
        started = time.monotonic()
        try:
            outcome = "closed" if raw.recv(1024) == b"" else "answered"
        except socket.timeout:
            outcome = "still open"
        except OSError:
            outcome = "closed"
        raw.close()
        self.assertEqual(outcome, "closed")
        self.assertLess(time.monotonic() - started, 2 * self.server.deadline + 1)

    def test_thread_sqlite_connection_closed_after_each_connection(self):
        with mock.patch.object(self.inst.db, "close", wraps=self.inst.db.close) as closed:
            body = json.dumps({"username": "admin", "password": PASSWORD}).encode()
            status, _ = self.exchange(self.login_head(b"Content-Length: %d\r\n" % len(body)), body)
            self.assertEqual(status, 200)
            deadline = time.monotonic() + 3
            while not closed.called and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(closed.called)


if __name__ == "__main__":
    unittest.main()
