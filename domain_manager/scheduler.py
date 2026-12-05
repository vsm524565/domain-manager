"""Scheduler tick and retention (docs/architecture.md, Monitoring runtime).

Each tick, for every active site and enabled check: due slots in
(watermark, now] are computed; only the newest slot within CATCH_UP becomes a
job (unique per site, check and scheduled UTC minute); older slots are
counted as skipped. The watermark then moves to now.
"""

import datetime as dt

from . import schedules, probes
from .store import utcnow

CATCH_UP = dt.timedelta(minutes=10)
SKIP_COUNT_CAP = 10080
UTC = dt.timezone.utc
RETENTION = {"results": 30, "incidents": 90, "jobs": 2}   # days
PRUNE_BATCH = 1000


def iso(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_precise(moment):
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse(text):
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def _due(cron, zone, watermark, now):
    """(newest slot within CATCH_UP or None, number of older skipped slots)."""
    recent_from = max(watermark, now - CATCH_UP)
    recent = [r for r in schedules.next_runs(cron, zone, recent_from, 11) if r <= now]
    skipped = 0
    if watermark < now - CATCH_UP:
        older = schedules.next_runs(cron, zone, watermark, SKIP_COUNT_CAP)
        skipped = sum(1 for r in older if r <= now - CATCH_UP)
    return (recent[-1] if recent else None), skipped


def tick(db, now=None):
    """Returns the number of new jobs."""
    now = now or dt.datetime.now(UTC)
    created = 0
    with db.write() as tx:
        from .runtime import monitoring_enabled
        if not monitoring_enabled(tx):
            return 0
        rows = tx.execute(
            "SELECT s.site_id, s.timezone, s.generation, c.name, c.schedule, cs.watermark"
            " FROM sites s JOIN checks c ON c.site_id = s.site_id"
            " LEFT JOIN check_state cs ON cs.site_id = s.site_id AND cs.check_name = c.name"
            " WHERE s.state = 'active' AND c.enabled = 1").fetchall()
        for row in rows:
            if probes.SUPPORT.get(row["name"]) != "implemented":
                continue
            if row["watermark"] is None:          # first sight (e.g. migrated sites): no backfill
                tx.execute("INSERT INTO check_state (site_id, check_name, watermark) VALUES (?, ?, ?)"
                           " ON CONFLICT (site_id, check_name) DO UPDATE SET watermark = excluded.watermark",
                           (row["site_id"], row["name"], iso_precise(now)))
                continue
            zone = schedules.timezone(row["timezone"])
            slot, skipped = _due(schedules.compile_cron(row["schedule"]), zone, parse(row["watermark"]), now)
            if slot is not None:
                cursor = tx.execute(
                    "INSERT OR IGNORE INTO jobs (site_id, check_name, scheduled_at, generation, state, created_at)"
                    " VALUES (?, ?, ?, ?, 'queued', ?)",
                    (row["site_id"], row["name"], iso(slot), row["generation"], utcnow()))
                created += cursor.rowcount
            tx.execute("UPDATE check_state SET watermark = ?, skipped = skipped + ? WHERE site_id = ? AND check_name = ?",
                       (iso_precise(now), skipped, row["site_id"], row["name"]))
    return created


def prune(db, now=None):
    """Bounded deletion; rows still referenced are kept. Returns rows deleted."""
    now = now or dt.datetime.now(UTC)
    cut = {name: iso(now - dt.timedelta(days=days)) for name, days in RETENTION.items()}
    deleted = 0
    with db.write() as tx:
        deleted += tx.execute(
            "DELETE FROM results WHERE result_id IN (SELECT result_id FROM results WHERE finished_at < ?"
            " LIMIT ?)", (cut["results"], PRUNE_BATCH)).rowcount
        deleted += tx.execute(
            "DELETE FROM incidents WHERE incident_id IN (SELECT incident_id FROM incidents"
            " WHERE state = 'resolved' AND resolved_at < ? AND incident_id NOT IN"
            " (SELECT incident_id FROM notifications WHERE incident_id IS NOT NULL) LIMIT ?)",
            (cut["incidents"], max(0, PRUNE_BATCH - deleted))).rowcount
        deleted += tx.execute(
            "DELETE FROM jobs WHERE job_id IN (SELECT job_id FROM jobs WHERE state IN ('done', 'discarded')"
            " AND finished_at < ? AND job_id NOT IN (SELECT job_id FROM results WHERE job_id IS NOT NULL)"
            " LIMIT ?)", (cut["jobs"], max(0, PRUNE_BATCH - deleted))).rowcount
    return deleted
