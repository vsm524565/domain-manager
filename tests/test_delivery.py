"""Durable sender semantics, no outbound network or real credentials."""

import json
import time
import contextlib
import concurrent.futures
import threading
from unittest import mock

from domain_manager import channels, delivery, runtime, telegram, schedules
from tests.monitor_helpers import CHAT, TOKEN, MonitorCase


class DeliveryTests(MonitorCase):
    def setUp(self):
        super().setUp()
        self.cid = self.add_channel()
        self.now = time.time()

    def claim_test(self):
        nid = self.queue_test(self.cid, self.now)
        row = delivery.claim(self.db, self.now)
        self.assertEqual(row["notification_id"], nid)
        return nid, row

    def due(self, nid):
        row = self.notification(nid)
        return max(self.now, row["next_attempt_at"] or self.now) + 1

    def test_pause_blocks_sender_even_with_pending_messages(self):
        self.queue_test(self.cid)
        runtime.set_monitoring(self.db, False)
        self.assertIsNone(delivery.claim(self.db))

    def test_success_has_one_durable_attempt_and_is_never_replayed(self):
        nid, row = self.claim_test()
        self.assertEqual(delivery.finish(self.db, row, telegram.Outcome("sent", "ok"), self.now), "sent")
        self.assertIsNone(delivery.claim(self.db, self.now + 1))
        self.assertEqual(self.notification(nid)["attempts"], 1)

    def test_unknown_has_only_one_retry_and_refusal_does_not_erase_uncertainty(self):
        for outcome in [telegram.Outcome("not_sent", "network"), telegram.Outcome("unknown", "timeout"),
                        telegram.Outcome("refused", "rate_limited", 10), telegram.Outcome("refused", "forbidden")]:
            with self.subTest(kind=outcome.kind, code=outcome.code):
                with self.db.write() as tx:
                    tx.execute("DELETE FROM notifications")
                    tx.execute("UPDATE channels SET backoff_until=0, needs_attention=0")
                nid, first = self.claim_test()
                self.assertEqual(delivery.finish(self.db, first, telegram.Outcome("unknown", "timeout"), self.now), "unknown")
                when = self.due(nid)
                second = delivery.claim(self.db, when)
                self.assertTrue(second["possible_duplicate"])
                self.assertEqual(delivery.finish(self.db, second, outcome, when), "unknown")
                final = self.notification(nid)
                self.assertIsNone(final["next_attempt_at"])
                self.assertEqual(final["attempts"], 2)

    def test_late_original_sender_cannot_overwrite_recovered_attempt(self):
        nid, first = self.claim_test()
        second = delivery.claim(self.db, self.now + delivery.SENDING_LEASE + 2)
        self.assertIsNotNone(second)
        self.assertEqual(second["attempts"], 2)
        self.assertEqual(delivery.finish(self.db, first, telegram.Outcome("sent", "ok"), self.now + 123), "stale")
        self.assertEqual(self.notification(nid)["state"], "sending")
        self.assertEqual(delivery.finish(self.db, second, telegram.Outcome("sent", "ok"), self.now + 124), "sent")

    def test_rate_limit_is_bounded_by_attempt_budget(self):
        nid, row = self.claim_test()
        with self.db.write() as tx:
            tx.execute("UPDATE notifications SET attempts=? WHERE notification_id=?", (delivery.MAX_ATTEMPTS, nid))
        row = self.notification(nid)
        self.assertEqual(delivery.finish(self.db, row, telegram.Outcome("refused", "rate_limited", 30), self.now), "dead")
        self.assertIsNone(self.notification(nid)["next_attempt_at"])

    def test_blocked_channels_do_not_starve_another_destination(self):
        for _ in range(25):
            self.queue_test(self.cid, self.now)
        good = self.add_channel("Other", chat="-1009999888877")
        good_nid = self.queue_test(good, self.now)
        with self.db.write() as tx:
            tx.execute("UPDATE channels SET backoff_until=? WHERE channel_id=?", (self.now + 1000, self.cid))
        self.assertEqual(delivery.claim(self.db, self.now)["notification_id"], good_nid)

    def test_one_in_flight_attempt_per_channel(self):
        first = self.queue_test(self.cid, self.now)
        self.queue_test(self.cid, self.now)
        self.assertEqual(delivery.claim(self.db, self.now)["notification_id"], first)
        self.assertIsNone(delivery.claim(self.db, self.now))

    def test_stop_cancels_unknown_retry_but_preserves_its_original_evidence(self):
        self.record_result(0)
        self.record_result(60)
        row = delivery.claim(self.db)
        self.assertEqual(delivery.finish(self.db, row, telegram.Outcome("unknown", "timeout")), "unknown")
        self.stop_site()
        self.restore_site()
        current = self.notification(row["notification_id"])
        self.assertEqual(current["state"], "unknown")
        self.assertTrue(current["retry_cancelled"])
        self.assertIsNone(current["next_attempt_at"])

    def test_queued_message_keeps_its_original_destination_after_rotation(self):
        nid = self.queue_test(self.cid)
        channels.rotate(self.db, self.inst.dir, self.cid, "987654321:" + "B" * 35, "-1009988776655")
        seen = []
        class Sender:
            def send(self, token, chat, text):
                seen.append((token, chat))
                return telegram.Outcome("sent", "ok")
        self.assertEqual(delivery.deliver_one(self.db, self.inst.dir, Sender()), "sent")
        self.assertEqual(seen, [(TOKEN, CHAT)])
        self.assertEqual(self.notification(nid)["credential_version"], 1)

    def test_old_credentials_failure_does_not_disable_rotated_channel(self):
        nid, claimed = self.claim_test()
        channels.rotate(self.db, self.inst.dir, self.cid, "987654321:" + "B" * 35, "-1009988776655")
        self.assertEqual(delivery.finish(self.db, claimed, telegram.Outcome("refused", "unauthorized")), "dead")
        row = self.db.read().execute("SELECT * FROM channels WHERE channel_id=?", (self.cid,)).fetchone()
        self.assertEqual(row["credential_version"], 2)
        self.assertFalse(row["needs_attention"])
        next_nid = self.queue_test(self.cid)
        self.assertEqual(delivery.claim(self.db)["notification_id"], next_nid)

    def test_disabled_check_suppresses_its_pending_incident_alert(self):
        self.record_result(0, check="dns")
        self.record_result(60, check="dns")
        nid = self.db.read().execute("SELECT notification_id FROM notifications").fetchone()[0]
        checks = schedules.defaults()
        checks["dns"]["enabled"] = False
        result = self.call("PUT", f"/api/v1/sites/{self.site['site_id']}/schedules",
                           {"request_id": "disable-check-alert01", "expected_revision": 1,
                            "timezone": "UTC", "checks": checks})
        self.assertEqual(result[0], 200)
        self.assertEqual(self.notification(nid)["state"], "suppressed")
        self.assertIsNone(delivery.claim(self.db))

    def test_corrupt_credential_store_holds_without_consuming_queue(self):
        nid = self.queue_test(self.cid)
        path = self.inst.dir / channels.SECRETS
        path.write_text('{"broken":')
        sender = mock.Mock()
        with self.assertRaises(channels.CredentialsUnavailable):
            delivery.deliver_one(self.db, self.inst.dir, sender)
        self.assertEqual((self.notification(nid)["state"], self.notification(nid)["attempts"]), ("pending", 0))
        sender.send.assert_not_called()
        self.assertEqual(path.read_text(), '{"broken":')


