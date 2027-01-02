"""Relay project memory. RSO is an optional local evidence reader."""

import hashlib, json, os, subprocess, sys, time
from pathlib import Path


def schema(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS memory_evidence(id TEXT PRIMARY KEY, project TEXT, receipt TEXT, expires REAL)"
    )
    db.execute("""CREATE TABLE IF NOT EXISTS memory_records(
      id INTEGER PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL, agent TEXT NOT NULL,
      created REAL NOT NULL, payload TEXT NOT NULL, fingerprint TEXT UNIQUE NOT NULL,
      status TEXT NOT NULL, result INTEGER, expires REAL NOT NULL)""")
    db.execute(
        "CREATE INDEX IF NOT EXISTS memory_project ON memory_records(project,id)"
    )


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def field(data, key, n, required=False):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > n or required and not value.strip():
        raise ValueError("Check " + key.replace("_", " "))
    return value.strip()


def rso_source():
    if os.environ.get("KINESTRAND_RELAY_RSO") == "off":
        return None
    local = (
        Path(__file__).parent
        / "optional"
        / ("RSOContextAlpha" if os.name == "nt" else "share/RSOContextAlpha")
    )
    fallback = None
    for folder in (
        local,
        Path.home() / ".local" / "RSOContextAlpha-main",
        Path.home() / ".local" / "RSOContextAlpha",
        Path.home() / ".local/share/RSOContextAlpha",
    ):
        if all((folder / "src/rso_context" / f).is_file() for f in (
            "__main__.py", "receipts.py", "isolated.py"
        )):
            if (folder / "src/rso_context/maintenance.py").is_file():
                return folder / "src"
            fallback = fallback or folder / "src"
    return fallback


def _root(paths):
    if not paths or not Path(paths[0]).is_absolute():
        raise ValueError("Link an absolute local project folder")
    root = Path(paths[0])
    try:
        if root != root.resolve(strict=True) or not root.is_dir():
            raise ValueError("Link the original project folder directly")
    except (OSError, RuntimeError):
        raise ValueError("The project folder is unavailable") from None
    return root


def _matching(paths, identifier):
    return [path for path in paths if fingerprint(str(Path(path))) == identifier]


def revision_current(paths, receipt):
    try:
        root = _root(_matching(paths, receipt["root"]))
        if fingerprint(str(root)) != receipt["root"]:
            return False
        relative = Path(receipt["file"])
        file = root / relative
        return (
            not relative.is_absolute() and ".." not in relative.parts
            and file.is_relative_to(root) and file.resolve(strict=True) == file
            and file.is_file()
            and file.stat().st_nlink == 1
            and file.stat().st_size <= 8000000
            and hashlib.sha256(file.read_bytes()).hexdigest() == receipt["revision"]
        )
    except (OSError, KeyError, RuntimeError, ValueError):
        return False


def _rso(paths, request=None):
    src = rso_source()
    if not src or not paths:
        raise ValueError("RSO or project folder unavailable")
    root = _root(paths)
    home = Path.home().resolve()
    if (
        not root.is_dir()
        or root == Path(root.anchor)
        or root in (home, home / "Documents", home / "Downloads", home / "Desktop")
        or root.name.lower().startswith("onedrive")
    ):
        raise ValueError("Choose a bounded project folder")
    if request is None:
        if any((parent / ".git").exists() for parent in root.parents):
            raise ValueError("Link the repository root rather than an inner folder")
        if (root / ".relay-profiles").exists():
            raise ValueError("Select a project without local profile files")
    # Run the same bounded-root check as RSO MCP before its CLI reads a project.
    cmd = [
        sys.executable,
        "-I",
        "-c",
        "import sys,runpy;sys.path.insert(0,sys.argv.pop(1));"
        "from pathlib import Path;from rso_context.mcp_contract import assert_bounded_root;"
        "root=Path(sys.argv.pop(1));"
        "sys.exit(2) if root != assert_bounded_root(root) else None;"
        "runpy.run_module('rso_context',run_name='__main__')",
        str(src),
        str(root),
        "ingest" if request is None else "evidence",
        "--agent",
        "relay",
        "--path",
        str(root),
    ]
    try:
        packet = json.loads(
            subprocess.run(
                cmd, capture_output=True, timeout=45, check=True,
                input=json.dumps(request).encode() if request is not None else b"",
            ).stdout
        )
        if not isinstance(packet, dict):
            raise ValueError
        return packet
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError(
            "RSO could not confirm the evidence. Check the index, source revision and installed version."
        ) from None


