"""Durable notification outbox (docs/api-contract.md §6.3).

Rows are written in the same transaction as the incident change that causes
them. Each row is bound at queue time to its channel, destination (masked
copy) and credential version; later channel edits never retarget it.
"""

import time
import uuid

from .store import utcnow

TEXTS = {
    "opened": "Domain Manager: {hostname} {check} check is FAILING ({code}).",
    "recovered": "Domain Manager: {hostname} {check} check RECOVERED.",
    "test": "Domain Manager test message. If you can read this, the channel works.",
}


def _insert(tx, kind, event, channel, body, incident_id=None, site_id=None, generation=None, now=None):
    now_epoch = time.time() if now is None else now
    notification_id = str(uuid.uuid4())
    tx.execute(
        "INSERT OR IGNORE INTO notifications (notification_id, kind, event, incident_id, site_id, generation,"
        " channel_id, credential_version, destination_masked, body, state, next_attempt_at, created_at,"
        " created_epoch) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
        (notification_id, kind, event, incident_id, site_id, generation, channel["channel_id"],
         channel["credential_version"], channel["destination_masked"], body, now_epoch, utcnow(), now_epoch))
    return notification_id


def enqueue_incident(tx, incident, event, hostname, now=None):
    """One notification per enabled channel; unique per (incident, event, channel)."""
    body = TEXTS[event].format(hostname=hostname, check=incident["check_name"], code=incident["last_code"])
    for channel in tx.execute("SELECT * FROM channels WHERE enabled = 1").fetchall():
        _insert(tx, "incident", event, channel, body, incident["incident_id"], incident["site_id"],
                incident["generation"], now)


def enqueue_test(tx, channel, now=None):
    return _insert(tx, "test", "test", channel, TEXTS["test"], now=now)


def suppress_site(tx, site_id, check=None):
    """Stop: no further attempt for any of the site's notifications.
    Never handed off -> suppressed. unknown -> evidence kept, retry cancelled.
    sending (claimed before the stop) -> may complete, never retried."""
    now = utcnow()
    condition, args = "site_id = ?", [site_id]
    if check is not None:
        condition += " AND incident_id IN (SELECT incident_id FROM incidents WHERE site_id=? AND check_name=?)"
        args += [site_id, check]
    tx.execute("UPDATE notifications SET state = 'suppressed', suppressed_at = ?, next_attempt_at = NULL,"
               " finished_at = ?, last_code = 'site_stopped'"
               f" WHERE {condition} AND state IN ('pending', 'retrying')", [now, now] + args)
    tx.execute("UPDATE notifications SET retry_cancelled = 1, suppressed_at = ?, next_attempt_at = NULL"
               f" WHERE {condition} AND state = 'unknown' AND next_attempt_at IS NOT NULL", [now] + args)
    tx.execute(f"UPDATE notifications SET suppressed_at = ? WHERE {condition} AND state = 'sending'"
               " AND suppressed_at IS NULL", [now] + args)
