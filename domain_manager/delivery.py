"""Delivery worker: claim (the in-flight cutoff), send, record.

claim(): the oldest due notification whose channel is enabled and not in
backoff, still valid for its site generation, is moved pending/retrying/
unknown-retry -> sending in one committed transaction before any network
activity, with an attempt row as evidence. finish(): applies the outcome:
sent | retrying (provably not sent, or rate limited) | unknown (one
possible-duplicate retry) | dead; per-channel backoff; a notification whose
site stopped while it was sending is never retried.
"""

import random
import time

from . import channels as channels_mod
from .store import utcnow
from .telegram import Outcome

MAX_ATTEMPTS = 6
SENDING_LEASE = 120
MAX_AGE = 24 * 3600
BACKOFF_BASE, BACKOFF_MAX = 30, 3600
DEFINITE_ATTENTION = ("unauthorized", "forbidden", "chat_not_found", "bad_request")


def backoff(failures):
    delay = min(BACKOFF_MAX, BACKOFF_BASE * 2 ** min(7, max(0, failures - 1)))
    return delay + random.uniform(0, delay * 0.1)


def _recover_stuck(tx, now):
    """A 'sending' row older than SENDING_LEASE means the process stopped
    mid-attempt: it may have been transmitted, so it becomes 'unknown' with
    the one possible-duplicate retry (none if already used or suppressed)."""
    for row in tx.execute("SELECT * FROM notifications WHERE state = 'sending'").fetchall():
        started = row["handed_off_at"]
        if started and _epoch(started) > now - SENDING_LEASE:
            continue
        retry = (not row["possible_duplicate"] and row["suppressed_at"] is None
                 and row["attempts"] < MAX_ATTEMPTS and now - row["created_epoch"] <= MAX_AGE)
        tx.execute("UPDATE notifications SET state = 'unknown', last_code = 'interrupted', next_attempt_at = ?,"
                   " retry_cancelled = ?, finished_at = ? WHERE notification_id = ?",
                   (now if retry else None, int(not retry),
                    None if retry else utcnow(), row["notification_id"]))
        tx.execute("UPDATE notification_attempts SET finished_at = ?, outcome = 'unknown', code = 'interrupted'"
                   " WHERE notification_id = ? AND n = ? AND finished_at IS NULL",
                   (utcnow(), row["notification_id"], row["attempts"]))


def _epoch(iso):
    import datetime as dt
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def claim(db, now=None, credential_available=None):
    now = time.time() if now is None else now
    with db.write() as tx:
        from .runtime import monitoring_enabled
        if not monitoring_enabled(tx):
            return None
        _recover_stuck(tx, now)
        rows = tx.execute(
            "SELECT n.*, c.enabled AS channel_enabled, c.backoff_until FROM notifications n"
            " JOIN channels c ON c.channel_id = n.channel_id"
            " WHERE n.suppressed_at IS NULL AND n.next_attempt_at IS NOT NULL AND n.next_attempt_at <= ?"
            " AND n.state IN ('pending', 'retrying', 'unknown') AND c.enabled = 1"
            " AND c.needs_attention = 0 AND c.backoff_until <= ?"
            " AND NOT EXISTS (SELECT 1 FROM notifications older WHERE older.channel_id = n.channel_id"
            " AND older.rowid != n.rowid AND (older.state = 'sending' OR"
            " (older.rowid < n.rowid AND older.credential_version = n.credential_version"
            " AND older.state IN ('pending', 'retrying', 'unknown')"
            " AND older.next_attempt_at IS NOT NULL AND older.suppressed_at IS NULL)))"
            " ORDER BY n.next_attempt_at, n.rowid LIMIT 20",
            (now, now)).fetchall()
        for row in rows:
            if not row["channel_enabled"] or row["backoff_until"] > now:
                continue
            if credential_available is not None and not credential_available(row):
                _attention(tx, row)
                continue                  # preserve queue and attempt count until repaired
            if now - row["created_epoch"] > MAX_AGE or row["attempts"] >= MAX_ATTEMPTS:
                # Preserve uncertainty about a previous hand-off; only cancel
                # its future retry. Never rewrite it as definitely not sent.
                state = "unknown" if row["state"] == "unknown" else "dead"
                tx.execute("UPDATE notifications SET state = ?, next_attempt_at = NULL, finished_at = ?,"
                           " retry_cancelled = ?, last_code = ? WHERE notification_id = ?",
                           (state, utcnow(), int(state == 'unknown'),
                            row["last_code"] if state == 'unknown' else 'exhausted', row["notification_id"]))
                continue
            if row["kind"] == "incident":
                site = tx.execute("SELECT state, generation FROM sites WHERE site_id = ?", (row["site_id"],)).fetchone()
                if site is None or site["state"] != "active" or site["generation"] != row["generation"]:
                    if row["state"] == "unknown":
                        tx.execute("UPDATE notifications SET retry_cancelled = 1, suppressed_at = ?,"
                                   " next_attempt_at = NULL WHERE notification_id = ?",
                                   (utcnow(), row["notification_id"]))
                    else:
                        tx.execute("UPDATE notifications SET state = 'suppressed', suppressed_at = ?, next_attempt_at = NULL,"
                                   " finished_at = ?, last_code = 'site_stopped' WHERE notification_id = ?",
                                   (utcnow(), utcnow(), row["notification_id"]))
                    continue
            duplicate = 1 if row["state"] == "unknown" else row["possible_duplicate"]
            attempt = row["attempts"] + 1
            tx.execute("UPDATE notifications SET state = 'sending', attempts = ?, possible_duplicate = ?,"
                       " next_attempt_at = NULL, handed_off_at = ? WHERE notification_id = ?",
                       (attempt, duplicate, utcnow(), row["notification_id"]))
            tx.execute("INSERT INTO notification_attempts (notification_id, n, started_at) VALUES (?, ?, ?)",
                       (row["notification_id"], attempt, utcnow()))
            return tx.execute("SELECT * FROM notifications WHERE notification_id = ?",
                              (row["notification_id"],)).fetchone()
    return None


