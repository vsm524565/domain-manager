"""Accounts, passwords, sessions and the login throttle.

Passwords: scrypt (hashlib), per-hash random salt, stored as
"scrypt$N$r$p$salt$hash" (base64). Sessions are stored server-side as the
SHA-256 of a random token, with a per-session CSRF token; idle and absolute
expiry; changing a password invalidates every session (session_version).
Nothing here logs or returns a password, hash or token except the new
session token handed to the caller once.
"""

import base64
import hashlib
import json
import hmac
import secrets
import threading
import time

from . import store as store_mod

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD, MAX_PASSWORD = 12, 1024
IDLE_SECONDS, ABSOLUTE_SECONDS = 30 * 60, 12 * 60 * 60
USERNAME_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789._-")


def _b64(data):
    return base64.b64encode(data).decode("ascii")


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R,
                            p=SCRYPT_P, maxmem=SCRYPT_MAXMEM, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password, encoded):
    try:
        scheme, n, r, p, salt, expected = encoded.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt),
                                n=int(n), r=int(r), p=int(p), maxmem=SCRYPT_MAXMEM, dklen=32)
        return hmac.compare_digest(digest, base64.b64decode(expected))
    except (ValueError, TypeError, UnicodeError):
        return False


# Verified against for unknown usernames, so both paths do the same work.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(24))


def check_username(username):
    if not isinstance(username, str) or not 1 <= len(username) <= 32 \
            or set(username) - USERNAME_CHARS or username[0] in ".-":
        raise ValueError("username: 1-32 of a-z, 0-9, '.', '_', '-', not starting with '.' or '-'")
    return username


def check_new_password(password):
    if not isinstance(password, str) or not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise ValueError(f"password must be {MIN_PASSWORD}-{MAX_PASSWORD} characters")
    if password != password.strip():
        raise ValueError("password must not start or end with whitespace")
    return password


def set_password(db, username, password, create=False):
    """Create the account or replace its password (invalidates sessions)."""
    check_username(username)
    check_new_password(password)
    encoded, now = hash_password(password), store_mod.utcnow()
    with db.write() as tx:
        row = tx.execute("SELECT username FROM users WHERE username = ?", (username,)).fetchone()
        if create and row is not None:
            raise ValueError(f"user {username} already exists")
        if not create and row is None:
            raise ValueError(f"user {username} does not exist")
        if row is None:
            tx.execute("INSERT INTO users (username, password_hash, created_at, password_changed_at)"
                       " VALUES (?, ?, ?, ?)", (username, encoded, now, now))
            op = "user.create"
        else:
            tx.execute("UPDATE users SET password_hash = ?, password_changed_at = ?,"
                       " session_version = session_version + 1 WHERE username = ?",
                       (encoded, now, username))
            tx.execute("DELETE FROM sessions WHERE username = ?", (username,))
            op = "user.password"
        tx.execute("INSERT INTO audit (at, actor, op, summary) VALUES (?, ?, ?, ?)",
                   (now, "cli", op, json.dumps({"username": username})))


def authenticate(db, username, password):
    """Username or None; always performs one scrypt verification."""
    if not isinstance(username, str) or not isinstance(password, str) or len(password) > MAX_PASSWORD:
        verify_password("x", _DUMMY_HASH)
        return None
    row = db.read().execute("SELECT password_hash FROM users WHERE username = ?",
                            (username,)).fetchone()
    ok = verify_password(password, row["password_hash"] if row else _DUMMY_HASH)
    return username if (ok and row is not None) else None


def _token_hash(token):
    return hashlib.sha256(token.encode("ascii", "replace")).hexdigest()


def create_session(db, username, now=None):
    """(token, csrf_token). The token is returned once and stored only as a hash."""
    now = time.time() if now is None else now
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    with db.write() as tx:
        version = tx.execute("SELECT session_version FROM users WHERE username = ?",
                             (username,)).fetchone()["session_version"]
        tx.execute("DELETE FROM sessions WHERE last_seen < ? OR created_at < ?",
                   (now - IDLE_SECONDS, now - ABSOLUTE_SECONDS))
        tx.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
                   (_token_hash(token), username, csrf, version, now, now))
    return token, csrf


