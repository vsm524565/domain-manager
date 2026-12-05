"""Site mutations: create, schedule edit, stop, restore (api-contract.md §3).

Each mutation is one transaction that evaluates, in order: request-ID
replay, existence, revision, state and validation, then applies, bumps the
revision, writes one audit event and stores the exact response. Only
successful responses are stored; errors roll back and are not stored.
"""

import datetime
import hashlib
import json
import uuid

from . import hostnames, incidents, outbox, schedules
from .scheduler import iso_precise
from .errors import ApiError, encode
from .store import utcnow
from .views import site_payload

REASON_MAX = 200


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def valid_site_id(value):
    """Canonical lowercase UUID string or None (unknown ids are just 'not found')."""
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    return str(parsed) if str(parsed) == value else None


def mutate(db, *, actor, op, request_id, site_id, expected_revision, raw, apply):
    """(status, body bytes, replayed). `apply(tx)` returns (status, payload) or raises ApiError."""
    digest = hashlib.sha256(raw).hexdigest()
    with db.write() as tx:
        earlier = tx.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,)).fetchone()
        if earlier is not None:
            same = (earlier["actor"], earlier["op"], earlier["site_id"], earlier["digest"],
                    earlier["expected_revision"]) == (actor, op, site_id, digest, expected_revision)
            if not same:
                raise ApiError(409, "request_reused",
                               "This request_id was already used for a different request.")
            return earlier["status"], bytes(earlier["body"]), True
        status, payload = apply(tx)
        body = encode(payload)
        tx.execute("INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (request_id, actor, op, site_id, digest, expected_revision, status, body, utcnow()))
    return status, body, False


def _load(tx, site_id, expected_revision):
    row = tx.execute("SELECT * FROM sites WHERE site_id = ?", (site_id,)).fetchone()
    if row is None:
        raise ApiError(404, "site_not_found", "No such site.")
    if row["revision"] != expected_revision:
        raise ApiError(409, "stale_revision", "The site changed since it was read.",
                       current_revision=row["revision"])
    return row


def _audit(tx, actor, op, site_id, request_id, before, after, summary):
    tx.execute("INSERT INTO audit (at, actor, op, site_id, request_id, from_revision, to_revision,"
               " summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (utcnow(), actor, op, site_id, request_id, before, after,
                json.dumps(summary, sort_keys=True)))


def _checks_and_zone(data, errors, default_checks):
    zone = data.get("timezone", "UTC")
    try:
        schedules.timezone(zone)
    except schedules.ScheduleError as error:
        errors.setdefault("timezone", []).append(str(error))
        zone = None
    checks = None
    if zone is not None:
        raw = data["checks"] if "checks" in data else default_checks
        checks = schedules.validate_checks(raw, zone, errors)
    return zone, checks


def _write_checks(tx, site_id, checks):
    tx.execute("DELETE FROM checks WHERE site_id = ?", (site_id,))
    for name in schedules.CHECKS:
        tx.execute("INSERT INTO checks VALUES (?, ?, ?, ?)",
                   (site_id, name, int(checks[name]["enabled"]), checks[name]["schedule"]))


def create(db, actor, data, raw):
    request_id = data["request_id"]

    def apply(tx):
        errors = {}
        hostname, problem = hostnames.normalize(data.get("hostname"))
        if problem:
            errors["hostname"] = [problem]
        zone, checks = _checks_and_zone(data, errors, schedules.defaults())
        if errors:
            raise ApiError(422, "invalid_fields", "Some fields are not valid.", fields=errors)
        existing = tx.execute("SELECT site_id FROM sites WHERE hostname = ?", (hostname,)).fetchone()
        if existing is not None:
            raise ApiError(409, "hostname_exists", f"{hostname} is already a site.")
        site_id, now = str(uuid.uuid4()), utcnow()
        tx.execute("INSERT INTO sites (site_id, hostname, state, timezone, revision, created_at, updated_at,"
                   " stopped_at) VALUES (?, ?, 'active', ?, 1, ?, ?, NULL)",
                   (site_id, hostname, zone, now, now))
        _write_checks(tx, site_id, checks)
        incidents.start_watermarks(tx, site_id, schedules.CHECKS, iso_precise(_now()))
        _audit(tx, actor, "site.create", site_id, request_id, None, 1,
               {"hostname": hostname, "timezone": zone})
        return 201, {"site": site_payload(tx, site_id)}

    return mutate(db, actor=actor, op="site.create", request_id=request_id, site_id=None,
                  expected_revision=None, raw=raw, apply=apply)


