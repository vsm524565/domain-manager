"""Incident transitions (docs/api-contract.md §6.2): two consecutive failing
results open, one ok resolves; results apply in scheduled_at order only."""

import uuid

from . import outbox
from .store import utcnow

OPEN_AFTER = 2


def _state(tx, site_id, check):
    row = tx.execute("SELECT * FROM check_state WHERE site_id = ? AND check_name = ?",
                     (site_id, check)).fetchone()
    if row is None:
        tx.execute("INSERT INTO check_state (site_id, check_name) VALUES (?, ?)", (site_id, check))
        row = tx.execute("SELECT * FROM check_state WHERE site_id = ? AND check_name = ?",
                         (site_id, check)).fetchone()
    return row


def open_incident(tx, site_id, check):
    return tx.execute("SELECT * FROM incidents WHERE site_id = ? AND check_name = ? AND state = 'open'",
                      (site_id, check)).fetchone()


def apply(tx, site, check, scheduled_at, outcome, code, now=None):
    """Apply one stored result. Returns the transition: None, 'opened' or 'recovered'."""
    if outcome == "unsupported":
        return None
    state = _state(tx, site["site_id"], check)
    if state["last_applied_at"] is not None and scheduled_at <= state["last_applied_at"]:
        return None                       # an older result arriving late changes nothing
    current = open_incident(tx, site["site_id"], check)
    transition = None
    if outcome in ("fail", "error"):
        failures = state["consecutive_fail"] + 1
        if current is not None:
            tx.execute("UPDATE incidents SET last_code = ? WHERE incident_id = ?", (code, current["incident_id"]))
        elif failures >= OPEN_AFTER:
            incident_id = str(uuid.uuid4())
            tx.execute("INSERT INTO incidents (incident_id, site_id, check_name, generation, state, opened_at,"
                       " opened_scheduled_at, last_code) VALUES (?, ?, ?, ?, 'open', ?, ?, ?)",
                       (incident_id, site["site_id"], check, site["generation"], utcnow(), scheduled_at, code))
            incident = tx.execute("SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)).fetchone()
            outbox.enqueue_incident(tx, incident, "opened", site["hostname"], now)
            transition = "opened"
    else:
        failures = 0
        if current is not None:
            tx.execute("UPDATE incidents SET state = 'resolved', resolved_at = ?, resolution = 'recovered'"
                       " WHERE incident_id = ?", (utcnow(), current["incident_id"]))
            outbox.enqueue_incident(tx, current, "recovered", site["hostname"], now)
            transition = "recovered"
    tx.execute("UPDATE check_state SET last_applied_at = ?, consecutive_fail = ? WHERE site_id = ? AND check_name = ?",
               (scheduled_at, failures, site["site_id"], check))
    return transition


def resolve_quietly(tx, site_id, resolution, check=None):
    """Stop or check disable: resolve without a message, reset counters."""
    args = [utcnow(), resolution, site_id]
    sql = ("UPDATE incidents SET state = 'resolved', resolved_at = ?, resolution = ?"
           " WHERE site_id = ? AND state = 'open'")
    reset = "UPDATE check_state SET consecutive_fail = 0 WHERE site_id = ?"
    if check is not None:
        sql += " AND check_name = ?"
        reset += " AND check_name = ?"
        args.append(check)
    tx.execute(sql, args)
    tx.execute(reset, [site_id] + ([check] if check else []))


def start_watermarks(tx, site_id, checks, when):
    """No backfill: scheduling starts at `when` (create, restore, re-enable)."""
    for check in checks:
        _state(tx, site_id, check)
        tx.execute("UPDATE check_state SET watermark = ?, consecutive_fail = 0, last_applied_at = NULL"
                   " WHERE site_id = ? AND check_name = ?",
                   (when, site_id, check))
