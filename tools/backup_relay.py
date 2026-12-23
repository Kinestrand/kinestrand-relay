# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Schedule python tools/backup_relay.py nightly. Requires cloud mode and an absolute data root.

To recover offline into a fresh data root, copy the backups folder there, then run
with --restore-control TIMESTAMP followed by --restore TENANT TIMESTAMP per customer.
"""
import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay_control_db import checked, child, control_path, data_root, tenant_dir


def read_db(path):
    return closing(sqlite3.connect(checked(path).as_uri() + "?mode=ro", uri=True))


def copy_database(source, target):
    with read_db(source) as db, closing(sqlite3.connect(target)) as out:
        db.backup(out)
        out.execute("PRAGMA journal_mode=DELETE")
        if out.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Database check failed")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def copy_uploads(source, target, hashes, database):
    target.mkdir(mode=0o700)
    with read_db(database) as db:
        expected = dict(db.execute("SELECT id, size FROM uploads"))
    if not checked(source).exists() and not expected:
        return
    for item in source.iterdir():
        if not checked(item).is_file():
            raise ValueError("Unexpected uploads entry")
        dest = target / item.name
        shutil.copyfile(item, dest)
        if item.name in expected and dest.stat().st_size != expected.pop(item.name):
            raise ValueError("Incomplete upload")
        hashes["uploads/" + item.name] = digest(dest)
    if expected:
        raise ValueError("Missing uploads")


def snapshot_dir(tenant, stamp):
    if not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", stamp):
        raise ValueError("Invalid snapshot timestamp")
    backups = child(data_root(), "backups")
    folder = child(backups, tenant) if tenant is not None else checked(backups / "_control")
    return checked(folder / stamp)


def snapshot(tenant, stamp):
    dest = snapshot_dir(tenant, stamp)
    source = control_path() if tenant is None else tenant_dir(tenant) / "chat.sqlite3"
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir(mode=0o700)
        copy_database(source, stage / source.name)
        hashes = {source.name: digest(stage / source.name)}
        if tenant is not None:
            copy_uploads(source.parent / "uploads", stage / "uploads", hashes, stage / source.name)
        manifest = {"tenant": tenant, "timestamp": stamp, "sha256": hashes}
        (stage / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
        stage.rename(dest)
    return dest


def backup_all():
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    control = snapshot(None, stamp)
    with read_db(control / "control.sqlite3") as db:
        tenants = db.execute("SELECT id FROM tenants ORDER BY id").fetchall()
    failures = 0
    for (tenant,) in tenants:
        try:
            snapshot(tenant, stamp)
        except (OSError, ValueError, sqlite3.Error) as exc:
            failures += 1
            print(f"Customer backup failed for {tenant!r}: {type(exc).__name__}", file=sys.stderr)
    if failures:
        raise RuntimeError(f"{failures} customer backups failed at {stamp}")
    return stamp


def restore(tenant, stamp):
    source = snapshot_dir(tenant, stamp)
    manifest = json.loads(checked(source / "manifest.json").read_text(encoding="utf-8"))
    if tenant is None:
        dest = control_path()
    else:
        dest = tenant_dir(tenant)
        with read_db(control_path()) as db:
            if not db.execute("SELECT 1 FROM tenants WHERE id=?", (tenant,)).fetchone():
                raise ValueError("Unknown customer")
    if dest.exists():
        raise FileExistsError("Restore requires an unused destination")
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp)
        name = "control.sqlite3" if tenant is None else "chat.sqlite3"
        database = stage / name
        shutil.copyfile(checked(source / name), database)
        hashes = {name: digest(database)}
        if tenant is not None:
            copy_uploads(source / "uploads", stage / "uploads", hashes, database)
        if manifest != {"tenant": tenant, "timestamp": stamp, "sha256": hashes}:
            raise ValueError("Snapshot identity or checksums differ")
        with read_db(database) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("Database check failed")
        if tenant is None:
            dest.hardlink_to(database)
        else:
            stage.rename(dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--restore", nargs=2, metavar=("TENANT", "TIMESTAMP"))
    action.add_argument("--restore-control", metavar="TIMESTAMP")
    args = parser.parse_args()
    if args.restore:
        restore(*args.restore)
    elif args.restore_control:
        restore(None, args.restore_control)
    else:
        print(backup_all())


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        sys.exit(str(error))
