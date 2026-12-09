# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Run the backup command against disposable control and customer databases."""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from relay_control_db import init_control_db, tenant_dir
from tools.backup_relay import backup_all, restore, snapshot_dir


class BackupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, KINESTRAND_RELAY_CLOUD="1", KINESTRAND_RELAY_DATA_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        with closing(sqlite3.connect(init_control_db())) as db, db:
            for tenant in ("first", "second"):
                db.execute("INSERT INTO tenants VALUES(?, ?, 1, 'active', 0)", (tenant, tenant))
                folder = tenant_dir(tenant)
                (folder / "uploads").mkdir(parents=True)
                (folder / "uploads" / "photo").write_bytes(tenant.encode())
                with closing(sqlite3.connect(folder / "chat.sqlite3")) as chat, chat:
                    chat.execute("CREATE TABLE uploads(id TEXT PRIMARY KEY, size INTEGER)")
                    chat.execute("INSERT INTO uploads VALUES('photo', ?)", (len(tenant),))
                    chat.execute("CREATE TABLE messages(body TEXT)")
                    chat.execute("INSERT INTO messages VALUES(?)", (tenant,))
        init_control_db()

    def command(self, *args):
        script = Path(__file__).parent / "tools" / "backup_relay.py"
        return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, timeout=20)

    def test_off_by_default(self):
        os.environ.pop("KINESTRAND_RELAY_CLOUD")
        with self.assertRaises(RuntimeError):
            init_control_db()
        self.assertNotEqual(self.command().returncode, 0)
        self.assertFalse((self.root / "backups").exists())

    def test_online_backup_and_offline_restore(self):
        with closing(sqlite3.connect(tenant_dir("first") / "chat.sqlite3")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("INSERT INTO messages VALUES('committed')")
            db.commit()
            result = self.command()
            self.assertEqual(result.returncode, 0, result.stderr)
        stamp = result.stdout.strip()
        recovery = self.root / "recovery"
        shutil.copytree(self.root / "backups", recovery / "backups")
        os.environ["KINESTRAND_RELAY_DATA_DIR"] = str(recovery)
        result = self.command("--restore-control", stamp)
        self.assertEqual(result.returncode, 0, result.stderr)
        for tenant in ("first", "second"):
            result = self.command("--restore", tenant, stamp)
            self.assertEqual(result.returncode, 0, result.stderr)
            folder = tenant_dir(tenant)
            self.assertEqual((folder / "uploads" / "photo").read_bytes(), tenant.encode())
            with closing(sqlite3.connect(folder / "chat.sqlite3")) as db:
                rows = db.execute("SELECT body FROM messages").fetchall()
                self.assertEqual(rows, [("first",), ("committed",)] if tenant == "first" else [("second",)])
            with self.assertRaises(FileExistsError):
                restore(tenant, stamp)
        with self.assertRaises(FileExistsError):
            restore(None, stamp)

    def test_corruption_never_publishes(self):
        stamp = backup_all()
        (snapshot_dir("first", stamp) / "uploads" / "photo").write_bytes(b"other")
        dest = tenant_dir("first")
        dest.rename(self.root / "original")
        with self.assertRaisesRegex(ValueError, "checksums"):
            restore("first", stamp)
        self.assertFalse(dest.exists())

    def test_cross_customer_and_traversal(self):
        stamp = backup_all()
        for value in ("..", "foo/bar", "FIRST", "con", "_control"):
            with self.assertRaises(ValueError):
                tenant_dir(value)
        with self.assertRaises(ValueError):
            restore("first", "..")
        first = snapshot_dir("first", stamp)
        first.rename(self.root / "original-snapshot")
        shutil.copytree(snapshot_dir("second", stamp), first)
        dest = tenant_dir("first")
        dest.rename(self.root / "original")
        with self.assertRaises(ValueError):
            restore("first", stamp)
        self.assertFalse(dest.exists())

    def test_missing_upload_and_fresh_empty_tenant(self):
        for tenant in ("first", "second"):
            (tenant_dir(tenant) / "uploads").rename(self.root / tenant)
        with closing(sqlite3.connect(tenant_dir("second") / "chat.sqlite3")) as db, db:
            db.execute("DELETE FROM uploads")
        result = self.command()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(list((self.root / "backups" / "first").glob("*/manifest.json")))
        self.assertEqual(len(list((self.root / "backups" / "second").glob("*/manifest.json"))), 1)

    def test_missing_database_fails_without_creating_it(self):
        missing = tenant_dir("first") / "chat.sqlite3"
        missing.rename(self.root / "saved.sqlite3")
        result = self.command()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(missing.exists())
        self.assertFalse(list((self.root / "backups" / "first").glob("*")))
        self.assertEqual(len(list((self.root / "backups" / "second").glob("*/manifest.json"))), 1)