def evidence(paths, query, refresh=False):
    from relay_jobs import clean

    packet = _rso(paths, None if refresh else dict(op="search", query=query))
    if refresh:
        if packet.get("count") != 1:
            raise ValueError("Index refresh did not return a project")
        changed = packet["results"][0]
        return dict(changed=changed["changed"], counters=changed.get("counters", {}))
    if packet.get("schema") != "rso-isolated/v1" or not packet.get("packet_hash"):
        raise ValueError("This operation requires RSO with isolated evidence and receipts.")
    root = _root(paths)
    hits = []
    for e in packet.get("evidence", []):
        relative = Path(e["relative_path"])
        path = (root / relative).resolve()
        if (
            not e.get("project_id") or e["project_id"] != packet["project"]["id"]
            or relative.is_absolute() or ".." in relative.parts
            or not path.is_relative_to(root) or path != root / relative
            or e.get("stale")
            or not path.is_file()
            or not e.get("span_id")
        ):
            continue
        if (
            path.stat().st_size > 8000000 or path.stat().st_nlink != 1
            or hashlib.sha256(path.read_bytes()).hexdigest() != e["source_hash"]
            or hashlib.sha256(e["text"].encode()).hexdigest() != e["passage_hash"]
        ):
            continue
        try:
            clean(e["text"])
            claims = [
                dict(id=c["id"], trust_state=c["trust_state"], validations=[
                    dict(validator=v["validator"], result=v["result"], observed_at=v.get("observed_at"))
                    for v in c["validations"]
                ]) for c in e["claims"]
            ]
            clean(json.dumps(claims))
        except ValueError:
            continue
        hits.append(
            dict(
                file=path.relative_to(root).as_posix(),
                line=e["line_start"],
                end=e["line_end"],
                revision=e["source_hash"],
                text=e["text"],
                claims=claims,
                passage_hash=e["passage_hash"],
                span_id=e["span_id"],
            )
        )
    return dict(hits=hits, packet=packet["packet_hash"],
                incomplete=bool(packet.get("incomplete") or len(hits) != len(packet["evidence"])))


def _output(project, key):
    return "relay." + fingerprint(project)[:16] + "." + key


def _digest(record):
    return hashlib.sha256(record["body"].encode()).hexdigest()


def _dependencies(record, published):
    # Internal note IDs are immutable and local to the current Relay project.
    return [published[s["id"]] for s in record["sources"] if s["id"] in published]


def _pin(paths, project, payload, key, published):
    receipt = payload.get("receipt", {})
    # Keep cross-folder relationships in Relay. An RSO receipt only refers
    # to parents within its own approved project root.
    deps = [r for r in _dependencies(payload, published) if r.get("rso_receipt")]
    root_id = receipt.get("root") or (deps[0]["rso_root"] if deps else None)
    parents = sorted({r["rso_receipt"] for r in deps if r["rso_root"] == root_id})
    paths = _matching(paths, root_id)
    refs = []
    if receipt.get("span_id"):
        refs.append(dict(packet_hash=receipt["packet"], span_id=receipt["span_id"]))
    if not refs and not parents:
        return
    request = dict(op="record", output_id=_output(project, key), section="body",
                   output_hash=_digest(payload), citations=refs, parents=parents)
    result = _rso(paths, request)
    if (
        result.get("schema") != "rso-receipt/v1"
        or not result.get("receipt_id")
        or any(result.get(k) != request[k] for k in ("output_id", "section", "output_hash"))
    ):
        raise ValueError("RSO could not confirm this output")
    payload["rso_receipt"] = result["receipt_id"]
    payload["rso_root"] = fingerprint(str(_root(paths)))


