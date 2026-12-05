"""Real SQLite migration, verified backup and transactional failure cases."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from domain_manager import migrations, store


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dm-migration-")
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.path = self.state / store.DB_NAME
        self.conn = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.executescript(store.SCHEMA)
        self.conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        self.conn.execute("INSERT INTO users(username,password_hash,created_at,password_changed_at)"
                          " VALUES ('admin','synthetic-hash','2026-01-01','2026-01-01')")

    def test_backup_and_upgrade_preserve_original_rows(self):
        old, new, backup = migrations.migrate(self.state, self.path)
        self.assertEqual((old, new), (1, 2))
        self.assertEqual(os.stat(backup).st_mode & 0o777, 0o600)
        with sqlite3.connect(backup) as copied:
            self.assertEqual(migrations.version(copied), 1)
            self.assertEqual(copied.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(copied.execute("SELECT username FROM users").fetchone()[0], "admin")
        self.assertEqual(migrations.version(self.conn), 2)
        self.assertEqual(self.conn.execute("SELECT username FROM users").fetchone()[0], "admin")
        self.assertEqual(self.conn.execute("SELECT value FROM settings").fetchone()[0], "0")
        self.assertEqual(migrations.migrate(self.state, self.path), (2, 2, None))

    def test_ddl_failure_rolls_back_and_keeps_backup(self):
        apply = migrations.apply_v2

        def fail(conn):
            apply(conn)
            raise RuntimeError("injected failure")

        with mock.patch.object(migrations, "apply_v2", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                migrations.migrate(self.state, self.path)
        self.assertEqual(migrations.version(self.conn), 1)
        self.assertNotIn("generation", [r[1] for r in self.conn.execute("PRAGMA table_info(sites)")])
        self.assertEqual(len(list((self.state / "backups").glob("*.sqlite"))), 1)

    def test_newer_or_partial_schema_is_never_overwritten(self):
        self.conn.execute("UPDATE meta SET value = '99'")
        with self.assertRaises(migrations.MigrationError):
            migrations.migrate(self.state, self.path)
        self.assertEqual(migrations.version(self.conn), 99)
        self.conn.execute("UPDATE meta SET value = '1'")
        self.conn.execute("CREATE TABLE jobs (untrusted TEXT)")
        with self.assertRaises(migrations.MigrationError):
            migrations.migrate(self.state, self.path)
        self.assertEqual([r[1] for r in self.conn.execute("PRAGMA table_info(jobs)")], ["untrusted"])

    def test_serve_lock_prevents_migration(self):
        with migrations.instance_lock(self.state):
            with self.assertRaises(migrations.MigrationError):
                migrations.migrate(self.state, self.path)
        self.assertEqual(migrations.version(self.conn), 1)

    def test_existing_v1_requires_explicit_migration(self):
        with self.assertRaisesRegex(RuntimeError, "migrate"):
            store.open_existing(self.path)

    def test_missing_database_is_not_created(self):
        absent = self.state / "missing.sqlite"
        with self.assertRaises(migrations.MigrationError):
            migrations.migrate(self.state, absent)
        self.assertFalse(absent.exists())

    def test_incomplete_v2_is_not_reported_as_migrated(self):
        self.conn.execute("UPDATE meta SET value = '2'")
        with self.assertRaises(migrations.MigrationError):
            migrations.migrate(self.state, self.path)

    def test_second_attempt_keeps_both_backups(self):
        with mock.patch.object(migrations, "apply_v2", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                migrations.migrate(self.state, self.path)
        self.assertEqual(migrations.migrate(self.state, self.path)[1], 2)
        self.assertEqual(len(list((self.state / "backups").glob("*.sqlite"))), 2)
