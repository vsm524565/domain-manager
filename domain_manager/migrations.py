"""Schema migrations and the instance lock (docs/architecture.md, Migration).

v1 -> v2 is additive: a `generation` column on sites and the monitoring
tables. `migrate()` requires the instance lock exclusively, backs the
database up with SQLite's backup API, verifies the copy, then applies the
change in one transaction. Unknown or newer versions are refused.
"""

import contextlib
import fcntl
import os
import sqlite3
import secrets
from pathlib import Path

from .store import utcnow

LOCK_NAME = "instance.lock"
CURRENT = 2

V2 = """
ALTER TABLE sites ADD COLUMN generation INTEGER NOT NULL DEFAULT 1;
CREATE TABLE jobs (
    job_id INTEGER PRIMARY KEY AUTOINCREMENT, site_id TEXT NOT NULL REFERENCES sites(site_id),
    check_name TEXT NOT NULL, scheduled_at TEXT NOT NULL, generation INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'discarded')),
    attempt INTEGER NOT NULL DEFAULT 0, lease_until REAL, created_at TEXT NOT NULL,
    finished_at TEXT, UNIQUE (site_id, check_name, scheduled_at));
CREATE INDEX jobs_state ON jobs (state, scheduled_at);
CREATE TABLE results (
    result_id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER UNIQUE,
    site_id TEXT NOT NULL, check_name TEXT NOT NULL, scheduled_at TEXT NOT NULL,
    generation INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'fail', 'error', 'unsupported')),
    code TEXT NOT NULL, detail TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT NOT NULL,
    latency_ms INTEGER NOT NULL);
CREATE INDEX results_site ON results (site_id, check_name, scheduled_at);
CREATE INDEX results_finished ON results (finished_at);
CREATE TABLE check_state (
    site_id TEXT NOT NULL, check_name TEXT NOT NULL, watermark TEXT,
    last_applied_at TEXT, consecutive_fail INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (site_id, check_name));
CREATE TABLE incidents (
    incident_id TEXT PRIMARY KEY, site_id TEXT NOT NULL, check_name TEXT NOT NULL,
    generation INTEGER NOT NULL, state TEXT NOT NULL CHECK (state IN ('open', 'resolved')),
    opened_at TEXT NOT NULL, opened_scheduled_at TEXT NOT NULL, resolved_at TEXT,
    resolution TEXT CHECK (resolution IN ('recovered', 'site_stopped', 'check_disabled')),
    last_code TEXT NOT NULL);
CREATE UNIQUE INDEX incidents_one_open ON incidents (site_id, check_name) WHERE state = 'open';
CREATE INDEX incidents_resolved ON incidents (state, resolved_at);
CREATE TABLE channels (
    channel_id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('telegram')),
    label TEXT NOT NULL, destination_masked TEXT NOT NULL, token_fingerprint TEXT NOT NULL,
    credential_version INTEGER NOT NULL, enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    revision INTEGER NOT NULL, needs_attention INTEGER NOT NULL DEFAULT 0,
    backoff_until REAL NOT NULL DEFAULT 0, consecutive_failures INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE notifications (
    notification_id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('incident', 'test')),
    event TEXT NOT NULL CHECK (event IN ('opened', 'recovered', 'test')), incident_id TEXT,
    site_id TEXT, generation INTEGER, channel_id TEXT NOT NULL REFERENCES channels(channel_id),
    credential_version INTEGER NOT NULL, destination_masked TEXT NOT NULL, body TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'sending', 'sent', 'retrying', 'unknown',
                                         'dead', 'suppressed')),
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL, possible_duplicate INTEGER NOT NULL DEFAULT 0,
    retry_cancelled INTEGER NOT NULL DEFAULT 0, suppressed_at TEXT, created_at TEXT NOT NULL,
    created_epoch REAL NOT NULL, handed_off_at TEXT, finished_at TEXT, last_code TEXT,
    UNIQUE (incident_id, event, channel_id));
CREATE INDEX notifications_due ON notifications (state, next_attempt_at);
CREATE TABLE notification_attempts (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT, notification_id TEXT NOT NULL,
    n INTEGER NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
    outcome TEXT CHECK (outcome IN ('sent', 'not_sent', 'unknown', 'refused')), code TEXT);
CREATE TABLE heartbeats (
    component TEXT PRIMARY KEY, beat_at REAL NOT NULL, started_at REAL NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO settings (key, value) VALUES ('monitoring_enabled', '0');
"""
V1_TABLES = {"meta", "users", "sessions", "sites", "checks", "audit", "requests", "sqlite_sequence"}
V2_TABLES = {"jobs", "results", "check_state", "incidents", "channels", "notifications",
             "notification_attempts", "heartbeats", "settings"}


