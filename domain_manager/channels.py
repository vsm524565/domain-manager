"""Notification channels and their credentials.

Credentials live only in <state>/secrets.json (0600, atomic replace, under an
flock), keyed by channel and credential version, so a queued notification
keeps the exact credentials it was bound to. The database holds the masked
destination and a token fingerprint. Nothing here returns or logs a token or
a full destination.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path

from .store import utcnow

SECRETS = "secrets.json"
TOKEN_RE = re.compile(r"[0-9]{5,15}:[A-Za-z0-9_-]{30,64}")
CHAT_RE = re.compile(r"-?[0-9]{1,20}")
LABEL_RE = re.compile(r"[\w .,:()/-]{1,40}")
MAX_SECRET_BYTES = 1024 * 1024


class CredentialsUnavailable(ValueError):
    """A private store cannot be trusted; never includes its contents."""


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CredentialsUnavailable("credential store is invalid")
        result[key] = value
    return result


def mask(chat_id):
    digits = chat_id.lstrip("-")
    return "***" + (digits[-4:] if len(digits) > 4 else "")


def fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()[-8:]


def check_credentials(token, chat_id):
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise ValueError("the bot token does not look like a Telegram bot token")
    if (not isinstance(chat_id, str) or not CHAT_RE.fullmatch(chat_id)
            or str(int(chat_id)) != chat_id or not -(2**63) <= int(chat_id) < 2**63 or int(chat_id) == 0):
        raise ValueError("the chat ID must be a number such as -1001234567890")


@contextlib.contextmanager
def _locked(state_dir):
    fd = os.open(Path(state_dir) / ".secrets.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read(state_dir):
    path = Path(state_dir) / SECRETS
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"channels": {}}
    except OSError:
        raise CredentialsUnavailable("credential store is unreadable") from None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077
                    or info.st_uid != os.geteuid() or info.st_size > MAX_SECRET_BYTES):
                raise CredentialsUnavailable("credential store has unsafe ownership, type or size")
            raw = handle.read(MAX_SECRET_BYTES + 1)
        if len(raw) > MAX_SECRET_BYTES:
            raise CredentialsUnavailable("credential store is too large")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(data, dict) or set(data) != {"channels"} or not isinstance(data["channels"], dict):
            raise ValueError
        for cid, versions in data["channels"].items():
            if str(uuid.UUID(cid)) != cid or not isinstance(versions, dict):
                raise ValueError
            for version, entry in versions.items():
                if (not re.fullmatch(r"[1-9][0-9]{0,8}", version) or not isinstance(entry, dict)
                        or set(entry) != {"token", "chat_id"}):
                    raise ValueError
                check_credentials(entry["token"], entry["chat_id"])
        return data
    except CredentialsUnavailable:
        raise
    except (ValueError, TypeError, AttributeError, UnicodeError, OSError, RecursionError):
        raise CredentialsUnavailable("credential store is invalid or unreadable") from None


def _write(state_dir, data):
    path = Path(state_dir) / SECRETS
    tmp = path.with_name(f".{SECRETS}.tmp")
    raw = json.dumps(data)
    if len(raw.encode("utf-8")) > MAX_SECRET_BYTES:
        raise CredentialsUnavailable("credential store is too large")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    fd = os.open(Path(state_dir), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def credentials(state_dir, channel_id, version):
    """(token, chat_id) for that exact version, or None."""
    entry = _read(state_dir)["channels"].get(channel_id, {}).get(str(version))
    return (entry["token"], entry["chat_id"]) if entry else None


def _audit(tx, op, channel_id, summary):
    tx.execute("INSERT INTO audit (at, actor, op, summary) VALUES (?, 'cli', ?, ?)",
               (utcnow(), op, json.dumps({"channel_id": channel_id, **summary}, sort_keys=True)))


def add(db, state_dir, label, token, chat_id, enabled=True):
    check_credentials(token, chat_id)
    if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
        raise ValueError("label: 1-40 letters, digits, spaces or . , : ( ) / -")
    channel_id, now = str(uuid.uuid4()), utcnow()
    with _locked(state_dir):
        data = _read(state_dir)
        with db.write() as tx:
            insert(tx, channel_id, label, token, chat_id, enabled, now)
            _audit(tx, "channel.add", channel_id, {"destination": mask(chat_id), "enabled": bool(enabled)})
            data["channels"][channel_id] = {"1": {"token": token, "chat_id": chat_id}}
            _write(state_dir, data)
    return channel_id


def insert(tx, channel_id, label, token, chat_id, enabled, now):
    tx.execute("INSERT INTO channels (channel_id, kind, label, destination_masked, token_fingerprint,"
               " credential_version, enabled, revision, created_at, updated_at)"
               " VALUES (?, 'telegram', ?, ?, ?, 1, ?, 1, ?, ?)",
               (channel_id, label, mask(chat_id), fingerprint(token), int(enabled), now, now))


def rotate(db, state_dir, channel_id, token, chat_id):
    """New credential version; earlier versions stay for messages bound to them."""
    check_credentials(token, chat_id)
    with _locked(state_dir):
        # Version allocation and file publication share the lock and database
        # transaction. A concurrent rotation must never overwrite credentials
        # already bound to a queued message. A failed commit may leave only an
        # unused future version in the file, never a dangling committed version.
        with db.write() as tx:
            row = tx.execute("SELECT credential_version FROM channels WHERE channel_id = ?", (channel_id,)).fetchone()
            if row is None:
                raise ValueError("no such channel")
            version = row["credential_version"] + 1
            data = _read(state_dir)
            data["channels"].setdefault(channel_id, {})[str(version)] = {"token": token, "chat_id": chat_id}
            _write(state_dir, data)
            tx.execute("UPDATE channels SET credential_version = ?, destination_masked = ?, token_fingerprint = ?,"
                       " needs_attention = 0, consecutive_failures = 0, backoff_until = 0, revision = revision + 1,"
                       " updated_at = ? WHERE channel_id = ?",
                       (version, mask(chat_id), fingerprint(token), utcnow(), channel_id))
            _audit(tx, "channel.rotate", channel_id, {"credential_version": version, "destination": mask(chat_id)})
    return version


def set_enabled(tx, channel_id, enabled):
    tx.execute("UPDATE channels SET enabled = ?, revision = revision + 1, updated_at = ? WHERE channel_id = ?",
               (int(enabled), utcnow(), channel_id))


def payload(row):
    return {"channel_id": row["channel_id"], "kind": row["kind"], "label": row["label"],
            "destination_masked": row["destination_masked"], "enabled": bool(row["enabled"]),
            "revision": row["revision"], "needs_attention": bool(row["needs_attention"]),
            "backoff_until": _epoch_iso(row["backoff_until"]),
            "created_at": row["created_at"], "updated_at": row["updated_at"]}


def _epoch_iso(value):
    if not value:
        return None
    import datetime as dt
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
