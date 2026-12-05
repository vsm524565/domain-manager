"""Real runtime threads and SQLite with controlled targets/sender and clock.

The app's scheduler, checker, incidents and delivery execute normally; only
the outbound network and scheduled clock are replaced. No external sends.
"""

import datetime as dt
import threading
import time
from unittest import mock

from domain_manager import runtime, scheduler, schedules, telegram
from tests.monitor_helpers import MonitorCase, UTC


class RuntimeFlowTests(MonitorCase):
    def wait(self, predicate, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("runtime did not reach the expected durable state before the test deadline")

    def count(self, table, where="1=1"):
        return self.db.read().execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]

    def test_actual_threads_failure_alert_recovery_stop_restore_and_shutdown(self):
        checks = schedules.defaults()
        for name in checks:
            checks[name]["enabled"] = name == "https"
        self.assertEqual(self.call("PUT", f"/api/v1/sites/{self.site['site_id']}/schedules",
                                    {"request_id": "runtime-schedule-001", "expected_revision": 1,
                                     "timezone": "UTC", "checks": checks})[0], 200)
        self.add_channel()
        base = dt.datetime.now(UTC).replace(second=0, microsecond=0) - dt.timedelta(minutes=3)
        clock = [base + dt.timedelta(minutes=1)]
        with self.db.write() as tx:
            tx.execute("UPDATE check_state SET watermark=?", (scheduler.iso(base),))
        healthy, observations, sends = threading.Event(), [], []

        class Target:
            def request(self, method, host, port, tls, path, deadline):
                observations.append((host, port, tls))
                return (200 if healthy.is_set() else 503), {}, b""

        class Sender:
            def send(self, token, chat, text):
                sends.append(text)
                return telegram.Outcome("sent", "ok")

        original_tick = scheduler.tick
        def tick(db, now=None):
            return original_tick(db, clock[0])

        worker = runtime.Workers(self.db, self.inst.dir, Target(), Sender(), checkers=1)
        with mock.patch.object(scheduler, "tick", side_effect=tick), \
                mock.patch.object(runtime, "TICK", 0.02), mock.patch.object(runtime, "IDLE", 0.01):
            worker.start()
            try:
                self.wait(lambda: self.count("results") == 1)
                self.assertEqual(self.count("incidents"), 0)
                clock[0] += dt.timedelta(minutes=1)
                self.wait(lambda: self.count("notifications", "state='sent'") == 1)
                self.assertEqual(self.count("incidents", "state='open'"), 1)
                healthy.set()
                clock[0] += dt.timedelta(minutes=1)
                self.wait(lambda: self.count("notifications", "state='sent'") == 2)
                self.assertEqual(self.count("incidents", "resolution='recovered'"), 1)
                self.assertTrue(runtime.capabilities(self.db.read())["monitoring_active"])
                self.assertTrue(runtime.capabilities(self.db.read())["delivery"])
                self.assertEqual(len(sends), 2)
                self.assertIn("FAILING", sends[0])
                self.assertIn("RECOVERED", sends[1])
                self.stop_site()
                clock[0] += dt.timedelta(minutes=1)
                time.sleep(0.08)
                self.assertEqual(self.count("results"), 3)
                self.restore_site()
                clock[0] += dt.timedelta(minutes=1)
                self.wait(lambda: self.count("results") == 4)
                self.assertEqual(self.count("results", "generation=3"), 1)
                self.assertEqual(len(sends), 2)      # restore did not revive old notifications
            finally:
                worker.stop(timeout=3)
        self.assertTrue(all(not thread.is_alive() for thread in worker.threads))
        self.assertEqual(len(observations), 4)
        self.assertTrue(all(item == ("example.com", 443, True) for item in observations))

    def test_live_disable_gates_worker_steps_without_restarting(self):
        worker = runtime.Workers(self.db, self.inst.dir, None, None)
        runtime.set_monitoring(self.db, False)
        calls = []
        def step():
            calls.append("called")
            worker.stop_event.set()
            return False
        thread = threading.Thread(target=worker._loop, args=("checker", step, 0.01))
        thread.start()
        try:
            self.wait(lambda: runtime.components(self.db.read())["checker"]["state"] == "alive")
            time.sleep(0.05)
            self.assertEqual(calls, [])
            runtime.set_monitoring(self.db, True)
            self.wait(lambda: worker.stop_event.is_set())
            self.assertEqual(calls, ["called"])
        finally:
            worker.stop_event.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
