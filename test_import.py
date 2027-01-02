import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
import relay_import
import server as hub


class Upgrade(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name) / "old"
        self.dest = Path(tmp.name) / "new"
        self.dest.mkdir()
        (self.src / "uploads").mkdir(parents=True)
        self.name = "a" * 32 + ".pdf"
        (self.src / "uploads" / self.name).write_bytes(b"abc")
        self.source = self.src / "chat.sqlite3"
        self.db = sqlite3.connect(self.source)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE messages(id INTEGER PRIMARY KEY,room TEXT,agent TEXT,text TEXT,created REAL);
            CREATE TABLE uploads(id TEXT PRIMARY KEY,name TEXT,type TEXT,size INTEGER,created REAL);
            CREATE TABLE projects(slug TEXT PRIMARY KEY,name TEXT,paths TEXT,updated REAL);
            INSERT INTO projects VALUES ('one','Custom','/project',1);
            CREATE TABLE extra(value TEXT);
            INSERT INTO extra VALUES('history');
        """)
        self.db.execute("INSERT INTO messages VALUES(42,'general','User','hello',1)")
        self.db.execute(
            "INSERT INTO uploads VALUES(?,'x.pdf','application/pdf',3,1)", (self.name,)
        )
        self.db.commit()
        env = patch.dict(
            os.environ,
            KINESTRAND_RELAY_DATA_DIR=str(self.dest),
            KINESTRAND_RELAY_PROJECTS_FILE=str(self.dest / "none"),
        )
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(setattr, hub, "_registry_mtime", hub._registry_mtime)

    def copy(self):
        relay_import.transfer(self.src, self.dest, hub.UPLOAD_ID)

    def test_repeat_transfer_keeps_edits_and_wal(self):
        self.copy()
        hub.init_db()
        with hub.connect() as db:
            self.assertEqual(
                tuple(
                    db.execute(
                        "SELECT id,text,recipient,attachments FROM messages"
                    ).fetchone()
                ),
                (42, "hello", "*", "[]"),
            )
            self.assertEqual(
                db.execute("SELECT value FROM extra").fetchone()[0], "history"
            )
            db.execute("UPDATE messages SET text='local'")
        self.copy()
        hub.init_db()
        with hub.connect() as db:
            self.assertEqual(
                [r[0] for r in db.execute("SELECT text FROM messages")], ["local"]
            )
        self.assertEqual(
            self.db.execute("SELECT text FROM messages").fetchone()[0], "hello"
        )
        self.assertEqual((self.dest / "uploads" / self.name).read_bytes(), b"abc")
        self.assertEqual(len(list(self.dest.glob("chat.sqlite3.before-*"))), 1)

    def test_in_place(self):
        os.environ["KINESTRAND_RELAY_DATA_DIR"] = str(self.src)
        hub.init_db()
        hub.init_db()
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertEqual(
            self.db.execute("SELECT name FROM projects WHERE slug='one'").fetchone()[0],
            "Custom",
        )
        (saved,) = self.src.glob("chat.sqlite3.before-*")
        with closing(relay_import.readonly(saved)) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(
                old.execute("SELECT text FROM messages").fetchone()[0], "hello"
            )

    def test_existing(self):
        hub.init_db()
        with self.assertRaises(FileExistsError):
            self.copy()

    def test_missing(self):
        (self.src / "uploads" / self.name).unlink()
        with self.assertRaises(FileNotFoundError):
            self.copy()
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_bad_name(self):
        self.db.execute("UPDATE uploads SET id='../file'")
        self.db.commit()
        with self.assertRaises(ValueError):
            self.copy()
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_newer(self):
        self.db.execute("PRAGMA user_version=99")
        with self.assertRaises(ValueError):
            self.copy()
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_rollback(self):
        os.environ["KINESTRAND_RELAY_DATA_DIR"] = str(self.src)
        with patch.object(hub, "sync_registry_projects", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                hub.init_db()
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(
            len(self.db.execute("PRAGMA table_info(messages)").fetchall()), 5
        )