class TelegramTests(MonitorCase):
    def test_only_strict_bound_confirmation_counts_as_sent(self):
        good = {"ok": True, "result": {"message_id": 42, "chat": {"id": int(CHAT)}}}
        self.assertEqual(telegram.interpret(200, json.dumps(good).encode(), CHAT).kind, "sent")
        for mutation in [lambda x: x.update(ok=1), lambda x: x["result"].update(message_id=True),
                         lambda x: x["result"].update(message_id=-1),
                         lambda x: x["result"]["chat"].update(id=-1234)]:
            body = json.loads(json.dumps(good))
            mutation(body)
            self.assertEqual(telegram.interpret(200, json.dumps(body).encode(), CHAT).kind, "unknown")

    def test_raw_provider_text_and_migrated_ids_are_never_outcomes(self):
        raw = json.dumps({"ok": False, "description": f"TOKEN={TOKEN}, chat not found {CHAT}",
                          "parameters": {"migrate_to_chat_id": -1005544332211}}).encode()
        for status in [400, 401, 403, 429, 500, 502]:
            result = telegram.interpret(status, raw, CHAT)
            self.assertNotIn(TOKEN, repr(result))
            self.assertNotIn(CHAT, repr(result))
            self.assertNotIn("5544332211", repr(result))

    def test_html_or_malformed_refusal_is_unknown_not_safe_to_resend(self):
        for status in (400, 401, 403, 404, 429):
            self.assertEqual(telegram.interpret(status, b"<html>proxy error</html>", CHAT).kind, "unknown")
        raw = json.dumps({"ok": False, "error_code": 429, "parameters": {"retry_after": 15}}).encode()
        self.assertEqual(telegram.interpret(429, raw, CHAT), telegram.Outcome("refused", "rate_limited", 15))

    def test_sender_exception_text_never_reaches_stored_rows(self):
        cid = self.add_channel()
        nid = self.queue_test(cid)
        class Sender:
            def send(self, *args):
                raise RuntimeError(f"private provider error {TOKEN} {CHAT}")
        self.assertEqual(delivery.deliver_one(self.db, self.inst.dir, Sender()), "unknown")
        row = self.notification(nid)
        self.assertEqual(row["last_code"], "network")
        self.assertNotIn(TOKEN, repr(tuple(row)))
        self.assertNotIn(CHAT, repr(tuple(row)))


