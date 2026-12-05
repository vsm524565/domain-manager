"""Manual HTTPS-origin/loopback-HTTP access, with private config audit/rollback.

No host, DNS, proxy, certificate or database changes. Run as the instance
owner with serve stopped. Config backups retain the previous exact bytes.
"""

import copy
import json
import os
from pathlib import Path
import stat
from urllib.parse import urlsplit
import uuid

from . import config, hostnames, migrations
from .store import utcnow

MAX_CONFIG = 64 * 1024
MAX_AUDIT = 1024 * 1024


def canonical_origin(value):
    try:
        if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
            raise ValueError
        parsed = urlsplit(value)
        name, problem = hostnames.normalize(parsed.hostname)
        port = parsed.port
        if (parsed.scheme != "https" or problem or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or port is not None and not 1 <= port <= 65535):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise config.ConfigError("Proxy origin must be an HTTPS hostname origin, without credentials, path, query or fragment") from None
    host = name if port in (None, 443) else f"{name}:{port}"
    return "https://" + host, host


def build(state_dir, origin, port=9443, address="127.0.0.1"):
    if address != "127.0.0.1":
        raise config.ConfigError("Reverse-proxy HTTP must bind only to 127.0.0.1")
    origin, host = canonical_origin(origin)
    config.check_port(port)
    return {"version": 2, "access_mode": "reverse_proxy", "state_dir": str(state_dir),
            "address": address, "port": port, "origin": origin, "host": host,
            "tls": {"mode": "proxy_managed", "cert": None, "key": None,
                    "subject_alt_names": [], "not_after": None}, "trusted_proxies": []}


def validate(data):
    if not isinstance(data.get("state_dir"), str) or not Path(data["state_dir"]).is_absolute():
        raise config.ConfigError("Reverse-proxy state directory must be absolute")
    expected = build(data.get("state_dir"), data.get("origin"), data.get("port"), data.get("address"))
    if (data.get("access_mode") != "reverse_proxy" or data.get("origin") != expected["origin"]
            or data.get("host") != expected["host"] or data.get("tls") != expected["tls"]
            or data.get("trusted_proxies") != []):
        raise config.ConfigError("Reverse-proxy configuration is inconsistent")
    return data


def enabled(data):
    return data.get("version") == 2 and data.get("access_mode") == "reverse_proxy"


def _private_read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size > MAX_CONFIG):
            raise config.ConfigError("Access configuration must be a private regular file owned by the startup user")
        raw = handle.read(MAX_CONFIG + 1)
    if len(raw) > MAX_CONFIG:
        raise config.ConfigError("Access configuration is too large")
    return raw


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _backup_dir(state):
    folder = state / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != os.geteuid() or folder.stat().st_mode & 0o077:
        raise config.ConfigError("Access backup directory must be private and owned by the startup user")
    return folder


def _backup(state, raw, change_id):
    folder = _backup_dir(state)
    path = folder / ("access-" + change_id + ".json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    if _private_read(path) != raw:
        raise config.ConfigError("Access backup verification failed")
    _sync_directory(folder)
    return path


def _audit_fd(state):
    fd = os.open(state / "access-audit.jsonl", os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size > MAX_AUDIT):
            raise config.ConfigError("Access audit must be a bounded private regular file owned by the startup user")
        raw = os.read(fd, MAX_AUDIT + 1)
        if raw and not raw.endswith(b"\n"):
            raise ValueError
        for line in raw.splitlines():
            entry = json.loads(line)
            if not isinstance(entry, dict) or entry.get("event") not in ("prepare", "applied"):
                raise ValueError
    except (ValueError, UnicodeError):
        os.close(fd)
        raise config.ConfigError("Access audit is incomplete or invalid; preserve and inspect it before another change") from None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _record(fd, raw):
    remaining = memoryview(raw)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError("access audit write failed")
        remaining = remaining[written:]
    os.fsync(fd)


def _replace(state, data):
    # A fresh exclusive temporary file never follows a stale symlink.
    path = state / (".access-config-" + str(uuid.uuid4()) + ".tmp")
    raw = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(path, state / config.CONFIG_NAME)
        _sync_directory(state)
    finally:
        path.unlink(missing_ok=True)


def configure(state_dir, *, origin=None, port=9443, restore_from=None):
    """(changed, verified backup). Audit prepare precedes the atomic write.

    A crash can leave prepare without applied: inspect the current validated
    config; rerunning the same target is a no-op. Backups/state are never deleted.
    """
    state = Path(state_dir).resolve()
    if not state.is_dir() or state.stat().st_uid != os.geteuid() or state.stat().st_mode & 0o077:
        raise config.ConfigError("Run configure-access as the startup user owning the private state directory")
    with migrations.instance_lock(state, exclusive=True):
        before_raw = _private_read(state / config.CONFIG_NAME)
        before = config.validate(json.loads(before_raw))
        if restore_from is not None:
            path = Path(restore_from).absolute()
            if path.parent != _backup_dir(state) or not path.name.startswith("access-") or path.suffix != ".json":
                raise config.ConfigError("Restore only from this instance's private access backup directory")
            after = config.validate(json.loads(_private_read(path)))
            if Path(after.get("state_dir", "")).resolve() != state:
                raise config.ConfigError("Access backup belongs to another instance")
        else:
            after = {**copy.deepcopy(before), **build(state, origin, port)}
        if before == after:
            return False, None
        change_id = str(uuid.uuid4())
        summary = {"id": change_id, "at": utcnow(), "actor_uid": os.geteuid(),
                   "operation": "restore" if restore_from is not None else "configure",
                   "before_origin": before["origin"], "after_origin": after["origin"]}
        prepare = (json.dumps({**summary, "event": "prepare"}, sort_keys=True) + "\n").encode()
        applied = (json.dumps({**summary, "event": "applied"}, sort_keys=True) + "\n").encode()
        fd = _audit_fd(state)
        try:
            if os.fstat(fd).st_size + len(prepare) + len(applied) > MAX_AUDIT:
                raise config.ConfigError("Access audit is full; archive it privately before another change")
            backup = _backup(state, before_raw, change_id)
            _record(fd, prepare)
            _sync_directory(state)
            _replace(state, after)
            _record(fd, applied)
        finally:
            os.close(fd)
        return True, backup
