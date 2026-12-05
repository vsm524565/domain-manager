"""Authenticated write-only Telegram credential provisioning. Never sends."""

import json
import uuid
from pathlib import Path

from . import channels, jsonbody, sites
from .errors import ApiError
from .store import utcnow

ROUTES = [(r"/channels", {"GET": "list_channels", "POST": "create_channel"}),
          (r"/channels/(?P<item_id>[^/]+)/credentials", {"POST": "rotate_channel"})]


def _validate(data, create):
    errors = {}
    if create and (not isinstance(data["label"], str) or not channels.LABEL_RE.fullmatch(data["label"])):
        errors["label"] = ["Use 1–40 letters, digits, spaces or . , : ( ) / -."]
    try:
        channels.check_credentials(data["token"], data["chat_id"])
    except ValueError:
        errors["token"] = ["Enter a valid Telegram bot token and numeric chat ID."]
        errors["chat_id"] = ["Enter a valid Telegram bot token and numeric chat ID."]
    if create and not errors and (data["token"] in data["label"] or data["chat_id"] in data["label"]):
        errors["label"] = ["Choose a label without credentials or the destination ID."]
    if errors:
        raise ApiError(422, "invalid_fields", "Some fields are not valid.", fields=errors)


class ChannelCredentialsMixin:
    def create_channel(self, request):
        return self._credentials(request, create=True)

    def rotate_channel(self, request):
        return self._credentials(request, create=False)

    def _credentials(self, request, create):
        from .api_monitor import _channel, _uuid
        data = self._body(request, ("request_id", "label", "token", "chat_id") if create else
                          ("request_id", "expected_revision", "token", "chat_id"))
        jsonbody.request_id(data)
        expected = None if create else jsonbody.revision(data)
        channel_id = None if create else _uuid(request.params["item_id"], "channel_not_found", "No such channel.")
        actor, op = request.session["username"], "channel.add" if create else "channel.rotate"
        state_dir = Path(self.db.path).parent

        def apply(tx):
            nonlocal channel_id
            row = None if create else _channel(tx, channel_id, expected)
            _validate(data, create)
            if create:
                channel_id = str(uuid.uuid4())
                version = 1
                channels.insert(tx, channel_id, data["label"], data["token"], data["chat_id"], False, utcnow())
            else:
                version = row["credential_version"] + 1
                tx.execute("UPDATE channels SET credential_version=?,destination_masked=?,token_fingerprint=?,"
                           "needs_attention=0,consecutive_failures=0,backoff_until=0,revision=revision+1,updated_at=?"
                           " WHERE channel_id=?", (version, channels.mask(data["chat_id"]),
                           channels.fingerprint(data["token"]), utcnow(), channel_id))
            tx.execute("INSERT INTO audit(at,actor,op,request_id,from_revision,to_revision,summary) VALUES(?,?,?,?,?,?,?)",
                       (utcnow(), actor, op, data["request_id"], expected, 1 if create else expected + 1,
                        json.dumps({"channel_id": channel_id, "credential_version": version,
                                    "destination_masked": channels.mask(data["chat_id"])})))
            secrets = channels._read(state_dir)
            secrets["channels"].setdefault(channel_id, {})[str(version)] = {
                "token": data["token"], "chat_id": data["chat_id"]}
            channels._write(state_dir, secrets)  # durable before the DB references this version
            saved = tx.execute("SELECT * FROM channels WHERE channel_id=?", (channel_id,)).fetchone()
            return (201 if create else 200), {"channel": channels.payload(saved)}

        try:
            # All provisioning uses secrets -> SQLite lock order. Replay occurs
            # before reading or writing credentials, so a lost answer is safe.
            with channels._locked(state_dir):
                return self._mutation(sites.mutate(self.db, actor=actor, op=op,
                                      request_id=data["request_id"], site_id=channel_id,
                                      expected_revision=expected, raw=request.body, apply=apply))
        except (channels.CredentialsUnavailable, OSError):
            raise ApiError(503, "credentials_unavailable", "Credential storage is unavailable; retry the same request.") from None