def update_schedules(db, actor, site_id, data, raw):
    request_id, expected = data["request_id"], data["expected_revision"]

    def apply(tx):
        row = _load(tx, site_id, expected)
        errors = {}
        if "timezone" not in data or "checks" not in data:
            errors["checks"] = ["timezone and all six checks are required"]
            raise ApiError(422, "invalid_fields", "Some fields are not valid.", fields=errors)
        zone, checks = _checks_and_zone(data, errors, None)
        if errors:
            raise ApiError(422, "invalid_fields", "Some fields are not valid.", fields=errors)
        saved = {r["name"]: {"enabled": bool(r["enabled"]), "schedule": r["schedule"]}
                 for r in tx.execute("SELECT * FROM checks WHERE site_id = ?", (site_id,))}
        if zone == row["timezone"] and checks == saved:
            raise ApiError(422, "no_changes", "Nothing differs from the saved schedules.")
        revision = row["revision"] + 1
        tx.execute("UPDATE sites SET timezone = ?, revision = ?, updated_at = ? WHERE site_id = ?",
                   (zone, revision, utcnow(), site_id))
        _write_checks(tx, site_id, checks)
        for name in schedules.CHECKS:
            was, now_enabled = saved.get(name, {}).get("enabled"), checks[name]["enabled"]
            if was and not now_enabled:
                incidents.resolve_quietly(tx, site_id, "check_disabled", check=name)
                outbox.suppress_site(tx, site_id, check=name)
                tx.execute("UPDATE jobs SET state = 'discarded', finished_at = ?, lease_until = NULL"
                           " WHERE site_id = ? AND check_name = ? AND state IN ('queued', 'running')",
                           (utcnow(), site_id, name))
            elif now_enabled and not was:
                incidents.start_watermarks(tx, site_id, [name], iso_precise(_now()))
        changed = sorted(n for n in schedules.CHECKS if checks[n] != saved.get(n))
        summary = {"changed_checks": changed}
        if zone != row["timezone"]:
            summary["timezone"] = {"from": row["timezone"], "to": zone}
        _audit(tx, actor, "site.schedules", site_id, request_id, row["revision"], revision, summary)
        return 200, {"site": site_payload(tx, site_id)}

    return mutate(db, actor=actor, op="site.schedules", request_id=request_id, site_id=site_id,
                  expected_revision=expected, raw=raw, apply=apply)


def set_state(db, actor, site_id, data, raw, target):
    """target 'stopped' (stop) or 'active' (restore)."""
    op = "site.stop" if target == "stopped" else "site.restore"
    request_id, expected = data["request_id"], data["expected_revision"]

    def apply(tx):
        row = _load(tx, site_id, expected)
        if target == "stopped" and row["state"] == "stopped":
            raise ApiError(409, "already_stopped", "The site is already stopped.")
        if target == "active" and row["state"] == "active":
            raise ApiError(409, "not_stopped", "The site is not stopped.")
        reason = data.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > REASON_MAX
                                   or not reason.isprintable()):
            raise ApiError(422, "invalid_fields", "Some fields are not valid.",
                           fields={"reason": [f"at most {REASON_MAX} printable characters"]})
        revision, now = row["revision"] + 1, utcnow()
        tx.execute("UPDATE sites SET state = ?, revision = ?, updated_at = ?, stopped_at = ?,"
                   " generation = generation + 1 WHERE site_id = ?",
                   (target, revision, now, now if target == "stopped" else None, site_id))
        if target == "stopped":
            incidents.resolve_quietly(tx, site_id, "site_stopped")
            outbox.suppress_site(tx, site_id)
        else:
            incidents.start_watermarks(tx, site_id, schedules.CHECKS, iso_precise(_now()))
        summary = {"from": row["state"], "to": target}
        if reason:
            summary["reason"] = reason
        _audit(tx, actor, op, site_id, request_id, row["revision"], revision, summary)
        return 200, {"site": site_payload(tx, site_id)}

    return mutate(db, actor=actor, op=op, request_id=request_id, site_id=site_id,
                  expected_revision=expected, raw=raw, apply=apply)
