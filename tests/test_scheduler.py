"""Fake-clock scheduler, lease and stopped-generation regressions."""

import datetime as dt
import time

from domain_manager import checker, runtime, scheduler, schedules
from tests.monitor_helpers import MonitorCase, UTC


class SchedulerTests(MonitorCase):
    def setUp(self):
        super().setUp()
        self.now = dt.datetime.now(UTC).replace(second=30, microsecond=0)
        with self.db.write() as tx:
            tx.execute("UPDATE checks SET schedule = '* * * * *'")
            tx.execute("UPDATE check_state SET watermark = ?", (scheduler.iso(self.now - dt.timedelta(minutes=2)),))

    def test_ticks_coalesce_and_deduplicate_due_slots(self):
        self.assertEqual(scheduler.tick(self.db, self.now), 4)
        self.assertEqual(scheduler.tick(self.db, self.now), 0)
        rows = self.db.read().execute("SELECT * FROM jobs").fetchall()
        self.assertEqual(len(rows), 4)
        self.assertEqual({r["check_name"] for r in rows}, {"dns", "https", "tls", "http"})
        expected = scheduler.iso(self.now.replace(second=0))
        self.assertEqual({r["scheduled_at"] for r in rows}, {expected})

    def test_paused_monitoring_queues_and_claims_nothing(self):
        runtime.set_monitoring(self.db, False)
        self.assertEqual(scheduler.tick(self.db, self.now), 0)
        self.make_job()
        self.assertIsNone(checker.claim(self.db))

    def test_long_outage_has_one_newest_job_not_a_backlog(self):
        with self.db.write() as tx:
            tx.execute("UPDATE check_state SET watermark = ?", (scheduler.iso(self.now - dt.timedelta(days=2)),))
        self.assertEqual(scheduler.tick(self.db, self.now), 4)
        self.assertGreater(self.db.read().execute("SELECT SUM(skipped) FROM check_state").fetchone()[0], 0)

    def test_per_site_concurrency_and_expired_attempt_fence(self):
        for seconds in (0, 60, 120):
            self.make_job(seconds)
        now = time.time()
        first, second = checker.claim(self.db, now), checker.claim(self.db, now)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertIsNone(checker.claim(self.db, now))
        reclaimed = checker.claim(self.db, now + checker.LEASE_SECONDS + 1)
        self.assertEqual((reclaimed.job_id, reclaimed.attempt), (first.job_id, 2))
        stamp = scheduler.iso(self.now)
        self.assertEqual(checker.record(self.db, first, "ok", "ok", {}, stamp, stamp, 1), "stale")
        self.assertEqual(checker.record(self.db, reclaimed, "ok", "ok", {}, stamp, stamp, 1), "stored")

    def test_one_busy_site_cannot_hide_another_sites_jobs(self):
        for minute in range(60):
            self.make_job(minute * 60)
        self.assertIsNotNone(checker.claim(self.db))
        self.assertIsNotNone(checker.claim(self.db))
        original = self.site
        self.site = self.create("other.example.com", "second-site-request01")
        self.make_job(4000)
        self.assertEqual(checker.claim(self.db).site_id, self.site["site_id"])
        self.site = original

    def test_old_backlog_is_discarded_instead_of_replayed_after_restart(self):
        self.make_job(-1200)
        fresh_id = self.make_job(0)
        claimed = checker.claim(self.db)
        self.assertEqual(claimed.job_id, fresh_id)
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM jobs WHERE state='discarded'").fetchone()[0], 1)

    def test_retention_budget_is_shared_across_tables(self):
        old = "2020-01-01T00:00:00Z"
        with self.db.write() as tx:
            tx.executemany("INSERT INTO results (site_id,check_name,scheduled_at,generation,outcome,code,detail,"
                           "started_at,finished_at,latency_ms) VALUES (?, 'https', ?, 1, 'ok','ok','{}',?,?,1)",
                           [(self.site["site_id"], old, old, old)] * (scheduler.PRUNE_BATCH + 2))
            tx.execute("INSERT INTO jobs (site_id,check_name,scheduled_at,generation,state,created_at,finished_at)"
                       " VALUES (?, 'https', ?,1,'done',?,?)", (self.site["site_id"], old, old, old))
        self.assertEqual(scheduler.prune(self.db), scheduler.PRUNE_BATCH)
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM results").fetchone()[0], 2)
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
        self.assertEqual(scheduler.prune(self.db), 3)

    def test_stop_restore_discards_zombie_and_has_no_backfill(self):
        self.make_job()
        job = checker.claim(self.db)
        self.stop_site()
        self.restore_site()
        stamp = scheduler.iso(self.now)
        self.assertEqual(checker.record(self.db, job, "fail", "network", {}, stamp, stamp, 1), "discarded")
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM incidents").fetchone()[0], 0)

    def test_disabling_then_reenabling_does_not_revive_old_job(self):
        self.make_job(check="dns")
        job = checker.claim(self.db)
        checks = schedules.defaults()
        checks["dns"]["enabled"] = False
        path = f"/api/v1/sites/{self.site['site_id']}/schedules"
        self.assertEqual(self.call("PUT", path, {"request_id": "disable-dns-check-01", "expected_revision": 1,
                                                "timezone": "UTC", "checks": checks})[0], 200)
        checks["dns"]["enabled"] = True
        self.assertEqual(self.call("PUT", path, {"request_id": "reenable-dns-check-1", "expected_revision": 2,
                                                "timezone": "UTC", "checks": checks})[0], 200)
        stamp = scheduler.iso(self.now)
        self.assertEqual(checker.record(self.db, job, "fail", "network", {}, stamp, stamp, 1), "stale")


class IncidentTests(MonitorCase):
    def test_two_failures_one_recovery_and_no_duplicate_events(self):
        self.add_channel()
        self.record_result(0)
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM incidents").fetchone()[0], 0)
        self.record_result(60)
        self.record_result(120)
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM incidents").fetchone()[0], 1)
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 1)
        self.record_result(180, "ok", "ok")
        row = self.db.read().execute("SELECT * FROM incidents").fetchone()
        self.assertEqual((row["state"], row["resolution"]), ("resolved", "recovered"))
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 2)

    def test_older_result_never_reopens_recovered_incident(self):
        self.record_result(0)
        self.record_result(120)
        self.record_result(180, "ok", "ok")
        self.record_result(60)
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM incidents WHERE state='open'").fetchone()[0], 0)

    def test_stopped_results_are_not_reported_as_current_after_restore(self):
        self.record_result(0, "ok", "ok")
        self.stop_site()
        self.restore_site()
        response = self.call("GET", f"/api/v1/sites/{self.site['site_id']}/status")
        self.assertEqual(response[0], 200)
        self.assertIsNone(response[1]["checks"]["https"]["last_result"])
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM results").fetchone()[0], 1)

    def test_unsupported_check_never_opens_incident(self):
        self.record_result(0, "unsupported", "not_implemented", "mail_dns")
        self.record_result(60, "unsupported", "not_implemented", "mail_dns")
        self.assertEqual(self.db.read().execute("SELECT COUNT(*) FROM incidents").fetchone()[0], 0)
