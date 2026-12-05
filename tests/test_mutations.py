"""Mutation contract (api-contract.md §3): replay before existence/revision,
exact bodies, reuse, stale revisions, no-ops, stop/restore with history."""

import json
import threading

from domain_manager import api, auth, schedules
from tests.helpers import InstanceCase, PASSWORD, request

SITES = "/api/v1/sites"


class Mutations(InstanceCase):
    def setUp(self):
        super().setUp()
        self.signed_in()

    def audit_count(self):
        return self.inst.db.read().execute("SELECT COUNT(*) FROM audit WHERE site_id IS NOT NULL").fetchone()[0]

    def test_create_defaults_identity_and_normalization(self):
        site = self.create("WWW.Example.COM.")
        self.assertEqual(site["hostname"], "www.example.com")
        self.assertEqual((site["state"], site["revision"], site["timezone"]), ("active", 1, "UTC"))
        self.assertEqual(site["checks"], schedules.defaults())
        self.assertRegex(site["site_id"], r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        status, body, _, _ = self.call("GET", f"{SITES}/{site['site_id']}")
        self.assertEqual((status, body["site"]), (200, site))

    def test_exact_replay_returns_identical_bytes(self):
        raw = json.dumps({"request_id": "replay-create-0001", "hostname": "example.com"}).encode()
        first = self.call("POST", SITES, raw=raw)
        second = self.call("POST", SITES, raw=raw)
        self.assertEqual(first[0], 201)
        self.assertEqual(second[3], first[3])
        self.assertEqual(second[0], 201)
        self.assertIn(("Idempotent-Replay", "true"), second[2])
        self.assertEqual(self.inst.db.read().execute("SELECT COUNT(*) FROM sites").fetchone()[0], 1)

    def test_reuse_is_bound_to_body_op_site_and_actor(self):
        site = self.create(request_id="bound-request-00001")
        # Same ID, other body (even key order/whitespace is another digest).
        raw = b'{"hostname": "example.com", "request_id": "bound-request-00001"}'
        self.assertEqual(self.call("POST", SITES, raw=raw)[1]["error"]["code"], "request_reused")
        # Same ID, other operation.
        status, body, _, _ = self.call("POST", f"{SITES}/{site['site_id']}/stop",
                                       {"request_id": "bound-request-00001", "expected_revision": 1})
        self.assertEqual((status, body["error"]["code"]), (409, "request_reused"))
        # Same ID and bytes, other actor.
        auth.set_password(self.inst.db, "second", PASSWORD, create=True)
        other = request(self.app, "POST", "/api/v1/auth/login", {"username": "second", "password": PASSWORD})
        cookie = dict(other[2])["Set-Cookie"].split(";")[0].split("=", 1)[1]
        status, body, _, _ = request(self.app, "POST", SITES,
                                     {"request_id": "bound-request-00001", "hostname": "example.com"},
                                     cookie=cookie, csrf=other[1]["csrf_token"])
        self.assertEqual((status, body["error"]["code"]), (409, "request_reused"))

    def test_replay_is_checked_before_existence_and_revision(self):
        site = self.create()
        stop = {"request_id": "stop-request-000001", "expected_revision": 1, "reason": "maintenance"}
        first = self.call("POST", f"{SITES}/{site['site_id']}/stop", stop)
        self.assertEqual(first[0], 200)
        # The site is now stopped at revision 2: a fresh evaluation would be
        # 409 stale_revision/already_stopped. The retry is answered from the store.
        again = self.call("POST", f"{SITES}/{site['site_id']}/stop", stop)
        self.assertEqual((again[0], again[3]), (200, first[3]))
        # A new ID with the same stale body is evaluated: stale.
        fresh = self.call("POST", f"{SITES}/{site['site_id']}/stop", {**stop, "request_id": "stop-request-000002"})
        self.assertEqual((fresh[0], fresh[1]["error"]["code"], fresh[1]["error"]["current_revision"]),
                         (409, "stale_revision", 2))

    def test_states_and_unknown_sites(self):
        site = self.create()
        sid = site["site_id"]
        status, body, _, _ = self.call("POST", f"{SITES}/{sid}/restore",
                                       {"request_id": "restore-active-0001", "expected_revision": 1})
        self.assertEqual((status, body["error"]["code"]), (409, "not_stopped"))
        self.call("POST", f"{SITES}/{sid}/stop", {"request_id": "stop-request-000003", "expected_revision": 1})
        status, body, _, _ = self.call("POST", f"{SITES}/{sid}/stop",
                                       {"request_id": "stop-request-000004", "expected_revision": 2})
        self.assertEqual((status, body["error"]["code"]), (409, "already_stopped"))
        for bad in ("00000000-0000-4000-8000-000000000000", "not-a-uuid", sid.upper()):
            status, body, _, _ = self.call("POST", f"{SITES}/{bad}/stop",
                                           {"request_id": "stop-request-000005", "expected_revision": 1})
            self.assertEqual((status, body["error"]["code"]), (404, "site_not_found"))

    def test_hostname_exists_including_stopped(self):
        site = self.create()
        self.call("POST", f"{SITES}/{site['site_id']}/stop", {"request_id": "stop-request-000006", "expected_revision": 1})
        status, body, _, _ = self.call("POST", SITES, {"request_id": "dup-host-000000001", "hostname": "EXAMPLE.com"})
        self.assertEqual((status, body["error"]["code"]), (409, "hostname_exists"))

    def test_schedule_edit_no_op_and_change(self):
        site = self.create()
        sid, before = site["site_id"], self.audit_count()
        same = {"request_id": "edit-noop-00000001", "expected_revision": 1, "timezone": "UTC",
                "checks": schedules.defaults()}
        status, body, _, _ = self.call("PUT", f"{SITES}/{sid}/schedules", same)
        self.assertEqual((status, body["error"]["code"]), (422, "no_changes"))
        self.assertEqual(self.call("GET", f"{SITES}/{sid}")[1]["site"]["revision"], 1)
        self.assertEqual(self.audit_count(), before)
        checks = schedules.defaults()
        checks["tls"] = {"enabled": True, "schedule": "5  * * * *"}
        checks["registration"]["enabled"] = False
        status, body, _, _ = self.call("PUT", f"{SITES}/{sid}/schedules",
                                       {**same, "request_id": "edit-change-000001", "timezone": "Europe/London",
                                        "checks": checks})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["site"]["revision"], 2)
        self.assertEqual(body["site"]["checks"]["tls"]["schedule"], "5 * * * *")
        events = self.call("GET", f"{SITES}/{sid}/audit")[1]["events"]
        self.assertEqual(events[0]["summary"], {"changed_checks": ["registration", "tls"],
                                                "timezone": {"from": "UTC", "to": "Europe/London"}})

    def test_invalid_fields_are_not_stored(self):
        site = self.create()
        sid = site["site_id"]
        checks = schedules.defaults()
        checks["https"]["enabled"] = False
        body = {"request_id": "edit-invalid-00001", "expected_revision": 1, "timezone": "Nowhere/City",
                "checks": checks}
        status, answer, _, _ = self.call("PUT", f"{SITES}/{sid}/schedules", body)
        self.assertEqual((status, answer["error"]["code"]), (422, "invalid_fields"))
        self.assertIn("timezone", answer["error"]["fields"])
        stored = self.inst.db.read().execute("SELECT COUNT(*) FROM requests WHERE request_id = ?",
                                             ("edit-invalid-00001",)).fetchone()[0]
        self.assertEqual(stored, 0)

    def test_stop_retains_schedules_and_audit_then_restore(self):
        site = self.create()
        sid = site["site_id"]
        stopped = self.call("POST", f"{SITES}/{sid}/stop",
                            {"request_id": "stop-request-000007", "expected_revision": 1})[1]["site"]
        self.assertEqual((stopped["state"], stopped["checks"]), ("stopped", site["checks"]))
        self.assertIsNotNone(stopped["stopped_at"])
        view = self.call("GET", f"{SITES}/{sid}/schedules")[1]
        self.assertTrue(all(c["next_runs"] == [] and not c["no_run_within_window"] for c in view["checks"].values()))
        restored = self.call("POST", f"{SITES}/{sid}/restore",
                             {"request_id": "restore-request-001", "expected_revision": 2})[1]["site"]
        self.assertEqual((restored["state"], restored["stopped_at"], restored["revision"]), ("active", None, 3))
        view = self.call("GET", f"{SITES}/{sid}/schedules?count=2")[1]
        self.assertEqual(len(view["checks"]["https"]["next_runs"]), 2)
        ops = [e["op"] for e in self.call("GET", f"{SITES}/{sid}/audit")[1]["events"]]
        self.assertEqual(ops, ["site.restore", "site.stop", "site.create"])

    def test_concurrent_edits_one_wins(self):
        site = self.create()
        sid, results = site["site_id"], []

        def stop(n):
            results.append(self.call("POST", f"{SITES}/{sid}/stop",
                                     {"request_id": f"race-stop-0000000{n}", "expected_revision": 1})[0])

        threads = [threading.Thread(target=stop, args=(n,)) for n in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(results), [200, 409, 409, 409])

    def test_listing_pagination_and_filters(self):
        for n in range(5):
            self.create(f"s{n}.example.com", request_id=f"create-list-00000{n}")
        first = self.call("GET", f"{SITES}?limit=2")[1]
        self.assertEqual([s["hostname"] for s in first["sites"]], ["s0.example.com", "s1.example.com"])
        second = self.call("GET", f"{SITES}?limit=2&cursor={first['next_cursor']}")[1]
        self.assertEqual([s["hostname"] for s in second["sites"]], ["s2.example.com", "s3.example.com"])
        self.assertEqual(self.call("GET", f"{SITES}?state=stopped")[1]["sites"], [])
        for bad in ("limit=0", "limit=201", "state=gone", "cursor=%%%", "limit=1&limit=2"):
            status, body, _, _ = self.call("GET", f"{SITES}?{bad}")
            self.assertEqual(status, 400, bad)


if __name__ == "__main__":
    import unittest
    unittest.main()
