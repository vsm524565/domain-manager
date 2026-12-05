"""Hostname normalization/policy, origins, passwords, sessions, throttle."""

import unittest

from domain_manager import auth, hostnames, store
from tests.helpers import PASSWORD, Instance


class Hostnames(unittest.TestCase):
    def test_normalization(self):
        for given, expected in (("Example.COM", "example.com"), ("example.com.", "example.com"),
                                (" www.example.co.uk ", "www.example.co.uk"),
                                ("bücher.example", "xn--bcher-kva.example"),
                                ("a-b.example.com", "a-b.example.com")):
            with self.subTest(given=given):
                self.assertEqual(hostnames.normalize(given), (expected, None))

    def test_refused(self):
        for bad in ("", "com", "-a.com", "a-.com", "a_b.com", "a..com", "192.0.2.1", "[2001:db8::1]",
                    "::1", "example.123", "localhost", "x.localhost", "printer.local", "db.internal",
                    "a.test", "a.invalid", "x.onion", "nas.home.arpa", "a b.com", "a" * 64 + ".com",
                    ("a" * 60 + ".") * 5 + "com", None, 5):
            with self.subTest(bad=bad):
                name, problem = hostnames.normalize(bad)
                self.assertIsNone(name)
                self.assertTrue(problem)

    def test_origin_ipv4_ipv6(self):
        self.assertEqual(hostnames.origin_host("192.0.2.10", 9443),
                         ("https://192.0.2.10:9443", "192.0.2.10:9443"))
        self.assertEqual(hostnames.origin_host("2001:DB8::1", 9443),
                         ("https://[2001:db8::1]:9443", "[2001:db8::1]:9443"))
        self.assertEqual(hostnames.origin_host("192.0.2.10", 443), ("https://192.0.2.10", "192.0.2.10"))


class Passwords(unittest.TestCase):
    def test_hash_verify_and_salt(self):
        one, two = auth.hash_password(PASSWORD), auth.hash_password(PASSWORD)
        self.assertNotEqual(one, two)
        self.assertTrue(one.startswith("scrypt$32768$8$1$"))
        self.assertNotIn(PASSWORD, one)
        self.assertTrue(auth.verify_password(PASSWORD, one))
        self.assertFalse(auth.verify_password(PASSWORD + "x", one))
        self.assertFalse(auth.verify_password(PASSWORD, "garbage"))

    def test_policy(self):
        for bad in ("short", " leading-space-pw", "x" * 1025, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                auth.check_new_password(bad)
        for bad in ("", "Admin", "-x", ".x", "a" * 33, "a b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                auth.check_username(bad)


class Sessions(unittest.TestCase):
    def setUp(self):
        self.inst = Instance()
        self.db = self.inst.db

    def tearDown(self):
        self.inst.close()

    def test_authenticate(self):
        self.assertEqual(auth.authenticate(self.db, "admin", PASSWORD), "admin")
        self.assertIsNone(auth.authenticate(self.db, "admin", "wrong password!!"))
        self.assertIsNone(auth.authenticate(self.db, "nobody", PASSWORD))
        self.assertIsNone(auth.authenticate(self.db, None, PASSWORD))

    def test_session_lifecycle_and_storage(self):
        token, csrf = auth.create_session(self.db, "admin", now=1000.0)
        stored = self.db.read().execute("SELECT token_hash FROM sessions").fetchone()[0]
        self.assertNotEqual(stored, token)
        self.assertEqual(auth.get_session(self.db, token, now=1000.0 + 60)["csrf_token"], csrf)
        self.assertIsNone(auth.get_session(self.db, "not-a-token", now=1100.0))
        self.assertIsNone(auth.get_session(self.db, token, now=1060.0 + auth.IDLE_SECONDS + 1))

    def test_absolute_expiry_despite_activity(self):
        token, _ = auth.create_session(self.db, "admin", now=0.0)
        t = 0.0
        while t < auth.ABSOLUTE_SECONDS - 600:
            t += 600
            self.assertIsNotNone(auth.get_session(self.db, token, now=t))
        self.assertIsNone(auth.get_session(self.db, token, now=auth.ABSOLUTE_SECONDS + 1))

    def test_password_change_revokes_sessions_and_audits(self):
        token, _ = auth.create_session(self.db, "admin")
        auth.set_password(self.db, "admin", "another long password")
        self.assertIsNone(auth.get_session(self.db, token))
        ops = [r[0] for r in self.db.read().execute("SELECT op FROM audit ORDER BY event_id")]
        self.assertEqual(ops, ["user.create", "user.password"])
        audit_text = " ".join(r[0] for r in self.db.read().execute("SELECT summary FROM audit"))
        self.assertNotIn("another long password", audit_text)

    def test_duplicate_create_and_missing_update(self):
        with self.assertRaises(ValueError):
            auth.set_password(self.db, "admin", PASSWORD, create=True)
        with self.assertRaises(ValueError):
            auth.set_password(self.db, "ghost", PASSWORD)

    def test_csrf_compare(self):
        self.assertTrue(auth.csrf_matches({"csrf_token": "abc"}, "abc"))
        self.assertFalse(auth.csrf_matches({"csrf_token": "abc"}, "abd"))
        self.assertFalse(auth.csrf_matches({"csrf_token": "abc"}, None))


class ThrottleTests(unittest.TestCase):
    def test_limit_window_and_success_reset(self):
        clock = [0.0]
        throttle = auth.Throttle(clock=lambda: clock[0])
        for _ in range(auth.Throttle.LIMIT):
            self.assertEqual(throttle.retry_after("ip:a", "user:x"), 0)
            throttle.failure("ip:a", "user:x")
        self.assertGreater(throttle.retry_after("ip:a"), 0)
        self.assertGreater(throttle.retry_after("ip:other", "user:x"), 0)
        clock[0] += auth.Throttle.WINDOW + 1
        self.assertEqual(throttle.retry_after("ip:a", "user:x"), 0)
        throttle.failure("ip:a")
        throttle.success("ip:a")
        self.assertEqual(throttle.failures.get("ip:a"), None)


class StoreTests(unittest.TestCase):
    def test_refuses_existing_file_and_wrong_schema(self):
        inst = Instance()
        try:
            with self.assertRaises(FileExistsError):
                store.create(inst.dir / store.DB_NAME)
            with inst.db.write() as tx:
                tx.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
            with self.assertRaises(RuntimeError):
                store.open_existing(inst.dir / store.DB_NAME)
        finally:
            inst.close()

    def test_write_rolls_back_on_error(self):
        inst = Instance()
        try:
            with self.assertRaises(KeyError), inst.db.write() as tx:
                tx.execute("INSERT INTO meta VALUES ('x', 'y')")
                raise KeyError("boom")
            self.assertIsNone(inst.db.read().execute("SELECT * FROM meta WHERE key = 'x'").fetchone())
        finally:
            inst.close()


if __name__ == "__main__":
    unittest.main()