def _channel_failure(tx, channel_id, now, until=None, version=None):
    row = tx.execute("SELECT consecutive_failures,credential_version FROM channels WHERE channel_id = ?",
                     (channel_id,)).fetchone()
    if version is not None and row["credential_version"] != version:
        return until if until is not None else now + backoff(1)
    failures = row["consecutive_failures"] + 1
    until = until if until is not None else now + backoff(failures)
    tx.execute("UPDATE channels SET consecutive_failures = ?, backoff_until = ? WHERE channel_id = ?",
               (failures, until, channel_id))
    return until


def _attention(tx, current):
    tx.execute("UPDATE channels SET needs_attention = 1 WHERE channel_id = ? AND credential_version = ?",
               (current["channel_id"], current["credential_version"]))


def finish(db, notification, outcome, now=None):
    """Record one attempt's outcome. Returns the notification's new state."""
    now = time.time() if now is None else now
    nid, stamp = notification["notification_id"], utcnow()
    attempt_outcome = {"sent": "sent", "not_sent": "not_sent", "refused": "refused"}.get(outcome.kind, "unknown")
    with db.write() as tx:
        current = tx.execute("SELECT * FROM notifications WHERE notification_id = ?", (nid,)).fetchone()
        if (current is None or current["state"] != "sending"
                or current["attempts"] != notification["attempts"]):
            return "stale"                 # a recovered/older sender owns no current attempt
        stopped = current["suppressed_at"] is not None
        tx.execute("UPDATE notification_attempts SET finished_at = ?, outcome = ?, code = ?"
                   " WHERE notification_id = ? AND n = ?", (stamp, attempt_outcome, outcome.code, nid, current["attempts"]))
        state, next_at, cancelled = None, None, current["retry_cancelled"]
        if outcome.kind == "sent":
            state = "sent"
            tx.execute("UPDATE channels SET consecutive_failures = 0, backoff_until = 0 WHERE channel_id = ?"
                       " AND credential_version = ?", (current["channel_id"], current["credential_version"]))
        elif current["possible_duplicate"]:
            # This was the single retry of an ambiguous hand-off. Failure of
            # this retry cannot disprove that the original message arrived.
            # Never turn it into a definite failure or retry it repeatedly.
            state, cancelled = "unknown", 1
            _channel_failure(tx, current["channel_id"], now,
                             now + outcome.retry_after if outcome.code == "rate_limited" else None,
                             current["credential_version"])
            if outcome.code in DEFINITE_ATTENTION:
                _attention(tx, current)
        elif outcome.kind == "refused" and outcome.code == "rate_limited":
            until = _channel_failure(tx, current["channel_id"], now, now + outcome.retry_after,
                                     current["credential_version"])
            exhausted = current["attempts"] >= MAX_ATTEMPTS or now - current["created_epoch"] > MAX_AGE
            state, next_at = (("suppressed", None) if stopped else
                              (("dead", None) if exhausted else ("retrying", until)))
        elif outcome.kind == "refused":
            state = "dead"
            if outcome.code in DEFINITE_ATTENTION:
                _attention(tx, current)
        elif outcome.kind == "not_sent":
            until = _channel_failure(tx, current["channel_id"], now, version=current["credential_version"])
            exhausted = current["attempts"] >= MAX_ATTEMPTS or now - current["created_epoch"] > MAX_AGE
            if stopped:
                state = "suppressed"
            elif exhausted:
                state = "dead"
            else:
                state, next_at = "retrying", until
        else:                                   # unknown: may have been delivered
            until = _channel_failure(tx, current["channel_id"], now, version=current["credential_version"])
            state = "unknown"
            if stopped:
                cancelled = 1
            elif (not current["possible_duplicate"] and current["attempts"] < MAX_ATTEMPTS
                  and now - current["created_epoch"] <= MAX_AGE):
                next_at = until                 # the one possible-duplicate retry
        final = next_at is None
        exhausted_retry = state == "dead" and (outcome.kind == "not_sent" or
                                                outcome.kind == "refused" and outcome.code == "rate_limited")
        code = "exhausted" if exhausted_retry else outcome.code
        tx.execute("UPDATE notifications SET state = ?, next_attempt_at = ?, retry_cancelled = ?, last_code = ?,"
                   " finished_at = ? WHERE notification_id = ?",
                   (state, next_at, cancelled, code, stamp if final else None, nid))
    return state


def deliver_one(db, state_dir, sender, now=None):
    """Claim, send with the bound credentials, record. Returns the new state or None."""
    secrets = channels_mod._read(state_dir)   # unreadable/corrupt => hold before any claim

    def available(row):
        nonlocal secrets
        if str(row["credential_version"]) not in secrets["channels"].get(row["channel_id"], {}):
            # A rotation can publish after the initial read and before claim.
            # Re-read under the DB transaction before declaring it missing.
            secrets = channels_mod._read(state_dir)
        return str(row["credential_version"]) in secrets["channels"].get(row["channel_id"], {})

    notification = claim(db, now, available)
    if notification is None:
        return None
    creds = secrets["channels"][notification["channel_id"]][str(notification["credential_version"])]
    try:
        outcome = sender.send(creds["token"], creds["chat_id"], notification["body"])
    except Exception:
        outcome = Outcome("unknown", "network")     # never store arbitrary exception text
    return finish(db, notification, outcome, now)