class MigrationError(Exception):
    pass


@contextlib.contextmanager
def runtime_lock(state_dir):
    """Exactly one serve/worker process for an instance; CLIs remain usable."""
    fd = os.open(Path(state_dir) / "runtime.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MigrationError("the instance already has a running server") from None
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def instance_lock(state_dir, exclusive=False):
    """flock on <state>/instance.lock: serve and mutating CLIs share it,
    migrate needs it alone. Raises MigrationError when unavailable."""
    path = Path(state_dir) / LOCK_NAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MigrationError("the instance is in use (stop serve, or wait for the other command)") from None
        yield
    finally:
        os.close(fd)


def version(conn):
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    try:
        return int(row[0]) if row else None
    except ValueError:
        return None


def validate_v2(conn):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not (V1_TABLES | V2_TABLES) <= tables:
        raise MigrationError("schema version 2 is incomplete")
    if "generation" not in {r[1] for r in conn.execute("PRAGMA table_info(sites)")}:
        raise MigrationError("schema version 2 is missing site generations")


def apply_v2(conn):
    """The v2 DDL in the caller's transaction."""
    for statement in [s for s in V2.split(";") if s.strip()]:
        conn.execute(statement)
    conn.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
    conn.execute("INSERT INTO meta (key, value) VALUES ('migrated_v2_at', ?)", (utcnow(),))


def _counts(conn, tables):
    return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in sorted(tables)}


def migrate(state_dir, db_path):
    """v1 -> v2. Returns (old_version, new_version, backup_path or None)."""
    with instance_lock(state_dir, exclusive=True):
        if not Path(db_path).is_file():
            raise MigrationError("database missing; migration never creates an instance")
        conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            current = version(conn)
            if current == CURRENT:
                validate_v2(conn)
                return current, current, None
            if current != 1:
                raise MigrationError(f"unsupported schema version: {current}")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if tables - V1_TABLES:
                raise MigrationError(f"unexpected tables in a v1 database: {sorted(tables - V1_TABLES)}")
            if "generation" in {r[1] for r in conn.execute("PRAGMA table_info(sites)")}:
                raise MigrationError("unexpected generation column in a v1 database")
            backups = Path(state_dir) / "backups"
            backups.mkdir(mode=0o700, exist_ok=True)
            target = backups / f"db-v1-{utcnow().replace(':', '')}-{secrets.token_hex(4)}.sqlite"
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            copy = sqlite3.connect(str(target))
            try:
                conn.backup(copy)
                if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise MigrationError("the backup copy failed integrity_check; nothing was changed")
                if _counts(copy, tables - {"sqlite_sequence"}) != _counts(conn, tables - {"sqlite_sequence"}):
                    raise MigrationError("the backup copy differs from the database; nothing was changed")
            finally:
                copy.close()
            for path, flags in ((target, os.O_RDONLY), (backups, os.O_RDONLY | os.O_DIRECTORY)):
                fd = os.open(path, flags)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            conn.execute("BEGIN EXCLUSIVE")
            try:
                if version(conn) != 1:
                    raise MigrationError("the schema changed during migration")
                apply_v2(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            return 1, CURRENT, target
        finally:
            conn.close()
