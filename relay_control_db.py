# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Shared Relay Cloud storage paths and independent control database migrations."""
import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path


def data_root():
    if os.getenv("KINESTRAND_RELAY_CLOUD") != "1":
        raise RuntimeError("Relay Cloud is disabled")
    root = Path(os.getenv("KINESTRAND_RELAY_DATA_DIR", ""))
    if not root.is_absolute():
        raise ValueError("Set KINESTRAND_RELAY_DATA_DIR to an absolute path")
    return root.resolve()


def child(parent, name):
    """Reject links and junctions even if they point at a different tenant under this root."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", name) or re.fullmatch(
        r"con|prn|aux|nul|com[0-9]|lpt[0-9]", name
    ):
        raise ValueError("Invalid storage identifier")
    return checked(parent / name)


def checked(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Linked storage paths are unsupported")
    if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise ValueError("Expected a regular file or directory")
    return path


def tenant_dir(tenant_id):
    return child(child(data_root(), "tenants"), tenant_id)


def control_path():
    return checked(data_root() / "control.sqlite3")


def migrate_tenants(db):
    db.execute("""CREATE TABLE IF NOT EXISTS tenants (
        id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL,
        created REAL NOT NULL, status TEXT NOT NULL,
        pilot_no_card INTEGER NOT NULL DEFAULT 0 CHECK(pilot_no_card IN (0, 1))
    )""")


def init_control_db():
    path = control_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        migrate_tenants(db)
    return path