class CredentialTests(MonitorCase):
    def test_concurrent_rotations_allocate_distinct_versions(self):
        cid = self.add_channel()
        original_lock, gate = channels._locked, threading.Barrier(2)

        @contextlib.contextmanager
        def synchronized_lock(state):
            gate.wait(timeout=5)
            with original_lock(state):
                yield

        def rotate(letter, chat):
            try:
                return channels.rotate(self.db, self.inst.dir, cid, "987654321:" + letter * 35, chat)
            finally:
                self.db.close()

        with mock.patch.object(channels, "_locked", synchronized_lock):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(rotate, "B", "-1001111222233")
                second = pool.submit(rotate, "C", "-1004444555566")
                self.assertEqual({first.result(timeout=10), second.result(timeout=10)}, {2, 3})
        self.assertEqual(channels.credentials(self.inst.dir, cid, 1), (TOKEN, CHAT))
        stored = channels._read(self.inst.dir)["channels"][cid]
        self.assertEqual(set(stored), {"1", "2", "3"})
        self.assertNotEqual(stored["2"]["chat_id"], stored["3"]["chat_id"])

    def test_failed_rotation_never_replaces_old_bound_credentials(self):
        cid = self.add_channel()
        with mock.patch.object(channels, "_audit", side_effect=RuntimeError("injected pre-commit failure")):
            with self.assertRaises(RuntimeError):
                channels.rotate(self.db, self.inst.dir, cid, "987654321:" + "B" * 35, "-1007777888899")
        self.assertEqual(self.db.read().execute("SELECT credential_version FROM channels").fetchone()[0], 1)
        self.assertEqual(channels.credentials(self.inst.dir, cid, 1), (TOKEN, CHAT))
        self.assertEqual(channels.rotate(self.db, self.inst.dir, cid, "987654321:" + "C" * 35,
                                         "-1007777888800"), 2)
        self.assertEqual(channels.credentials(self.inst.dir, cid, 1), (TOKEN, CHAT))

    def test_unsafe_or_duplicate_store_is_never_overwritten(self):
        cid = self.add_channel()
        path = self.inst.dir / channels.SECRETS
        original = path.read_bytes()
        path.chmod(0o644)
        with self.assertRaises(channels.CredentialsUnavailable):
            channels.rotate(self.db, self.inst.dir, cid, TOKEN, CHAT)
        self.assertEqual(path.read_bytes(), original)
        path.chmod(0o600)
        path.write_text('{"channels":{},"channels":{}}')
        with self.assertRaises(channels.CredentialsUnavailable):
            channels._read(self.inst.dir)

    def test_short_ids_are_not_fully_exposed_and_ids_are_canonical(self):
        self.assertEqual(channels.mask("-12"), "***")
        self.assertEqual(channels.mask(CHAT), "***7890")
        for value in ["0", "-0", "001234", str(2**80)]:
            with self.assertRaises(ValueError):
                channels.check_credentials(TOKEN, value)
