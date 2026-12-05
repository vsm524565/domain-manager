"""Write-only credential setup with synthetic tokens, no provider traffic."""

import json
from unittest import mock

from domain_manager import channels, delivery, runtime, telegram
from tests.monitor_helpers import CHAT, TOKEN, MonitorCase


class CredentialApiTests(MonitorCase):
    def create_body(self, suffix="01"):
        return {"request_id": "create-telegram-request-" + suffix, "label": "Lab Telegram",
                "token": TOKEN, "chat_id": CHAT}

    def test_create_is_disabled_write_only_audited_and_exactly_replayed(self):
        body = self.create_body()
        first = self.call("POST", "/api/v1/channels", body)
        self.assertEqual(first[0], 201, first[1])
        channel = first[1]["channel"]
        self.assertFalse(channel["enabled"])
        self.assertEqual(channels.credentials(self.inst.dir, channel["channel_id"], 1), (TOKEN, CHAT))
        secret_before = (self.inst.dir / channels.SECRETS).read_bytes()
        second = self.call("POST", "/api/v1/channels", body)
        self.assertEqual(second[3], first[3])
        self.assertIn(("Idempotent-Replay", "true"), second[2])
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM channels").fetchone()[0], 1)
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 0)
        self.assertEqual((self.inst.dir / channels.SECRETS).read_bytes(), secret_before)
        persisted = self.db.read().execute("SELECT * FROM audit WHERE op='channel.add'").fetchall()
        self.assertEqual(len(persisted), 1)
        text = first[3].decode() + repr([tuple(row) for row in persisted])
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(CHAT, text)
        self.assertEqual(self.call("POST", "/api/v1/channels", {**body, "chat_id": "-1009988776655"})[0], 409)

    def test_auth_origin_csrf_and_strict_body_before_storage(self):
        body = self.create_body()
        for kwargs, status in [({"cookie": None}, 401), ({"csrf": None}, 403),
                               ({"origin": "https://attacker.invalid"}, 403)]:
            self.assertEqual(self.call("POST", "/api/v1/channels", body, **kwargs)[0], status)
        self.assertEqual(self.call("POST", "/api/v1/channels", {**body, "enabled": True})[0], 400)
        unknown = self.call("POST", "/api/v1/channels", {**body, TOKEN: CHAT})
        self.assertEqual(unknown[0], 400)
        self.assertNotIn(TOKEN, unknown[3].decode())
        self.assertNotIn(CHAT, unknown[3].decode())
        for changes in [{"token": "invalid"}, {"chat_id": 123}, {"label": CHAT}, {"label": ""}]:
            answer = self.call("POST", "/api/v1/channels", {**body, **changes})
            self.assertEqual(answer[0], 422)
            self.assertNotIn(TOKEN, answer[3].decode())
            self.assertNotIn(CHAT, answer[3].decode())
        self.assertFalse((self.inst.dir / channels.SECRETS).exists())

    def test_rotation_preserves_bound_message_and_enabled_state_with_revision_conflicts(self):
        cid = self.add_channel()
        nid = self.queue_test(cid)
        path = f"/api/v1/channels/{cid}/credentials"
        body = {"request_id": "rotate-telegram-request-01", "expected_revision": 1,
                "token": "987654321:" + "B" * 35, "chat_id": "-1009988776655"}
        first = self.call("POST", path, body)
        self.assertEqual(first[0], 200)
        self.assertEqual(first[1]["channel"]["revision"], 2)
        self.assertTrue(first[1]["channel"]["enabled"])
        self.assertEqual(self.call("POST", path, body)[3], first[3])
        self.assertEqual(channels.credentials(self.inst.dir, cid, 1), (TOKEN, CHAT))
        self.assertEqual(self.notification(nid)["credential_version"], 1)
        self.assertEqual(self.call("POST", path, {**body, "request_id": "rotate-telegram-request-02"})[0], 409)

    def test_corrupt_store_is_not_overwritten_and_replay_does_not_need_store(self):
        first = self.call("POST", "/api/v1/channels", self.create_body())
        path = self.inst.dir / channels.SECRETS
        path.write_text("not JSON")
        self.assertEqual(self.call("POST", "/api/v1/channels", self.create_body())[3], first[3])
        refused = self.call("POST", "/api/v1/channels", self.create_body("02"))
        self.assertEqual((refused[0], refused[1]["error"]["code"]), (503, "credentials_unavailable"))
        self.assertEqual(path.read_text(), "not JSON")
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM channels").fetchone()[0], 1)


class ReviewRegressionTests(MonitorCase):
    def test_rotated_version_does_not_wait_for_old_version_retry(self):
        cid = self.add_channel()
        old = self.queue_test(cid)
        row = delivery.claim(self.db)
        delivery.finish(self.db, row, telegram.Outcome("not_sent", "network"))
        channels.rotate(self.db, self.inst.dir, cid, TOKEN, "-1009988776655")
        new = self.queue_test(cid)
        self.assertEqual(delivery.claim(self.db)["notification_id"], new)
        self.assertEqual(self.notification(old)["state"], "retrying")

    def test_rotation_between_secret_read_and_claim_reloads_credentials(self):
        cid = self.add_channel()
        original = delivery.claim
        new_chat = "-1009988776655"
        def rotate_then_claim(*args):
            channels.rotate(self.db, self.inst.dir, cid, TOKEN, new_chat)
            self.queue_test(cid)
            return original(*args)
        sender = mock.Mock()
        sender.send.return_value = telegram.Outcome("sent", "ok")
        with mock.patch.object(delivery, "claim", side_effect=rotate_then_claim):
            self.assertEqual(delivery.deliver_one(self.db, self.inst.dir, sender), "sent")
        self.assertEqual(sender.send.call_args.args[1], new_chat)
        self.assertFalse(self.db.read().execute("SELECT needs_attention FROM channels").fetchone()[0])

    def test_other_checker_success_cannot_clear_failed_checker_state(self):
        runtime.beat(self.db, "checker", error=True, worker_id="1")
        runtime.beat(self.db, "checker", worker_id="2")
        self.assertEqual(runtime.components(self.db.read())["checker"]["state"], "unavailable")
        runtime.beat(self.db, "checker", worker_id="1")
        self.assertEqual(runtime.components(self.db.read())["checker"]["state"], "alive")

    def test_first_worker_step_has_no_premature_alive_heartbeat(self):
        worker = runtime.Workers(self.db, self.inst.dir, None, None)
        seen = []
        def step():
            seen.append(runtime.components(self.db.read())["delivery"]["state"])
            worker.stop_event.set()
            raise RuntimeError("synthetic")
        worker._loop("delivery", step, 0)
        self.assertEqual(seen, ["unavailable"])

    def test_failed_channel_add_does_not_publish_credentials_before_db_audit(self):
        with mock.patch.object(channels, "_audit", side_effect=RuntimeError("synthetic")):
            with self.assertRaises(RuntimeError):
                self.add_channel()
        self.assertFalse((self.inst.dir / channels.SECRETS).exists())
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM channels").fetchone()[0], 0)
