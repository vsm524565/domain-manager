"""Read models for monitoring (docs/api-contract.md §6)."""

import json
import time
import datetime as dt

from . import probes, runtime, schedules
from .errors import ApiError
from .views import _decode_cursor, _encode_cursor


def result_payload(row):
    return {"result_id": row["result_id"], "site_id": row["site_id"], "check": row["check_name"],
            "scheduled_at": row["scheduled_at"], "started_at": row["started_at"],
            "finished_at": row["finished_at"], "latency_ms": row["latency_ms"], "outcome": row["outcome"],
            "code": row["code"], "detail": json.loads(row["detail"])}


def incident_payload(row):
    return {"incident_id": row["incident_id"], "site_id": row["site_id"], "hostname": row["hostname"],
            "check": row["check_name"], "state": row["state"], "opened_at": row["opened_at"],
            "resolved_at": row["resolved_at"], "resolution": row["resolution"], "last_code": row["last_code"]}


def notification_payload(row):
    return {"notification_id": row["notification_id"], "kind": row["kind"], "event": row["event"],
            "incident_id": row["incident_id"], "site_id": row["site_id"], "channel_id": row["channel_id"],
            "destination_masked": row["destination_masked"], "state": row["state"], "attempts": row["attempts"],
            "possible_duplicate": bool(row["possible_duplicate"]), "retry_cancelled": bool(row["retry_cancelled"]),
            "created_at": row["created_at"], "handed_off_at": row["handed_off_at"],
            "finished_at": row["finished_at"], "last_code": row["last_code"]}


INCIDENT_SQL = "SELECT i.*, s.hostname FROM incidents i JOIN sites s ON s.site_id = i.site_id"


def _page(rows, limit, key):
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, (_encode_cursor([rows[-1][key]]) if more else None)


def runtime_view(conn, now=None):
    return {"monitoring_enabled": runtime.monitoring_enabled(conn), "components": runtime.components(conn, now),
            "checks": dict(probes.SUPPORT), "channels": runtime.channel_counts(conn),
            "capabilities": runtime.capabilities(conn, now)}


def _freshness(conn, site, check, last, now, zone, engine_alive):
    if site["state"] != "active":
        return "stopped"
    if not check["enabled"]:
        return "disabled"
    if probes.SUPPORT[check["name"]] != "implemented":
        return "unsupported"
    if not engine_alive:
        return "unavailable"
    if last is None:
        return "pending"
    newest = conn.execute("SELECT state,scheduled_at FROM jobs WHERE site_id=? AND check_name=? AND generation=?"
                          " ORDER BY scheduled_at DESC,job_id DESC LIMIT 1",
                          (site["site_id"], check["name"], site["generation"])).fetchone()
    if newest and newest["scheduled_at"] > last["scheduled_at"]:
        return "pending" if newest["state"] in ("queued", "running") else "stale"
    try:
        finished = dt.datetime.fromisoformat(last["finished_at"].replace("Z", "+00:00")).timestamp()
        previous = dt.datetime.fromisoformat(last["scheduled_at"].replace("Z", "+00:00"))
        if finished > now + 5 or previous.timestamp() > now + 5:
            return "future"
        next_due = schedules.next_runs(schedules.compile_cron(check["schedule"]), zone, previous, 1)
        return "stale" if next_due and next_due[0].timestamp() <= now - 30 else "fresh"
    except (ValueError, TypeError, OverflowError, OSError):
        return "unavailable"


