"""SQLite application state: schema, connections, transactions.

One database file (0600) in the private state directory. Every mutation is
one BEGIN IMMEDIATE transaction (store.write); readers use their own
connections. Schema changes are numbered migrations (SCHEMA_VERSION).
"""

import contextlib
import datetime as dt
import os
import sqlite3
import threading

SCHEMA_VERSION = 2          # v1 is the P1 schema; v2 adds monitoring (migrations.py)
DB_NAME = "domain-manager.db"
BUSY_TIMEOUT_MS = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY, password_hash TEXT NOT NULL,
    session_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, password_changed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, username TEXT NOT NULL REFERENCES users(username),
    csrf_token TEXT NOT NULL, session_version INTEGER NOT NULL,
    created_at REAL NOT NULL, last_seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sites (
    site_id TEXT PRIMARY KEY, hostname TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('active', 'stopped')),
    timezone TEXT NOT NULL, revision INTEGER NOT NULL CHECK (revision >= 1),
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, stopped_at TEXT);
CREATE TABLE IF NOT EXISTS checks (
    site_id TEXT NOT NULL REFERENCES sites(site_id), name TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)), schedule TEXT NOT NULL,
    PRIMARY KEY (site_id, name));
CREATE TABLE IF NOT EXISTS audit (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, actor TEXT NOT NULL,
    op TEXT NOT NULL, site_id TEXT, request_id TEXT,
    from_revision INTEGER, to_revision INTEGER, summary TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_site ON audit (site_id, event_id);
CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY, actor TEXT NOT NULL, op TEXT NOT NULL,
    site_id TEXT, digest TEXT NOT NULL, expected_revision INTEGER,
    status INTEGER NOT NULL, body BLOB NOT NULL, at TEXT NOT NULL);
"""


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path):
        self.path = str(path)
        self._local = threading.local()

    def connect(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000,
                                   isolation_level=None, check_same_thread=True)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            self._local.conn = conn
        return conn

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextlib.contextmanager
    def write(self):
        """One BEGIN IMMEDIATE transaction; rolled back on any exception."""
        conn = self.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def read(self):
        return self.connect()


def create(path):
    """Create a new database (refuses an existing file); 0600."""
    path = str(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    store = Store(path)
    conn = store.connect()
    conn.execute("PRAGMA journal_mode = WAL")
    with store.write() as tx:
        for statement in [s for s in SCHEMA.split(";") if s.strip()]:
            tx.execute(statement)
        tx.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
        from .migrations import apply_v2   # fresh instances are created at the current version
        apply_v2(tx)
        tx.execute("INSERT INTO meta (key, value) VALUES ('created_at', ?)", (utcnow(),))
    return store


def open_existing(path):
    """Open and check the schema version; refuses a missing or newer database."""
    path = str(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"database not found: {path} (run init first)")
    store = Store(path)
    row = store.read().execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    found = row["value"] if row else "none"
    if found == "1":
        store.close()
        raise RuntimeError("the database is schema version 1: stop any running serve, then run "
                           "'domain-manager migrate' (a verified backup is taken first)")
    if found != str(SCHEMA_VERSION):
        store.close()
        raise RuntimeError(f"unsupported database schema version: {found}")
    from .migrations import validate_v2
    try:
        validate_v2(store.read())
    except BaseException:
        store.close()
        raise
    store.read().execute("PRAGMA journal_mode = WAL")
    return store
