"""Real API and SQLite state; fake clocks/senders, no external network."""

import json
import time

from domain_manager import channels, delivery, runtime, telegram, views, views_monitor, scheduler
from domain_manager.errors import ApiError
from tests.monitor_helpers import CHAT, TOKEN, MonitorCase


class RuntimeApiTests(MonitorCase):
    def test_capabilities_require_fresh_workers_and_enabled_channel(self):
        cid = self.add_channel()
        conn, now = self.db.read(), time.time()
        self.assertFalse(runtime.capabilities(conn, now)["monitoring_active"])
        for component in runtime.COMPONENTS:
            runtime.beat(self.db, component, now=now)
        self.assertTrue(runtime.capabilities(conn, now)["monitoring_active"])
        self.assertTrue(runtime.capabilities(conn, now)["delivery"])
        self.assertFalse(runtime.capabilities(conn, now + 60.01)["monitoring_active"])
        self.assertFalse(runtime.capabilities(conn, now - 5.01)["monitoring_active"])
        self.assertTrue(runtime.capabilities(conn, now + 60)["monitoring_active"])
        self.assertTrue(runtime.capabilities(conn, now - 5)["monitoring_active"])
        runtime.beat(self.db, "delivery", now=now, error=True)
        self.assertFalse(runtime.capabilities(conn, now)["delivery"])
        runtime.beat(self.db, "delivery", now=now)
        self.assertTrue(runtime.capabilities(conn, now)["delivery"])
        with self.db.write() as tx:
            channels.set_enabled(tx, cid, False)
        self.assertFalse(runtime.capabilities(conn, now)["delivery"])

    def test_nonfinite_heartbeat_does_not_raise_or_claim_alive(self):
        runtime.beat(self.db, "scheduler")
        with self.db.write() as tx:
            tx.execute("UPDATE heartbeats SET beat_at = ?", (float("inf"),))
        self.assertEqual(runtime.components(self.db.read())["scheduler"]["state"], "unavailable")

    def test_worker_step_failure_withdraws_health_until_success(self):
        worker = runtime.Workers(self.db, self.inst.dir, None, None)
        def broken():
            worker.stop_event.set()
            raise RuntimeError("private failure text must never be stored")
        worker._loop("delivery", broken, 0)
        self.assertEqual(runtime.components(self.db.read())["delivery"]["state"], "unavailable")
        value = self.db.read().execute("SELECT value FROM settings WHERE key='worker_error:delivery'").fetchone()[0]
        self.assertEqual(value, "worker_error")

    def test_only_one_runtime_process_can_own_instance(self):
        from domain_manager import migrations
        with migrations.runtime_lock(self.inst.dir):
            with self.assertRaises(migrations.MigrationError):
                with migrations.runtime_lock(self.inst.dir):
                    pass
            # Credential/password CLIs can still participate in the migration lock.
            with migrations.instance_lock(self.inst.dir):
                pass

    def test_runtime_status_and_result_routes_are_authenticated(self):
        for path in ["/api/v1/runtime", "/api/v1/channels", "/api/v1/incidents", "/api/v1/notifications"]:
            self.assertEqual(self.call("GET", path, cookie=None)[0], 401, path)
            self.assertEqual(self.call("GET", path)[0], 200, path)
        self.record_result(0, "ok", "ok")
        path = f"/api/v1/sites/{self.site['site_id']}"
        status = self.call("GET", path + "/status")
        self.assertEqual(status[0], 200)
        self.assertEqual(status[1]["checks"]["https"]["last_result"]["outcome"], "ok")
        self.assertEqual(status[1]["checks"]["registration"]["support"], "unsupported")
        self.assertEqual(len(self.call("GET", path + "/results")[1]["results"]), 1)

    def test_health_is_withdrawn_for_stale_workers_missed_slots_and_pending_jobs(self):
        self.record_result(0, "ok", "ok")
        now = time.time()
        for component in runtime.COMPONENTS:
            runtime.beat(self.db, component, now=now)
        state = views_monitor.site_status(self.db.read(), self.site["site_id"], now)
        self.assertEqual(state["checks"]["https"]["freshness"], "fresh")
        self.assertIsNone(state["checks"]["registration"]["next_run"])
        self.assertEqual(state["checks"]["registration"]["freshness"], "unsupported")
        state = views_monitor.site_status(self.db.read(), self.site["site_id"], now + 61)
        self.assertEqual(state["checks"]["https"]["freshness"], "unavailable")
        for component in runtime.COMPONENTS:
            runtime.beat(self.db, component, now=now + 180)
        state = views_monitor.site_status(self.db.read(), self.site["site_id"], now + 180)
        self.assertEqual(state["checks"]["https"]["freshness"], "stale")
        self.make_job(60)
        state = views_monitor.site_status(self.db.read(), self.site["site_id"], now + 180)
        self.assertEqual(state["checks"]["https"]["freshness"], "pending")

    def test_future_observation_and_old_generation_are_never_current_health(self):
        import datetime as dt
        self.record_result(0, "ok", "ok")
        now = time.time()
        for component in runtime.COMPONENTS:
            runtime.beat(self.db, component, now=now)
        future = scheduler.iso(dt.datetime.fromtimestamp(now + 20, dt.timezone.utc))
        with self.db.write() as tx:
            tx.execute("UPDATE results SET finished_at=?", (future,))
        state = views_monitor.site_status(self.db.read(), self.site["site_id"], now)
        self.assertEqual(state["checks"]["https"]["freshness"], "future")
        self.stop_site()
        self.restore_site()
        state = views_monitor.site_status(self.db.read(), self.site["site_id"], now)
        self.assertIsNone(state["checks"]["https"]["last_result"])
        self.assertEqual(state["checks"]["https"]["freshness"], "pending")

    def test_explicit_test_send_is_queued_and_exact_retry_does_not_send_twice(self):
        cid = self.add_channel()
        path = f"/api/v1/channels/{cid}/test"
        body = {"request_id": "test-message-request-01", "expected_revision": 1, "confirm": "send_test"}
        first = self.call("POST", path, body)
        self.assertEqual(first[0], 202)
        nid = first[1]["notification"]["notification_id"]
        self.assertEqual(first[1]["notification"]["state"], "pending")
        self.assertEqual(self.call("POST", path, body)[3], first[3])
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 1)
        claimed = delivery.claim(self.db)
        delivery.finish(self.db, claimed, telegram.Outcome("sent", "ok"))
        self.assertEqual(self.call("GET", f"/api/v1/notifications/{nid}")[1]["notification"]["state"], "sent")
        # Replay is deliberately the original queued answer, not an invented new response.
        self.assertEqual(self.call("POST", path, body)[3], first[3])
        for bad in [False, "", "SEND_TEST"]:
            refused = self.call("POST", path, {**body, "request_id": "new-message-request-01", "confirm": bad})
            self.assertEqual(refused[0], 422)

    def test_channel_mutations_revision_csrf_and_replay(self):
        cid = self.add_channel()
        path = f"/api/v1/channels/{cid}"
        body = {"request_id": "disable-channel-id-001", "expected_revision": 1, "enabled": False}
        self.assertEqual(self.call("PUT", path, body, csrf=None)[0], 403)
        first = self.call("PUT", path, body)
        self.assertEqual(first[0], 200)
        self.assertEqual(self.call("PUT", path, body)[3], first[3])
        self.assertEqual(self.call("PUT", path, {**body, "request_id": "different-channel-id01"})[0], 409)
        self.assertEqual(self.call("PUT", path, {**body, "enabled": True})[0], 409)

    def test_no_secret_or_full_destination_in_api_or_audit(self):
        cid = self.add_channel()
        self.queue_test(cid)
        self.record_result(0)
        self.record_result(60)
        bodies = []
        for path in ["/api/v1/runtime", "/api/v1/channels", "/api/v1/incidents", "/api/v1/notifications",
                     f"/api/v1/sites/{self.site['site_id']}/status", f"/api/v1/sites/{self.site['site_id']}/results"]:
            response = self.call("GET", path)
            self.assertEqual(response[0], 200, path)
            bodies.append(response[3].decode())
        bodies.extend(row[0] for row in self.db.read().execute("SELECT summary FROM audit"))
        text = "\n".join(bodies)
        self.assertIn(channels.mask(CHAT), text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(CHAT, text)

    def test_malformed_numeric_query_and_large_cursor_are_controlled(self):
        for value in ["²", "9" * 5000, "-1", "1.0"]:
            with self.assertRaises(ApiError) as error:
                views.parse_limit(value)
            self.assertEqual(error.exception.code, "invalid_request")
        cursor = views._encode_cursor([10**200])
        for path in ["/api/v1/incidents", "/api/v1/notifications",
                     f"/api/v1/sites/{self.site['site_id']}/results"]:
            response = self.call("GET", path + "?cursor=" + cursor)
            self.assertEqual((response[0], response[1]["error"]["code"]), (400, "invalid_cursor"))
