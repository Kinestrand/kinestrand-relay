"""One-time, local Relay data transfer. No configuration, credentials or network."""

import contextlib
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


def snapshot(source, target):
    with contextlib.closing(readonly(source)) as src, contextlib.closing(
        sqlite3.connect(target)
    ) as dst:
        src.execute("PRAGMA trusted_schema=OFF")
        if not {"id", "room", "agent", "text", "created"} <= {
            r[1] for r in src.execute("PRAGMA table_info(messages)")
        }:
            raise ValueError("Source is not a Relay chat database")
        deadline = time.monotonic() + 60

        def check(status, remaining, total):
            if (
                status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                and time.monotonic() > deadline
            ):
                raise TimeoutError("Relay source is busy")

        src.backup(dst, pages=1024, progress=check)
        dst.execute("PRAGMA trusted_schema=OFF")
        if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Relay database failed integrity check")
        if dst.execute("PRAGMA user_version").fetchone()[0] > 2:
            raise ValueError("Use a newer Relay to open this database")
        dst.execute("PRAGMA journal_mode=DELETE")


def before_upgrade(folder):
    source = folder / "chat.sqlite3"
    if not source.exists() or not source.stat().st_size:
        return
    with contextlib.closing(readonly(source)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > 2:
            raise ValueError("Use a newer Relay to open this database")
        if (
            version == 2
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
            ).fetchone()
        ):
            return
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        saved = Path(temp) / "snapshot"
        snapshot(source, saved)
        saved.chmod(0o600)
        path = folder / ("chat.sqlite3.before-v2-" + str(time.time_ns()))
        saved.rename(path)
        print("Saved pre-upgrade database:", path, flush=True)


def transfer(source, folder, allowed):
    source, folder = Path(source).resolve(), Path(folder).resolve()
    target = folder / "chat.sqlite3"
    if source == folder:
        if not target.is_file():
            raise ValueError("No Relay database in the selected folder")
        return
    key = hashlib.sha256(os.path.normcase(str(source)).encode()).hexdigest()
    if target.exists():
        with contextlib.closing(readonly(target)) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='relay_import_origin'"
            ).fetchone():
                if db.execute(
                    "SELECT 1 FROM relay_import_origin WHERE fingerprint=?", (key,)
                ).fetchone():
                    return
        raise FileExistsError(
            "This Relay already has data. Choose an empty destination."
        )
    if any(folder.glob("chat.sqlite3-*")):
        raise FileExistsError("Recover the destination SQLite files before importing")
    uploads = folder / "uploads"
    if uploads.is_symlink() or (uploads.exists() and any(uploads.iterdir())):
        raise FileExistsError("Destination uploads already exist")
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        saved = Path(temp) / "chat.sqlite3"
        snapshot(source / "chat.sqlite3", saved)
        saved.chmod(0o600)
        staged = Path(temp) / "uploads"
        staged.mkdir(mode=0o700)
        with contextlib.closing(sqlite3.connect(saved)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='uploads'"
            ).fetchone():
                for name, size in db.execute("SELECT id,size FROM uploads"):
                    if not isinstance(name, str) or not allowed.fullmatch(name):
                        raise ValueError("Invalid Relay attachment ID")
                    file = source / "uploads" / name
                    if file.is_symlink() or file.resolve().parent != source / "uploads":
                        raise ValueError("Unsafe attachment path")
                    shutil.copyfile(file, staged / name)
                    if (staged / name).stat().st_size != size:
                        raise ValueError("Incomplete attachment: " + name)
            db.execute(
                "CREATE TABLE IF NOT EXISTS relay_import_origin(fingerprint TEXT PRIMARY KEY)"
            )
            db.execute("DELETE FROM relay_import_origin")
            db.execute("INSERT INTO relay_import_origin VALUES (?)", (key,))
            db.commit()
        if uploads.exists():
            uploads.rmdir()
        staged.rename(uploads)
        try:
            if os.name == "nt":
                saved.rename(target)  # Windows fails if the target exists.
            else:
                os.link(saved, target)
        except BaseException:
            uploads.rename(staged)
            raise