def site_status(conn, site_id, now=None):
    site = conn.execute("SELECT * FROM sites WHERE site_id = ?", (site_id,)).fetchone()
    if site is None:
        raise ApiError(404, "site_not_found", "No such site.")
    zone = schedules.timezone(site["timezone"])
    now = time.time() if now is None else now
    parts = runtime.components(conn, now)
    engine_alive = (runtime.monitoring_enabled(conn) and
                    all(parts[name]["state"] == "alive" for name in ("scheduler", "checker")))
    checks = {}
    for row in conn.execute("SELECT * FROM checks WHERE site_id = ?", (site_id,)):
        last = conn.execute("SELECT * FROM results WHERE site_id = ? AND check_name = ? AND generation = ?"
                            " AND scheduled_at=(SELECT last_applied_at FROM check_state"
                            " WHERE site_id=? AND check_name=?)"
                            " ORDER BY scheduled_at DESC, result_id DESC LIMIT 1",
                            (site_id, row["name"], site["generation"], site_id, row["name"])).fetchone()
        incident = conn.execute(INCIDENT_SQL + " WHERE i.site_id = ? AND i.check_name = ? AND i.state = 'open'",
                                (site_id, row["name"])).fetchone()
        next_run = None
        if (engine_alive and site["state"] == "active" and row["enabled"]
                and probes.SUPPORT[row["name"]] == "implemented"):
            runs = schedules.next_runs(schedules.compile_cron(row["schedule"]), zone,
                                       dt.datetime.fromtimestamp(now, dt.timezone.utc), 1)
            next_run = runs[0].astimezone(zone).isoformat() if runs else None
        checks[row["name"]] = {"support": probes.SUPPORT[row["name"]], "enabled": bool(row["enabled"]),
                               "freshness": _freshness(conn, site, row, last, now, zone, engine_alive),
                               "last_result": result_payload(last) if last else None,
                               "open_incident": incident_payload(incident) if incident else None,
                               "next_run": next_run}
    return {"site_id": site_id, "state": site["state"], "generation": site["generation"],
            "checks": {name: checks[name] for name in schedules.CHECKS if name in checks}}


def results(conn, site_id, check, limit, cursor):
    if conn.execute("SELECT 1 FROM sites WHERE site_id = ?", (site_id,)).fetchone() is None:
        raise ApiError(404, "site_not_found", "No such site.")
    sql, args = "SELECT * FROM results WHERE site_id = ?", [site_id]
    if check is not None:
        if check not in schedules.CHECKS:
            raise ApiError(400, "invalid_request", "Unknown check.")
        sql += " AND check_name = ?"
        args.append(check)
    if cursor:
        sql += " AND result_id < ?"
        args.append(_decode_cursor(cursor, (int,))[0])
    rows = conn.execute(sql + " ORDER BY result_id DESC LIMIT ?", (*args, limit + 1)).fetchall()
    rows, nxt = _page(rows, limit, "result_id")
    return {"results": [result_payload(r) for r in rows], "next_cursor": nxt}


def incidents(conn, state, site_id, limit, cursor):
    if state not in ("open", "resolved", "all"):
        raise ApiError(400, "invalid_request", "state must be open, resolved or all.")
    sql, args = INCIDENT_SQL.replace("SELECT i.*", "SELECT i.rowid AS rid, i.*") + " WHERE 1 = 1", []
    if state != "all":
        sql += " AND i.state = ?"
        args.append(state)
    if site_id:
        sql += " AND i.site_id = ?"
        args.append(site_id)
    if cursor:
        sql += " AND i.rowid < ?"
        args.append(_decode_cursor(cursor, (int,))[0])
    rows = conn.execute(sql + " ORDER BY i.rowid DESC LIMIT ?", (*args, limit + 1)).fetchall()
    rows, nxt = _page(rows, limit, "rid")
    return {"incidents": [incident_payload(r) for r in rows], "next_cursor": nxt}


def notifications(conn, state, channel_id, kind, limit, cursor):
    sql, args = "SELECT rowid AS rid, * FROM notifications WHERE 1 = 1", []
    for column, value, allowed in (("state", state, ("pending", "sending", "sent", "retrying", "unknown", "dead",
                                                     "suppressed")),
                                   ("kind", kind, ("incident", "test")), ("channel_id", channel_id, None)):
        if value is None:
            continue
        if allowed is not None and value not in allowed:
            raise ApiError(400, "invalid_request", f"Unknown {column}.")
        sql += f" AND {column} = ?"
        args.append(value)
    if cursor:
        sql += " AND rowid < ?"
        args.append(_decode_cursor(cursor, (int,))[0])
    rows = conn.execute(sql + " ORDER BY rowid DESC LIMIT ?", (*args, limit + 1)).fetchall()
    rows, nxt = _page(rows, limit, "rid")
    return {"notifications": [notification_payload(r) for r in rows], "next_cursor": nxt}