def _review(paths, project, records, published, selected=None):
    if selected is not None:
        needed = {}
        pending = [selected]
        while pending:
            r = pending.pop()
            if r["id"] not in needed:
                needed[r["id"]] = r
                pending.extend(_dependencies(r, published))
        records = needed
    if not any(r.get("receipt") or r.get("rso_receipt") for r in records.values()):
        return {}
    items = {}
    for root_id in {r.get("rso_root") for r in records.values() if r.get("rso_receipt")}:
        linked = _matching(paths, root_id)
        if linked:
            try:
                report = _rso(linked, dict(op="impact"))
            except ValueError:
                continue  # Treat missing or offline roots as unavailable.
            if report.get("schema") != "rso-receipt/v1":
                raise ValueError("RSO did not confirm these citations")
            items.update({(root_id,item["receipt_id"]):item for item in report["items"]})
    reviews = {}
    # Work generated by local recipes and other clients has note references,
    # but cannot write to the owner's RSO ledger. Follow those references here.
    for ident in sorted(records):
        r = records[ident]
        sources = [reviews[s["id"]] for s in _dependencies(r, published) if s["id"] in reviews]
        receipt = r.get("receipt")
        rid = r.get("rso_receipt")
        if not (sources or receipt or rid):
            continue
        current = not receipt or revision_current(paths, receipt)
        status = "current" if current else "changed"
        affected = not current
        details = []
        if rid:
            item = items.get((r.get("rso_root"),rid))
            if (not item or item.get("section") != "body"
                    or item.get("output_id") != _output(project, r["fingerprint"])
                    or item.get("output_hash") != _digest(r)):
                affected, status = True, "unavailable"
            else:
                affected, status = item["affected"], item["status"]
                details = item["sources"]
        if any(s["affected"] for s in sources):
            affected, status = True, "upstream"
        reviews[ident] = dict(
            id=ident, title=r["title"], task=r.get("task"), room=r.get("room"),
            run=r.get("run"), receipt=dict(receipt or {}, receipt_id=rid)
            if _matching(paths,r.get("rso_root") or (receipt or {}).get("root")) else {},
            current=current and not affected and all(s["current"] for s in sources),
            status=status, affected=affected, sources=details,
            dependencies=[s["id"] for s in sources],
        )
    return reviews


