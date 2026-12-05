"""Job claims, leases and result recording (docs/architecture.md).

claim(): expired leases are requeued (attempt < MAX_ATTEMPTS) or finished
with an error/lease_expired result; then the oldest runnable job of an
active site, same generation, enabled check, with fewer than PER_SITE running
jobs on that site, is leased. record(): accepted only for the current
(job, attempt) and only while the site/generation/check still match; the
result, the incident change and the outbox rows are one transaction.
"""

import json
import time
import datetime as dt
from dataclasses import dataclass

from . import incidents, probes
from .store import utcnow

LEASE_SECONDS = 120
MAX_ATTEMPTS = 3
PER_SITE = 2
MAX_QUEUED_AGE = 10 * 60


@dataclass
class Job:
    job_id: int
    attempt: int
    site_id: str
    check: str
    scheduled_at: str
    generation: int
    hostname: str


def _site_ok(tx, site_id, generation, check):
    row = tx.execute("SELECT s.site_id, s.hostname, s.generation, s.state, c.enabled FROM sites s"
                     " JOIN checks c ON c.site_id = s.site_id AND c.name = ? WHERE s.site_id = ?",
                     (check, site_id)).fetchone()
    if row is None or row["state"] != "active" or row["generation"] != generation or not row["enabled"]:
        return None
    return row


def _store(tx, job_id, site, check, scheduled_at, generation, outcome, code, detail, started, finished, latency):
    tx.execute("INSERT OR IGNORE INTO results (job_id, site_id, check_name, scheduled_at, generation, outcome,"
               " code, detail, started_at, finished_at, latency_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (job_id, site["site_id"], check, scheduled_at, generation, outcome, code,
                json.dumps(detail, sort_keys=True), started, finished, latency))
    incidents.apply(tx, site, check, scheduled_at, outcome, code)


def _finish(tx, job_id, state):
    tx.execute("UPDATE jobs SET state = ?, lease_until = NULL, finished_at = ? WHERE job_id = ?",
               (state, utcnow(), job_id))


def claim(db, now=None):
    now = time.time() if now is None else now
    with db.write() as tx:
        from .runtime import monitoring_enabled
        if not monitoring_enabled(tx):
            return None
        cutoff = dt.datetime.fromtimestamp(now - MAX_QUEUED_AGE, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tx.execute("UPDATE jobs SET state='discarded',finished_at=? WHERE job_id IN"
                   " (SELECT job_id FROM jobs WHERE state='queued' AND scheduled_at < ? LIMIT 1000)",
                   (utcnow(), cutoff))
        for job in tx.execute("SELECT * FROM jobs WHERE state = 'running' AND lease_until < ?", (now,)).fetchall():
            if job["scheduled_at"] < cutoff:
                _finish(tx, job["job_id"], "discarded")
                continue
            if job["attempt"] < MAX_ATTEMPTS:
                tx.execute("UPDATE jobs SET state = 'queued', lease_until = NULL WHERE job_id = ?", (job["job_id"],))
                continue
            site = _site_ok(tx, job["site_id"], job["generation"], job["check_name"])
            if site is None:
                _finish(tx, job["job_id"], "discarded")
                continue
            stamp = utcnow()
            _store(tx, job["job_id"], site, job["check_name"], job["scheduled_at"], job["generation"],
                   "error", "lease_expired", {}, stamp, stamp, 0)
            _finish(tx, job["job_id"], "done")
        # Filter runnable sites before the LIMIT, so one saturated site's
        # backlog cannot hide another site's work behind the first page.
        queued = tx.execute(
            "SELECT j.* FROM jobs j WHERE j.state='queued'"
            " AND j.scheduled_at >= ?"
            " AND EXISTS(SELECT 1 FROM sites s JOIN checks c ON c.site_id=s.site_id"
            " WHERE s.site_id=j.site_id AND s.state='active' AND s.generation=j.generation"
            " AND c.name=j.check_name AND c.enabled=1)"
            " AND (SELECT COUNT(*) FROM jobs running WHERE running.site_id=j.site_id"
            " AND running.state='running') < ? ORDER BY j.scheduled_at,j.job_id LIMIT 50",
            (cutoff, PER_SITE)).fetchall()
        # Retire a bounded batch of invalid queued work, separately from the
        # eligible query. Old stopped generations must not clog the queue.
        tx.execute("UPDATE jobs SET state='discarded',finished_at=? WHERE job_id IN"
                   " (SELECT j.job_id FROM jobs j WHERE j.state='queued' AND NOT EXISTS"
                   " (SELECT 1 FROM sites s JOIN checks c ON c.site_id=s.site_id WHERE"
                   " s.site_id=j.site_id AND s.state='active' AND s.generation=j.generation"
                   " AND c.name=j.check_name AND c.enabled=1) LIMIT 50)", (utcnow(),))
        for job in queued:
            site = _site_ok(tx, job["site_id"], job["generation"], job["check_name"])
            if site is None:
                _finish(tx, job["job_id"], "discarded")
                continue
            running = tx.execute("SELECT COUNT(*) FROM jobs WHERE site_id = ? AND state = 'running'",
                                 (job["site_id"],)).fetchone()[0]
            if running >= PER_SITE:
                continue
            attempt = job["attempt"] + 1
            tx.execute("UPDATE jobs SET state = 'running', attempt = ?, lease_until = ? WHERE job_id = ?",
                       (attempt, now + LEASE_SECONDS, job["job_id"]))
            return Job(job["job_id"], attempt, job["site_id"], job["check_name"], job["scheduled_at"],
                       job["generation"], site["hostname"])
    return None


def record(db, job, outcome, code, detail, started, finished, latency_ms):
    """'stored', 'stale' (not this attempt any more) or 'discarded'."""
    with db.write() as tx:
        current = tx.execute("SELECT state, attempt FROM jobs WHERE job_id = ?", (job.job_id,)).fetchone()
        if current is None or current["state"] != "running" or current["attempt"] != job.attempt:
            return "stale"
        site = _site_ok(tx, job.site_id, job.generation, job.check)
        if site is None:
            _finish(tx, job.job_id, "discarded")
            return "discarded"
        _store(tx, job.job_id, site, job.check, job.scheduled_at, job.generation, outcome, code, detail,
               started, finished, latency_ms)
        _finish(tx, job.job_id, "done")
    return "stored"


def run_one(db, policy, clock=time.monotonic, wall=time.time):
    """Claim, run and record one job. Returns the job or None."""
    job = claim(db, wall())
    if job is None:
        return None
    started, begin = utcnow(), clock()
    outcome, code, detail = probes.run(job.check, job.hostname, policy, clock)
    record(db, job, outcome, code, detail, started, utcnow(), int((clock() - begin) * 1000))
    return job
