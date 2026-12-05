"""Read models: site payloads, listing, audit, schedule views (api-contract.md §5)."""

import base64
import datetime as dt
import json

from . import schedules
from .errors import ApiError

MAX_LIMIT, DEFAULT_LIMIT = 200, 50


def site_payload(conn, site_id):
    row = conn.execute("SELECT * FROM sites WHERE site_id = ?", (site_id,)).fetchone()
    if row is None:
        return None
    checks = {r["name"]: {"enabled": bool(r["enabled"]), "schedule": r["schedule"]}
              for r in conn.execute("SELECT * FROM checks WHERE site_id = ?", (site_id,))}
    return {"site_id": row["site_id"], "hostname": row["hostname"], "state": row["state"],
            "revision": row["revision"], "timezone": row["timezone"],
            "checks": {name: checks[name] for name in schedules.CHECKS if name in checks},
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "stopped_at": row["stopped_at"]}


def parse_limit(value, default=DEFAULT_LIMIT, maximum=MAX_LIMIT):
    if value is None:
        return default
    if (not isinstance(value, str) or not value.isascii() or not value.isdigit()
            or len(value) > 3 or not 1 <= int(value) <= maximum):
        raise ApiError(400, "invalid_request", f"limit must be 1-{maximum}.")
    return int(value)


def _encode_cursor(values):
    return base64.urlsafe_b64encode(json.dumps(values).encode()).decode().rstrip("=")


def _decode_cursor(text, shape):
    try:
        if not isinstance(text, str) or len(text) > 2048:
            raise ValueError
        values = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        if not isinstance(values, list) or [type(v) for v in values] != list(shape):
            raise ValueError
        if any(type(v) is int and not 1 <= v <= 2**63 - 1 for v in values):
            raise ValueError
        return values
    except (ValueError, TypeError, UnicodeError):
        raise ApiError(400, "invalid_cursor", "The cursor is not valid.") from None


def list_sites(conn, state, limit, cursor):
    if state not in ("active", "stopped", "all"):
        raise ApiError(400, "invalid_request", "state must be active, stopped or all.")
    where, args = [], []
    if state != "all":
        where.append("state = ?")
        args.append(state)
    if cursor:
        hostname, site_id = _decode_cursor(cursor, (str, str))
        where.append("(hostname > ? OR (hostname = ? AND site_id > ?))")
        args += [hostname, hostname, site_id]
    sql = "SELECT site_id, hostname FROM sites"
    if where:
        sql += " WHERE " + " AND ".join(where)
    rows = conn.execute(sql + " ORDER BY hostname, site_id LIMIT ?", (*args, limit + 1)).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    sites = [site_payload(conn, r["site_id"]) for r in rows]
    nxt = _encode_cursor([rows[-1]["hostname"], rows[-1]["site_id"]]) if more else None
    return {"sites": sites, "next_cursor": nxt}


def audit_events(conn, site_id, limit, cursor):
    args = [site_id]
    sql = "SELECT * FROM audit WHERE site_id = ?"
    if cursor:
        (before,) = _decode_cursor(cursor, (int,))
        sql += " AND event_id < ?"
        args.append(before)
    rows = conn.execute(sql + " ORDER BY event_id DESC LIMIT ?", (*args, limit + 1)).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    events = [{"event_id": r["event_id"], "at": r["at"], "actor": r["actor"], "op": r["op"],
               "request_id": r["request_id"], "from_revision": r["from_revision"],
               "to_revision": r["to_revision"], "summary": json.loads(r["summary"])} for r in rows]
    return {"events": events, "next_cursor": _encode_cursor([rows[-1]["event_id"]]) if more else None}


def schedules_view(conn, site_id, count, now=None):
    site = site_payload(conn, site_id)
    if site is None:
        raise ApiError(404, "site_not_found", "No such site.")
    now = now or dt.datetime.now(dt.timezone.utc)
    zone = schedules.timezone(site["timezone"])
    checks = {}
    for name, entry in site["checks"].items():
        runs, empty = [], False
        if site["state"] == "active" and entry["enabled"]:
            cron = schedules.compile_cron(entry["schedule"])
            runs = [r.astimezone(zone).isoformat()
                    for r in schedules.next_runs(cron, zone, now, count)]
            empty = not runs
        checks[name] = {**entry, "next_runs": runs, "no_run_within_window": empty}
    return {"site_id": site_id, "state": site["state"], "revision": site["revision"],
            "timezone": site["timezone"], "checks": checks}