def handle(hub, data, owner, profile=""):
    import relay_jobs, relay_vault, relay_maintenance

    op = field(data, "op", 30, True)
    p = field(data, "project", 80, True)
    room = field(data, "room", 80) or "general"
    with hub.connect() as db:
        p = hub.note_project(db, p)
        paths = hub.project_folders(
            db.execute("SELECT paths FROM projects WHERE slug=?", (p,)).fetchone()[0]
            or ""
        )
        if op == "evidence" or op in relay_maintenance.ACTIONS:
            if not owner:
                raise ValueError("Open the local owner window")
            try:
                if op in relay_maintenance.ACTIONS:
                    return relay_maintenance.handle(hub, db, p, paths, op, data)
                if "folder" in data or len(paths)!=1:
                    paths = [relay_maintenance.linked(paths, data)]
                result = evidence(paths, field(data, "query", 300, True))
                if paths[0] not in relay_maintenance._paths(hub,db,p):
                    raise ValueError("Project folder changed")
                schema(db)
                db.execute(
                    "DELETE FROM memory_evidence WHERE expires<?", (time.time(),)
                )
                for hit in result["hits"]:
                    receipt = dict(
                        file=hit["file"],
                        revision=hit["revision"],
                        line=hit["line"],
                        end=hit["end"],
                        packet=result["packet"],
                        span_id=hit.get("span_id"),
                        passage_hash=hit.get("passage_hash"),
                        claims=hit.get("claims", []),
                        root=fingerprint(str(_root(paths))),
                        excerpt=fingerprint(hit["text"]),
                    )
                    key = fingerprint([p, receipt])
                    db.execute(
                        "INSERT OR REPLACE INTO memory_evidence VALUES(?,?,?,?)",
                        (key, p, json.dumps(receipt), time.time() + 3600),
                    )
                    hit["receipt"] = key
                return result
            except (OSError, KeyError, TypeError):
                raise ValueError(
                    "The evidence or project folder is no longer available"
                ) from None
        schema(db)
        db.execute("BEGIN IMMEDIATE" if op != "read" else "BEGIN")
        relay_jobs.schema(db)
        relay_vault.schema(db)
        access, name = relay_jobs.identity(db, p, profile, owner)
        if name:
            data = {**data, "agent": name}
        if (
            op == "access"
            and data.get("access") != "read-only"
            and db.execute(
                "SELECT 1 FROM relay_grants WHERE project=?", (p,)
            ).fetchone()
        ):
            raise ValueError(
                "Revoke individual profiles before changing the shared default"
            )
        if op == "access":
            if not owner or data.get("access") not in (
                "read-only",
                "draft-only",
                "writer",
            ):
                raise ValueError("Only the local owner can set project access")
            db.execute(
                "INSERT OR REPLACE INTO memory_policy VALUES(?,?)", (p, data["access"])
            )
            return dict(project=p, access=data["access"])
        if access == "read-only" and not owner and op not in ("read", "resume"):
            raise ValueError("Project knowledge is read-only")
        notes = {
            r["id"]: dict(r)
            for r in db.execute(
                "SELECT * FROM project_notes WHERE project=? ORDER BY id DESC", (p,)
            )
        }
        rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM memory_records WHERE project=? ORDER BY id DESC", (p,)
            )
        ]
        records = {}
        for row in rows:
            payload = json.loads(row.pop("payload"))
            records[row["id"]] = {**row, **payload}
        published = {r["result"]: r for r in records.values() if r["result"]}
        if op in ("read", "resume"):
            for r in records.values():
                root_id = r.get("rso_root") or r.get("receipt", {}).get("root")
                if not owner or (root_id and not _matching(paths,root_id)):
                    for key in ("receipt", "rso_receipt", "rso_root"):
                        r.pop(key, None)
        replaced = {
            r["replace"]: r["result"]
            for r in records.values()
            if r["result"] and r["replace"]
        }
        archived = {
            r[0]
            for r in db.execute("SELECT note FROM memory_archive WHERE project=?", (p,))
        }
        for n in notes.values():
            if n["id"] in archived:
                n["archived"] = True
                replaced[n["id"]] = "archive"
            n["revision"] = fingerprint([n["id"], n["title"], n["body"]])
            n["replaced_by"] = replaced.get(n["id"])
        for r in records.values():
            r["changed"] = [
                s["id"]
                for s in r["sources"]
                if (
                    s["id"] in replaced
                    and s["id"] != r["replace"]
                    or s["id"] in replaced
                    and not r["result"]
                )
                or notes.get(s["id"], {}).get("revision") != s["revision"]
            ]
        if op == "verify":
            if not owner:
                raise ValueError("Owner only")
            return dict(results=list(_review(paths, p, records, published).values()))
        if op in relay_vault.ACTIONS:
            return relay_vault.handle(db, p, op, data, owner, notes, room)
        if op in relay_jobs.ACTIONS:
            return relay_jobs.handle(
                hub, db, p, op, data, owner, name, notes, records, room
            )
        if op == "resume":
            # Bound cold-start context. The full note archive remains in read_project_notes.
            recent = list(records.values())[:8]
            ids = {n["id"] for r in recent for n in r["sources"]}
            current = [n for n in notes.values() if not n["replaced_by"]]
            return dict(
                project=p,
                records=recent,
                more=len(records) > 8,
                notes=[n for n in current if n["id"] in ids or n in current[:8]],
                work=[
                    dict(r)
                    for r in db.execute(
                        "SELECT id,title,state,owner,due FROM work WHERE project=? AND room=? AND state!='done' ORDER BY updated DESC LIMIT 20",
                        (p, room),
                    )
                ],
            )
        if op == "read":
            work = [
                dict(r)
                for r in db.execute(
                    "SELECT id,title,state,owner,due FROM work WHERE project=? AND room=? ORDER BY updated DESC",
                    (p, room),
                )
            ]
            return dict(
                project=p,
                notes=list(notes.values()),
                records=list(records.values()),
                work=work,
                owner=owner,
                access=access,
                rso=bool(rso_source()),
                folder=bool(paths),
                folder_path=paths[0] if paths and owner else "",
                folders=paths if owner else [],
                maintenance=owner and relay_maintenance.supported(),
            )
        now = time.time()
        if op in ("approve", "reject"):
            if not owner:
                raise ValueError("Only the local owner can review")
            ident = data.get("id")
            r = records.get(ident) if type(ident) == int else None
            if (
                not r
                or r["status"] != "pending"
                or data.get("fingerprint") != r["fingerprint"]
            ):
                raise ValueError("Review changed")
            result = None
            if op == "approve":
                if (r.get("receipt") or r.get("rso_receipt") or _dependencies(r, published)) and (
                    not _review(paths, p, records, published, r).get(ident, {}).get("current", True)
                ):
                    raise ValueError(
                        "The cited file changed or is missing. Search RSO again."
                    )
                if r["expires"] <= now or r["changed"] or r["replace"] in replaced:
                    raise ValueError(
                        "Sources changed or review expired. Submit a new draft."
                    )
                result = db.execute(
                    "INSERT INTO project_notes(project,agent,title,body,created) VALUES(?,?,?,?,?)",
                    (p, hub.OWNER_LABEL, r["title"], r["body"], now),
                ).lastrowid
                db.execute(
                    "INSERT INTO messages(room,agent,text,created,recipient,project) VALUES(?,?,?,?,'*',?)",
                    (
                        r["room"],
                        hub.OWNER_LABEL,
                        f"Approved project note #{result}: " + r["title"],
                        now,
                        p,
                    ),
                )
            db.execute(
                "UPDATE memory_records SET status=?,result=? WHERE id=?",
                ("approved" if result else "rejected", result, ident),
            )
            return dict(id=ident, note=result)
        if op not in ("handoff", "draft"):
            raise ValueError("Unknown action")
        agent = field(data, "agent", 80, True)
        ids = data.get("sources", [])
        if (
            not isinstance(ids, list)
            or len(ids) > 32
            or any(type(i) != int or i not in notes or i in replaced for i in ids)
        ):
            raise ValueError("Check source project and revision")
        target = data.get("replace") or None
        if target and (op != "draft" or type(target) != int or target not in ids):
            raise ValueError("Include the note being revised")
        task = data.get("task") or None
        if task and (
            type(task) != int
            or not db.execute(
                "SELECT 1 FROM work WHERE project=? AND room=? AND id=?",
                (p, room, task),
            ).fetchone()
        ):
            raise ValueError("Check assignment")
        parent = data.get("parent") or None
        if parent and (type(parent) != int or parent not in records):
            raise ValueError("Check parent")
        payload = dict(
            room=room,
            title=field(data, "title", 160, True),
            body=field(data, "body", 8000, True),
            choices=field(data, "choices", 2000),
            missing=field(data, "missing", 2000),
            next_step=field(data, "next_step", 1000, op == "handoff"),
            sources=[notes[i] for i in dict.fromkeys(ids)],
            replace=target,
            task=task,
            parent=parent,
        )
        if parent and op == "draft" and records[parent].get("run"):
            payload.update(
                run=records[parent]["run"],
                position=records[parent].get("position", 0),
                channel=records[parent]["channel"],
            )
        if data.get("receipt"):
            if not owner:
                raise ValueError("Owner only")
            source = db.execute(
                "SELECT receipt FROM memory_evidence WHERE project=? AND id=? AND expires>?",
                (p, field(data, "receipt", 64, True), time.time()),
            ).fetchone()
            if not source:
                raise ValueError("Look up the evidence again")
            receipt = json.loads(source[0])
            if not revision_current(paths, receipt):
                raise ValueError("Source revision changed")
            payload["receipt"] = receipt
        elif parent and records[parent].get("receipt"):
            payload["receipt"] = records[parent]["receipt"]
        key = fingerprint([p, op, agent, payload])
        if owner:
            _pin(paths, p, payload, key, published)
        db.execute(
            "INSERT OR IGNORE INTO memory_records(project,kind,agent,created,payload,fingerprint,status,expires) VALUES(?,?,?,?,?,?,?,?)",
            (
                p,
                op,
                agent,
                now,
                json.dumps(payload),
                key,
                "pending" if op == "draft" else "saved",
                now + 604800,
            ),
        )
        if owner and parent and op == "draft" and records[parent]["kind"] == "draft":
            db.execute(
                "UPDATE memory_records SET status='revised' WHERE project=? AND id=? AND status='pending'",
                (p, parent),
            )
        return dict(
            db.execute(
                "SELECT id,project,status FROM memory_records WHERE fingerprint=?",
                (key,),
            ).fetchone()
        )
