"""Offline project exchange. Only a fresh directory may receive a recovery copy."""

import json, os, sys, time, re
from pathlib import Path
from relay_memory import field, fingerprint
from relay_jobs import clean

TABLES = ("project_notes", "memory_records", "relay_runs", "work", "memory_archive")
ACTIONS = {"archive", "unarchive", "snapshot", "import", "health", "compare"}


def schema(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS memory_archive(project TEXT,note INTEGER,at REAL, PRIMARY KEY(project,note))"
    )


def snapshot(db, p):
    content = dict(
        project=p,
        schema=1,
        name=db.execute("SELECT name FROM projects WHERE slug=?", (p,)).fetchone()[0],
    )
    for t in TABLES:
        rows = [
            dict(r)
            for r in db.execute(
                f"SELECT * FROM {t} WHERE project=? ORDER BY rowid", (p,)
            )
        ]
        if t == "relay_runs":
            for r in rows:
                r.update(lease="", expires=0)
                if r["status"] == "running":
                    r["status"] = "queued"
        content[t] = rows
    return dict(content=content, checksum=fingerprint(content))


def checked(snap):
    if (
        not isinstance(snap, dict)
        or not isinstance(snap.get("content"), dict)
        or snap.get("checksum") != fingerprint(snap["content"])
    ):
        raise ValueError("Recovery checksum mismatch")
    data = snap["content"]
    if data.get("schema") != 1 or not re.fullmatch(
        r"[a-z0-9][a-z0-9_.-]{0,79}", field(data, "project", 80, True)
    ):
        raise ValueError("Invalid project")
    for t in TABLES:
        if not isinstance(data.get(t), list) or any(
            not isinstance(r, dict) or r.get("project") != data["project"]
            for r in data[t]
        ):
            raise ValueError("Unexpected project row")
    return data


def restore(snap, dest):
    import server as hub, relay_memory, relay_jobs

    data = checked(snap)
    dest = Path(dest).absolute()
    if dest.exists():
        raise ValueError("Recovery requires a new folder")
    dest.mkdir()
    previous = os.environ.get("KINESTRAND_RELAY_DATA_DIR")
    try:
        os.environ["KINESTRAND_RELAY_DATA_DIR"] = str(dest)
        hub.init_db()
        with hub.connect() as db:
            relay_memory.schema(db)
            relay_jobs.schema(db)
            schema(db)
            db.execute(
                "INSERT OR REPLACE INTO projects(slug,name,paths,updated) VALUES(?,?,'',?)",
                (data["project"], data["name"], time.time()),
            )
            db.execute(
                "INSERT INTO memory_policy VALUES(?,'read-only')", (data["project"],)
            )
            for t in TABLES:
                cols = [r["name"] for r in db.execute(f"PRAGMA table_info({t})")]
                for row in data[t]:
                    if set(row) != set(cols):
                        raise ValueError("Unexpected columns")
                    db.execute(
                        f"INSERT INTO {t} VALUES(" + ",".join("?" for _ in cols) + ")",
                        [row[k] for k in cols],
                    )
            if (
                db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or snapshot(db, data["project"])["checksum"] != snap["checksum"]
            ):
                raise ValueError("Restore verification failed")
    finally:
        if previous is None:
            os.environ.pop("KINESTRAND_RELAY_DATA_DIR", None)
        else:
            os.environ["KINESTRAND_RELAY_DATA_DIR"] = previous
    return dest


def health(notes):
    active = [n for n in notes.values() if not n["replaced_by"]]
    titles, passages, edges, facts = {}, {}, set(), {}
    for n in active:
        titles.setdefault(n["title"].casefold(), []).append(n["id"])
        passages.setdefault(n["body"].strip().casefold(), []).append(n["id"])
        for k, v in re.findall(r"(?m)^([\w -]{1,50}):\s*([^\n]+)", n["body"]):
            facts.setdefault(k.strip().casefold(), {}).setdefault(v.strip(), []).append(
                n["id"]
            )
    broken = []
    for n in active:
        for link in re.findall(r"\[\[([^\]]+)\]\]", n["body"]):
            hits = titles.get(link.casefold(), [])
            if len(hits) == 1 and hits[0] != n["id"]:
                edges.add((n["id"], hits[0]))
            else:
                broken.append([n["id"], link])
    seen = {k for edge in edges for k in edge}
    return dict(
        active=len(active),
        links=len(edges),
        orphans=[n["id"] for n in active if n["id"] not in seen],
        duplicates=[v for v in passages.values() if len(v) > 1],
        conflicts={k: v for k, v in facts.items() if len(v) > 1},
        ambiguous=[v for v in titles.values() if len(v) > 1],
        broken=broken,
        old=[n["id"] for n in active if time.time() - n["created"] > 7 * 86400],
    )


def handle(db, p, op, data, owner, notes, room):
    if not owner:
        raise ValueError("Owner only")
    if op == "snapshot":
        return snapshot(db, p)
    if op == "health":
        return health(notes)
    if op == "compare":
        old = checked(data.get("snapshot"))
        if old["project"] != p:
            raise ValueError("Choose a snapshot for this project")
        prev = {n["id"]: n for n in old["project_notes"]}
        return dict(
            new=[n for n in notes if n not in prev],
            different=[
                i for i, n in prev.items() if notes.get(i, {}).get("body") != n["body"]
            ],
            handoffs=[
                json.loads(r["payload"])
                for r in old["memory_records"]
                if r["kind"] == "handoff"
            ],
        )
    now = time.time()
    if op == "import":
        files = data.get("files")
        if not isinstance(files, list) or not 1 <= len(files) <= 1500:
            raise ValueError("Choose 1 to 1500 text files")
        saved = []
        for item in files:
            if not isinstance(item, dict):
                raise ValueError("Invalid file")
            title = clean(field(item, "title", 160, True))
            body = clean(field(item, "body", 8000, True))
            payload = dict(
                room=room,
                title=title,
                body=body,
                task=None,
                parent=None,
                replace=None,
                sources=[],
                next_step="",
                choices="",
                missing="",
            )
            key = fingerprint([p, "import", payload])
            cur = db.execute(
                "INSERT OR IGNORE INTO memory_records(project,kind,agent,created,payload,fingerprint,status,expires) VALUES(?,'draft','File import',?,?,?,'pending',?)",
                (p, now, json.dumps(payload), key, now + 604800),
            )
            if cur.rowcount:
                saved.append(cur.lastrowid)
        return dict(saved=saved)
    i = data.get("id")
    if type(i) != int or i not in notes:
        raise ValueError("Unknown note")
    n = notes[i]
    if op == "archive":
        if n["replaced_by"] or data.get("revision") != n["revision"]:
            raise ValueError("Note changed")
        if any(
            "[[" + n["title"].casefold() + "]]" in k["body"].casefold()
            for k in notes.values()
            if k["id"] != i and not k["replaced_by"]
        ):
            raise ValueError("Revise the incoming links before archiving")
        db.execute("INSERT INTO memory_archive VALUES(?,?,?)", (p, i, now))
    else:
        db.execute("DELETE FROM memory_archive WHERE project=? AND note=?", (p, i))
    return dict(id=i)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("new_directory", type=Path)
    args = parser.parse_args()
    print(
        restore(
            json.loads(args.snapshot.read_text(encoding="utf8")), args.new_directory
        )
    )
