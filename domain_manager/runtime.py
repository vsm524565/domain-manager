"""Heartbeats, honest capabilities, the monitoring switch and worker threads.

A component is 'alive' only when its heartbeat age is within -5..60 s
inclusive; capabilities are computed from that, never constants.
"""

import threading
import time
import math

from . import CAPABILITIES, checker, delivery, probes, scheduler

FRESH_MIN, FRESH_MAX = -5, 60
COMPONENTS = ("scheduler", "checker", "delivery")
HEARTBEAT = 10
TICK, PRUNE_EVERY, IDLE = 15, 3600, 1.0


def beat(db, component, now=None, started=None, error=None, worker_id=None):
    now = time.time() if now is None else now
    with db.write() as tx:
        tx.execute("INSERT INTO heartbeats (component, beat_at, started_at) VALUES (?, ?, ?)"
                   " ON CONFLICT (component) DO UPDATE SET beat_at = excluded.beat_at",
                   (component, now, started or now))
        tx.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                   " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   ("worker_error:" + component + (":" + worker_id if worker_id else ""),
                    "worker_error" if error else ""))


def monitoring_enabled(conn):
    row = conn.execute("SELECT value FROM settings WHERE key = 'monitoring_enabled'").fetchone()
    return row is not None and row[0] == "1"


def set_monitoring(db, enabled, actor="cli"):
    from .store import utcnow
    with db.write() as tx:
        tx.execute("UPDATE settings SET value = ? WHERE key = 'monitoring_enabled'", ("1" if enabled else "0",))
        tx.execute("INSERT INTO audit (at, actor, op, summary) VALUES (?, ?, ?, ?)",
                   (utcnow(), actor, "monitoring.enable" if enabled else "monitoring.disable", "{}"))


def components(conn, now=None):
    now = time.time() if now is None else now
    rows = {r["component"]: r for r in conn.execute("SELECT * FROM heartbeats")}
    out = {}
    for name in COMPONENTS:
        row = rows.get(name)
        if row is None:
            out[name] = {"state": "unavailable", "last_beat": None, "age_seconds": None}
            continue
        try:
            stamp = row["beat_at"]
            if not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or not 0 <= stamp <= 10**11:
                raise ValueError
            age = now - stamp
            last_beat = scheduler.iso(_dt(stamp))
        except (TypeError, ValueError, OverflowError, OSError):
            out[name] = {"state": "unavailable", "last_beat": None, "age_seconds": None}
            continue
        state = "alive" if FRESH_MIN <= age <= FRESH_MAX else ("clock_skew" if age < FRESH_MIN else "stale")
        error = conn.execute("SELECT 1 FROM settings WHERE (key = ? OR key LIKE ?) AND value != '' LIMIT 1",
                             ("worker_error:" + name, "worker_error:" + name + ":%" )).fetchone()
        if error:
            state = "unavailable"
        out[name] = {"state": state, "last_beat": last_beat, "age_seconds": int(age)}
    return out


def _dt(epoch):
    import datetime as dt
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc)


def channel_counts(conn):
    row = conn.execute("SELECT COUNT(*) AS configured, COALESCE(SUM(enabled), 0) AS enabled,"
                       " COALESCE(SUM(needs_attention), 0) AS attention FROM channels").fetchone()
    return {"configured": row["configured"], "enabled": row["enabled"], "needs_attention": row["attention"]}


def capabilities(conn, now=None):
    parts = components(conn, now)
    alive = {name: parts[name]["state"] == "alive" for name in COMPONENTS}
    implemented = any(v == "implemented" for v in probes.SUPPORT.values())
    caps = dict(CAPABILITIES)
    caps["monitoring_active"] = bool(monitoring_enabled(conn) and alive["scheduler"] and alive["checker"]
                                     and implemented)
    caps["delivery"] = bool(monitoring_enabled(conn) and alive["delivery"] and channel_counts(conn)["enabled"] > 0)
    return caps


class Workers:
    """Scheduler, checker and delivery threads for one serve process."""

    def __init__(self, db, state_dir, policy, sender, checkers=4):
        self.db, self.state_dir, self.policy, self.sender = db, state_dir, policy, sender
        self.checkers, self.stop_event, self.threads = checkers, threading.Event(), []

    def _loop(self, component, step, pause, worker_id=None):
        started, last_beat, failed = time.time(), 0.0, False
        try:
            while not self.stop_event.is_set():
                try:
                    did_work = step() if monitoring_enabled(self.db.read()) else False
                except Exception:   # noqa: BLE001 - a failed step must not kill the worker
                    failed = True
                    beat(self.db, component, error=True, started=started, worker_id=worker_id)
                    did_work = False
                else:
                    if failed or time.time() - last_beat >= HEARTBEAT:
                        beat(self.db, component, started=started, worker_id=worker_id)
                        last_beat = time.time()
                        failed = False
                if not did_work:
                    self.stop_event.wait(pause)
        finally:
            self.db.close()

    def _scheduler_step(self):
        now = time.time()
        if now - getattr(self, "_last_prune", 0) >= PRUNE_EVERY:
            scheduler.prune(self.db)
            self._last_prune = now
        scheduler.tick(self.db)
        return False                       # always wait TICK between ticks

    def start(self):
        with self.db.write() as tx:
            tx.execute("DELETE FROM heartbeats")
            tx.execute("DELETE FROM settings WHERE key LIKE 'worker_error:%'")
        plan = [("scheduler", self._scheduler_step, TICK)]
        plan += [("checker", lambda: checker.run_one(self.db, self.policy) is not None, IDLE)] * self.checkers
        plan += [("delivery", lambda: delivery.deliver_one(self.db, self.state_dir, self.sender) is not None, IDLE)]
        for index, (component, step, pause) in enumerate(plan):
            thread = threading.Thread(target=self._loop, args=(component, step, pause, str(index)), daemon=True,
                                      name=f"dm-{component}")
            thread.start()
            self.threads.append(thread)

    def stop(self, timeout=40):
        self.stop_event.set()
        deadline = time.monotonic() + timeout
        for thread in self.threads:
            thread.join(max(0, deadline - time.monotonic()))