def get_session(db, token, now=None):
    """{"username", "csrf_token"} for a live session (touching it), else None."""
    if not token or len(token) > 128:
        return None
    now = time.time() if now is None else now
    key = _token_hash(token)
    with db.write() as tx:
        row = tx.execute(
            "SELECT s.username, s.csrf_token, s.created_at, s.last_seen,"
            " s.session_version = u.session_version AS current"
            " FROM sessions s JOIN users u ON u.username = s.username WHERE s.token_hash = ?",
            (key,)).fetchone()
        if row is None:
            return None
        if not row["current"] or now - row["last_seen"] > IDLE_SECONDS \
                or now - row["created_at"] > ABSOLUTE_SECONDS:
            tx.execute("DELETE FROM sessions WHERE token_hash = ?", (key,))
            return None
        tx.execute("UPDATE sessions SET last_seen = ? WHERE token_hash = ?", (now, key))
    return {"username": row["username"], "csrf_token": row["csrf_token"]}


def revoke_session(db, token):
    with db.write() as tx:
        tx.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token or ""),))


def csrf_matches(session, value):
    return isinstance(value, str) and hmac.compare_digest(value.encode(), session["csrf_token"].encode())


class Throttle:
    """Failed sign-ins per key (client address, username): LIMIT per WINDOW,
    then wait until the oldest counted failure leaves the window.

    Memory is hard-bounded: at most MAX_KEYS keys, each holding at most LIMIT
    timestamps. retry_after() never inserts. failure() inserts only after
    dropping expired keys and, if still full, the least recently failed key
    that is NOT blocked; blocked keys are never evicted (that would lift a
    limit). If every stored key is blocked, the throttle is saturated and
    fails closed: keys it cannot track are refused until the earliest block
    expires. In-process state (resets on restart)."""

    LIMIT, WINDOW, MAX_KEYS = 5, 15 * 60, 10000

    def __init__(self, clock=time.monotonic, max_keys=None):
        self.clock, self.lock, self.failures = clock, threading.Lock(), {}
        self.max_keys = max_keys or self.MAX_KEYS
        self.saturated_until = 0.0

    def _live(self, key, now):
        times = self.failures.get(key)
        if times is None:
            return None
        times = [t for t in times if now - t < self.WINDOW]
        if times:
            self.failures[key] = times
        else:
            del self.failures[key]   # removal only; never an insertion
        return times or None

    def _wait(self, times, now):
        return int(self.WINDOW - (now - times[0])) + 1 if times and len(times) >= self.LIMIT else 0

    def retry_after(self, *keys):
        now = self.clock()
        with self.lock:
            waits = [self._wait(self._live(key, now), now) for key in keys]
            if now < self.saturated_until and any(key not in self.failures for key in keys):
                waits.append(int(self.saturated_until - now) + 1)
            return max(waits) if waits else 0

    def _make_room(self, now):
        """True when one more key fits; never evicts a blocked key."""
        if len(self.failures) < self.max_keys:
            return True
        for key in list(self.failures):
            self._live(key, now)
        if len(self.failures) < self.max_keys:
            return True
        unblocked = [k for k, v in self.failures.items() if len(v) < self.LIMIT]
        if unblocked:
            del self.failures[min(unblocked, key=lambda k: self.failures[k][-1])]
            return True
        self.saturated_until = min(v[0] for v in self.failures.values()) + self.WINDOW
        return False

    def failure(self, *keys):
        now = self.clock()
        with self.lock:
            for key in keys:
                times = self._live(key, now)
                if times is None:
                    if not self._make_room(now):
                        continue          # saturated: untracked keys are refused instead
                    times = []
                self.failures[key] = (times + [now])[-self.LIMIT:]

    def success(self, *keys):
        with self.lock:
            for key in keys:
                self.failures.pop(key, None)

    def size(self):
        with self.lock:
            return len(self.failures)
