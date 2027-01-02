"""Owner-controlled RSO refresh and review, scoped to one linked folder per request."""

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

import relay_memory as mem


ACTIONS = {
    "rso-status",
    "rso-watch",
    "rso-review",
    "rso-resume",
    "rso-resolve",
    "rso-changes",
    "rso-ack",
    "refresh-index",
}
_INTERVAL = 300
_wake = threading.Event()
_refresh = threading.Lock()


def supported():
    src = mem.rso_source()
    return bool(src and (src / "rso_context/maintenance.py").is_file())


def linked(paths, data):
    folder = data.get("folder")
    if not isinstance(folder, str) or folder not in paths:
        raise ValueError("Project folder changed. Reopen Memory.")
    return folder


def _schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS relay_refresh(
        project TEXT NOT NULL, scope TEXT NOT NULL, enabled INTEGER DEFAULT 0,
        identity TEXT, attempted REAL DEFAULT 0, success REAL DEFAULT 0,
        error TEXT DEFAULT '', acknowledged INTEGER DEFAULT 0, offered INTEGER DEFAULT 0,
        PRIMARY KEY (project,scope))""")


def _scope(hub, folder):
    # A copied preview, new ledger, or relocated installation needs fresh consent.
    return mem.fingerprint(
        [
            str(hub.data_dir().resolve()),
            str(Path.home()),
            os.getenv("RSO_CONTEXT_HOME", ""),
            folder,
        ]
    )


def _paths(hub, db, project):
    row = db.execute("SELECT paths FROM projects WHERE slug=?", (project,)).fetchone()
    return hub.project_folders(row[0] or "") if row else []


def _identity(folder):
    root = mem._root([folder])
    stat = root.stat()
    if not stat.st_ino:
        raise ValueError("Cannot identify this folder for automatic updates")
    return mem.fingerprint([stat.st_dev, stat.st_ino])


def _status(db, key):
    row = db.execute(
        """SELECT enabled, attempted, success, error, acknowledged
                      FROM relay_refresh WHERE project=? AND scope=?""",
        key,
    ).fetchone()
    return (
        dict(row)
        if row
        else dict(enabled=0, attempted=0, success=0, error="", acknowledged=0)
    )


def _scan(hub, project, folder, automatic=False):
    key = (project, _scope(hub, folder))
    with _refresh:
        with hub.connect() as db:
            _schema(db)
            if folder not in _paths(hub, db, project):
                raise ValueError("Project folder changed")
            row = db.execute(
                "SELECT enabled,identity,success FROM relay_refresh WHERE project=? AND scope=?",
                key,
            ).fetchone()
            if automatic and (not row or not row["enabled"]):
                return
            db.execute(
                "INSERT OR IGNORE INTO relay_refresh(project,scope) VALUES(?,?)", key
            )
            db.execute(
                "UPDATE relay_refresh SET attempted=?,error='' WHERE project=? AND scope=?",
                (time.time(), *key),
            )
        try:
            if automatic and row["identity"] != _identity(folder):
                raise ValueError(
                    "Folder identity changed. Turn updates off and approve the folder again."
                )
            result = mem.evidence([folder], "", True)
            if (not row or not row["success"]) and supported():
                # Seed RSO's event stream before a second scan can miss edits.
                # Later ingests append changes in the same RSO transaction.
                mem._rso([folder], dict(op="changes", since=0))
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            with hub.connect() as db:
                db.execute(
                    "UPDATE relay_refresh SET error=? WHERE project=? AND scope=?",
                    ("Update failed. Check the folder, access and RSO version.", *key),
                )
            raise ValueError(
                "Could not update this folder. Check access and the RSO version."
            ) from None
        with hub.connect() as db:
            db.execute(
                "UPDATE relay_refresh SET success=? WHERE project=? AND scope=?",
                (time.time(), *key),
            )
        return result


def run_due(hub, startup=False):
    if not supported():
        return
    with hub.connect() as db:
        _schema(db)
        jobs = db.execute(
            """SELECT project,scope FROM relay_refresh WHERE enabled=1
                       AND (attempted<=? OR ?) ORDER BY attempted""",
            (time.time() - _INTERVAL, startup),
        ).fetchall()
    for project, scope in jobs:
        with hub.connect() as db:
            folder = next(
                (p for p in _paths(hub, db, project) if _scope(hub, p) == scope), None
            )
            if not folder:
                db.execute(
                    "DELETE FROM relay_refresh WHERE project=? AND scope=?",
                    (project, scope),
                )
                continue
        try:
            _scan(hub, project, folder, True)
        except ValueError:
            continue


def start(hub):
    if hub.hosted() or not supported():
        return

    def worker():
        first = True
        while True:
            try:
                run_due(hub, first)
                first = False
            except (sqlite3.Error, OSError, RuntimeError, ValueError):
                logging.warning(
                    "Relay could not check automatic RSO updates. Will retry."
                )
            _wake.wait(60)
            _wake.clear()

    threading.Thread(target=worker, name="Relay project refresh", daemon=True).start()


def handle(hub, db, project, paths, op, data):
    # Call only after verifying the per-launch owner session.
    folder = linked(paths, data)
    if op == "refresh-index":
        return _scan(hub, project, folder)
    if not supported():
        raise ValueError("Update RSO to use evidence review and automatic refresh.")
    _schema(db)
    key = (project, _scope(hub, folder))
    status = _status(db, key)
    if op == "rso-status":
        return status
    if op == "rso-watch":
        enabled = data.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("Choose on or off")
        identity = _identity(folder) if enabled else None
        if enabled:
            # Check RSO's bounded-root rules before storing permission.
            capabilities = mem._rso([folder], dict(op="capabilities"))
            if "changes" not in capabilities.get("operations", []):
                raise ValueError("Update RSO before enabling automatic refresh")
        db.execute(
            """INSERT INTO relay_refresh(project,scope,enabled,identity) VALUES(?,?,?,?)
            ON CONFLICT(project,scope) DO UPDATE SET enabled=excluded.enabled, identity=excluded.identity,
            attempted=0, error=''""",
            (*key, enabled, identity),
        )
        db.commit()
        _wake.set()
        return _status(db, key)
    if op == "rso-ack":
        cursor = data.get("cursor")
        if (
            type(cursor) is not int
            or not 0 <= cursor < 2**63
            or db.execute(
                """UPDATE relay_refresh
               SET acknowledged=? WHERE project=? AND scope=? AND offered=? AND acknowledged<=?""",
                (cursor, *key, cursor, cursor),
            ).rowcount
            != 1
        ):
            raise ValueError("Reload changes before marking reviewed")
        return _status(db, key)
    request = dict(op=op.removeprefix("rso-"))
    if op == "rso-resolve":
        request.update(
            conflict_id=mem.field(data, "conflict_id", 128, True),
            choice=mem.field(data, "choice", 128, True),
            reason=mem.field(data, "reason", 256, True),
        )
        if data.get("scope"):
            request["scope"] = mem.field(data, "scope", 256)
    elif op in ("rso-changes", "rso-resume"):
        request["since"] = status["acknowledged"]
    if op == "rso-resume":
        mem.schema(db)
        for row in db.execute(
            "SELECT payload FROM memory_records WHERE project=? ORDER BY id DESC",
            (project,),
        ):
            receipt = json.loads(row[0]).get("receipt")
            if (
                receipt
                and receipt.get("span_id")
                and mem._matching([folder], receipt.get("root"))
            ):
                request["packet_hash"] = receipt["packet"]
                break
    result = mem._rso([folder], request)
    if result.get("schema") != "rso-maintenance/v1" or not result.get("project_id"):
        raise ValueError("RSO did not confirm this review")
    if op == "rso-resume":
        from relay_jobs import clean

        for span in result["evidence"]:
            if span["project_id"] != result["project_id"]:
                raise ValueError("Another project was returned")
            clean(span["text"])
    if folder not in _paths(hub, db, project):
        raise ValueError("Project folder changed")
    if op == "rso-changes":
        db.execute(
            """INSERT INTO relay_refresh(project,scope,offered) VALUES(?,?,?)
                     ON CONFLICT(project,scope) DO UPDATE SET offered=excluded.offered, acknowledged=min(acknowledged,excluded.offered)""",
            (*key, result["cursor"]),
        )
    return result
