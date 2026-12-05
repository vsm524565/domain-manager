"""Offline monitoring fixtures. All credentials and destinations are synthetic."""

import datetime as dt
import time

from domain_manager import channels, checker, outbox, runtime, scheduler
from tests.helpers import InstanceCase

TOKEN = "123456789:" + "A" * 35
CHAT = "-1001234567890"
UTC = dt.timezone.utc


class MonitorCase(InstanceCase):
    def setUp(self):
        super().setUp()
        self.signed_in()
        runtime.set_monitoring(self.inst.db, True)
        self.site = self.create()
        self.db = self.inst.db

    def add_channel(self, label="Tests", token=TOKEN, chat=CHAT):
        return channels.add(self.db, self.inst.dir, label, token, chat)

    def queue_test(self, cid, now=None):
        with self.db.write() as tx:
            channel = tx.execute("SELECT * FROM channels WHERE channel_id = ?", (cid,)).fetchone()
            return outbox.enqueue_test(tx, channel, now=now)

    def notification(self, nid):
        return self.db.read().execute("SELECT * FROM notifications WHERE notification_id = ?", (nid,)).fetchone()

    def make_job(self, seconds=0, check="https"):
        when = dt.datetime.now(UTC).replace(second=0, microsecond=0) + dt.timedelta(seconds=seconds)
        generation = self.db.read().execute("SELECT generation FROM sites WHERE site_id = ?",
                                            (self.site["site_id"],)).fetchone()[0]
        with self.db.write() as tx:
            cursor = tx.execute("INSERT INTO jobs (site_id,check_name,scheduled_at,generation,state,created_at)"
                                " VALUES (?, ?, ?, ?, 'queued', ?)",
                                (self.site["site_id"], check, scheduler.iso(when), generation, scheduler.iso(when)))
            return cursor.lastrowid

    def record_result(self, seconds, outcome="fail", code="http_status", check="https"):
        self.make_job(seconds, check)
        job = checker.claim(self.db, time.time())
        self.assertIsNotNone(job)
        stamp = scheduler.iso(dt.datetime.now(UTC))
        self.assertEqual(checker.record(self.db, job, outcome, code, {}, stamp, stamp, 1), "stored")
        return job

    def stop_site(self):
        row = self.db.read().execute("SELECT revision FROM sites WHERE site_id = ?", (self.site["site_id"],)).fetchone()
        response = self.call("POST", f"/api/v1/sites/{self.site['site_id']}/stop",
                             {"request_id": "stop-request-000001", "expected_revision": row[0]})
        self.assertEqual(response[0], 200, response[1])
        return response[1]["site"]

    def restore_site(self):
        row = self.db.read().execute("SELECT revision FROM sites WHERE site_id = ?", (self.site["site_id"],)).fetchone()
        response = self.call("POST", f"/api/v1/sites/{self.site['site_id']}/restore",
                             {"request_id": "restore-request-0001", "expected_revision": row[0]})
        self.assertEqual(response[0], 200, response[1])
        return response[1]["site"]
