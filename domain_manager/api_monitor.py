"""Monitoring endpoints (docs/api-contract.md §6.4), mixed into api.App."""

import json
import uuid

from . import channels, jsonbody, outbox, sites, views, views_monitor
from .errors import ApiError
from .store import utcnow

ID = r"(?P<item_id>[^/]+)"
SITE = r"(?P<site_id>[^/]+)"
ROUTES = [
    (r"/runtime", {"GET": "runtime"}),
    (rf"/sites/{SITE}/status", {"GET": "site_status"}),
    (rf"/sites/{SITE}/results", {"GET": "site_results"}),
    (r"/incidents", {"GET": "list_incidents"}),
    (rf"/channels/{ID}", {"PUT": "put_channel"}),
    (rf"/channels/{ID}/test", {"POST": "test_channel"}),
    (r"/notifications", {"GET": "list_notifications"}),
    (rf"/notifications/{ID}", {"GET": "get_notification"}),
]


def _uuid(value, code, message):
    try:
        parsed = str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        parsed = None
    if parsed != value:
        raise ApiError(404, code, message)
    return value


def _channel(tx, channel_id, expected):
    row = tx.execute("SELECT * FROM channels WHERE channel_id = ?", (channel_id,)).fetchone()
    if row is None:
        raise ApiError(404, "channel_not_found", "No such channel.")
    if row["revision"] != expected:
        raise ApiError(409, "stale_revision", "The channel changed since it was read.",
                       current_revision=row["revision"])
    return row


class MonitorMixin:
    def runtime(self, request):
        payload = views_monitor.runtime_view(self.db.read())
        payload["capabilities"] = self._capabilities()
        return self._ok(payload)

    def site_status(self, request):
        return self._ok(views_monitor.site_status(self.db.read(), self._site_id(request)))

    def site_results(self, request):
        return self._ok(views_monitor.results(self.db.read(), self._site_id(request), request.arg("check"),
                                              views.parse_limit(request.arg("limit")), request.arg("cursor")))

    def list_incidents(self, request):
        site_id = request.arg("site_id")
        if site_id is not None:
            site_id = _uuid(site_id, "site_not_found", "No such site.")
        return self._ok(views_monitor.incidents(self.db.read(), request.arg("state") or "all", site_id,
                                                views.parse_limit(request.arg("limit")), request.arg("cursor")))

    def list_channels(self, request):
        rows = self.db.read().execute("SELECT * FROM channels ORDER BY created_at, channel_id").fetchall()
        return self._ok({"channels": [channels.payload(r) for r in rows]})

    def put_channel(self, request):
        channel_id = _uuid(request.params["item_id"], "channel_not_found", "No such channel.")
        data = self._body(request, ("request_id", "expected_revision", "enabled"))
        jsonbody.request_id(data)
        expected = jsonbody.revision(data)
        if type(data["enabled"]) is not bool:
            raise jsonbody.BodyError(400, "invalid_request", "enabled must be true or false.")
        actor = request.session["username"]

        def apply(tx):
            row = _channel(tx, channel_id, expected)
            if bool(row["enabled"]) == data["enabled"]:
                raise ApiError(422, "no_changes", "The channel already has this setting.")
            channels.set_enabled(tx, channel_id, data["enabled"])
            tx.execute("INSERT INTO audit (at, actor, op, request_id, from_revision, to_revision, summary)"
                       " VALUES (?, ?, 'channel.update', ?, ?, ?, ?)",
                       (utcnow(), actor, data["request_id"], expected, expected + 1,
                        json.dumps({"channel_id": channel_id, "enabled": data["enabled"]}, sort_keys=True)))
            row = tx.execute("SELECT * FROM channels WHERE channel_id = ?", (channel_id,)).fetchone()
            return 200, {"channel": channels.payload(row)}

        return self._mutation(sites.mutate(self.db, actor=actor, op="channel.update", request_id=data["request_id"],
                                           site_id=channel_id, expected_revision=expected, raw=request.body,
                                           apply=apply))

    def test_channel(self, request):
        channel_id = _uuid(request.params["item_id"], "channel_not_found", "No such channel.")
        data = self._body(request, ("request_id", "expected_revision", "confirm"))
        jsonbody.request_id(data)
        expected = jsonbody.revision(data)
        actor = request.session["username"]

        def apply(tx):
            row = _channel(tx, channel_id, expected)
            if data["confirm"] != "send_test":
                raise ApiError(422, "invalid_fields", "Some fields are not valid.",
                               fields={"confirm": ['must be "send_test"']})
            if not row["enabled"]:
                raise ApiError(409, "channel_disabled", "The channel is disabled.")
            notification_id = outbox.enqueue_test(tx, row)
            tx.execute("INSERT INTO audit (at, actor, op, request_id, summary) VALUES (?, ?, 'channel.test', ?, ?)",
                       (utcnow(), actor, data["request_id"],
                        json.dumps({"channel_id": channel_id, "notification_id": notification_id}, sort_keys=True)))
            note = tx.execute("SELECT * FROM notifications WHERE notification_id = ?", (notification_id,)).fetchone()
            return 202, {"notification": views_monitor.notification_payload(note)}

        return self._mutation(sites.mutate(self.db, actor=actor, op="channel.test", request_id=data["request_id"],
                                           site_id=channel_id, expected_revision=expected, raw=request.body,
                                           apply=apply))

    def list_notifications(self, request):
        channel_id = request.arg("channel_id")
        if channel_id is not None:
            channel_id = _uuid(channel_id, "channel_not_found", "No such channel.")
        return self._ok(views_monitor.notifications(self.db.read(), request.arg("state"), channel_id,
                                                    request.arg("kind"), views.parse_limit(request.arg("limit")),
                                                    request.arg("cursor")))

    def get_notification(self, request):
        notification_id = _uuid(request.params["item_id"], "notification_not_found", "No such notification.")
        row = self.db.read().execute("SELECT * FROM notifications WHERE notification_id = ?",
                                     (notification_id,)).fetchone()
        if row is None:
            raise ApiError(404, "notification_not_found", "No such notification.")
        return self._ok({"notification": views_monitor.notification_payload(row)})
