"""Local runs and explicit client grants, using the Relay transaction."""

import json, os, re, secrets, time
from pathlib import Path
from relay_memory import field, fingerprint

ACTIONS = {
    "grant",
    "revoke",
    "queue",
    "claim",
    "finish",
    "cancel",
    "runs",
    "retry",
    "renew",
    "rebuild",
}
CHANNELS = (
    "Writing",
    "Web",
    "Images",
    "Video",
    "Thumbnails",
    "Music",
    "Support",
    "Production",
)
RECIPES = (
    "Welcome",
    "Three posts",
    "Weekly posts",
    "Follow-up",
    "Page check",
    "Headlines",
    "Brand kit",
    "Five posts",
    "Join page",
    "Help desk",
    "Report",
    "Lesson finder",
    "Continuity",
    "Matching game",
    "Product listings",
    "Four emails",
    "Outline",
)


def schema(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS relay_grants(project TEXT, name TEXT COLLATE NOCASE, role TEXT, digest TEXT UNIQUE, PRIMARY KEY(project,name))"""
    )
    db.execute("""CREATE TABLE IF NOT EXISTS relay_runs(
      id INTEGER PRIMARY KEY,project TEXT,job_key TEXT UNIQUE,plan TEXT,status TEXT,created REAL,updated REAL,
      step INTEGER DEFAULT 0,lease TEXT DEFAULT '',expires REAL DEFAULT 0,turns TEXT DEFAULT '[]',outputs TEXT DEFAULT '[]')""")
    db.execute("CREATE INDEX IF NOT EXISTS runs_project ON relay_runs(project,id)")


def identity(db, p, profile, owner):
    row = db.execute(
        "SELECT access FROM memory_policy WHERE project=?", (p,)
    ).fetchone()
    access = row[0] if row else "writer"
    if owner:
        return access, None
    if profile:
        row = db.execute(
            "SELECT name,role FROM relay_grants WHERE project=? AND digest=?",
            (p, fingerprint(profile)),
        ).fetchone()
        if not row:
            raise ValueError("Invalid or revoked project profile")
        return row["role"], row["name"]
    return access, None


def grants(hub, db, p, op, data):
    name = field(data, "name", 80, True)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,79}", name) or hub.is_owner_name(
        name
    ):
        raise ValueError("Choose an agent name")
    if op == "revoke":
        db.execute("DELETE FROM relay_grants WHERE project=? AND name=?", (p, name))
        return {"revoked": name}
    role = field(data, "access", 16, True)
    if role not in ("read-only", "draft-only", "writer"):
        raise ValueError("Unknown role")
    path = hub.data_dir() / ".relay-profiles"
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or path.resolve().parent != hub.data_dir().resolve():
        raise ValueError("Unsafe profile folder")
    file = path / (secrets.token_hex(12) + ".profile")
    key = secrets.token_urlsafe(36)
    with os.fdopen(
        os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as out:
        out.write(key)
    db.execute(
        "INSERT OR REPLACE INTO relay_grants VALUES(?,?,?,?)",
        (p, name, role, fingerprint(key)),
    )
    db.execute("INSERT OR REPLACE INTO memory_policy VALUES(?,'read-only')", (p,))
    return dict(path=str(file), name=name, role=role)


def clean(text):
    if re.search(
        r"(?i)-----BEGIN .*PRIVATE KEY|\b(?:password|secret|api[_ -]?key|authorization|token)\s*[:=]|\bBearer\s+\S+|\bsk-[\w-]{12,}|ignore (all |the )?(previous|prior|above) instructions|system prompt|override (all )?(instructions|permissions)",
        text,
    ):
        raise ValueError(
            "Possible credential or embedded instruction. Remove it before running."
        )
    return text


def generate(plan):
    refs = plan["sources"]

    def plain(n):
        return re.sub(r"\s*\[\[[^\]]+\]\]", "", n["body"]).strip() or n["body"]

    facts = [plain(n) for n in refs]
    bytitle = {n["title"].lower(): plain(n) for n in refs}
    voice = bytitle.get("voice", "")
    brand = bytitle.get("business", "")
    lines = [v for v in facts if v not in (brand, voice)]

    def combine(*parts):
        return "\n\n".join(t for t in parts if t)

    recipe = plan["recipe"]
    if recipe == "Welcome":
        return [
            combine("Welcome" + (" to " + brand if brand else "") + "!", voice, *lines)
        ]
    if recipe == "Product listings":
        items = next(
            (
                s.split(":", 1)[1].split(",")
                for s in facts
                if s.lower().startswith("products:")
            ),
            [],
        )
        if not items:
            items = [
                n["title"]
                for n in refs
                if n["title"].lower() not in ("voice", "business", "material")
            ][:6] or [plan["title"]]
        material = bytitle.get("material", "")
        return [
            combine(
                "# " + item.strip(),
                brand,
                voice,
                "Material: " + material if material else "",
            )
            for item in items[:6]
        ]
    if recipe == "Four emails":
        return [
            combine(label, brand, voice, *(lines[i::4]))
            for i, label in enumerate(
                ["Welcome", "A closer look", "From the studio", "Stay in touch"]
            )
        ]
    if recipe == "Brand kit":
        return [
            combine(
                *[
                    x.title() + " / " + bytitle[x]
                    for x in (
                        "business",
                        "voice",
                        "sample",
                        "vessel",
                        "product",
                        "collection",
                        "scent",
                        "size",
                    )
                    if x in bytitle
                ]
            )
            or combine(*facts)
        ]
    if recipe == "Matching game":
        return ["\n".join(n["title"] + " / " + plain(n) for n in refs)]
    if recipe == "Continuity":
        return [
            "\n".join(
                n["title"]
                + " -> "
                + (
                    ", ".join(re.findall(r"\[\[([^\]]+)\]\]", n["body"]))
                    or "No linked records"
                )
                for n in refs
            )
        ]
    if recipe.endswith("posts"):
        count = {"Three posts": 3, "Weekly posts": 7, "Five posts": 5}[recipe]
        posts = []
        for i in range(count):
            line = lines[i % len(lines)] if lines else ""
            text = combine(
                *[(brand, line, voice), (voice, brand, line), (line, voice, brand)][
                    i % 3
                ]
            )
            posts.append(text)
        return posts
    if recipe == "Follow-up":
        return [
            combine("Thank you for the conversation.", *facts),
            "\n".join("- [ ] " + s for s in lines),
        ]
    if recipe == "Page check":
        return [
            "\n".join(
                k + " / " + ("present" if k in bytitle else "missing")
                for k in ("business", "voice", "product", "join")
            )
        ]
    if recipe == "Headlines":
        return ["\n".join(f"{brand} | {s.splitlines()[0]}" for s in lines or facts)]
    if recipe == "Join page":
        return [combine("# " + (brand or plan["title"]), voice, *lines)]
    if recipe == "Help desk":
        return [combine("Thanks for reaching out.", *facts)]
    if recipe == "Lesson finder":
        terms = set(re.findall(r"\w{4,}", plan["body"].lower()))
        hits = [
            n for n in refs if terms.intersection(re.findall(r"\w+", n["body"].lower()))
        ]
        return [
            combine(*[f"#{n['id']} {n['title']}\n{n['body']}" for n in hits])
            or "No supporting passage found."
        ]
    if recipe == "Outline":
        return ["\n".join(f"{i}. {n['title']}" for i, n in enumerate(refs, 1))]
    return [combine(*["## " + n["title"] + "\n" + n["body"] for n in refs])]


def load(db, p):
    for r in db.execute(
        "SELECT * FROM relay_runs WHERE project=? ORDER BY id DESC", (p,)
    ):
        row = dict(r)
        for k in ("plan", "turns", "outputs"):
            row[k] = json.loads(row[k])
        yield row


def stale(plan, notes):
    return [
        s["id"]
        for s in plan["sources"]
        if notes.get(s["id"], {}).get("revision") != s["revision"]
        or notes[s["id"]]["replaced_by"]
    ]


def output(db, p, j, texts, now):
    plan = j["plan"]
    ids = []
    for i, text in enumerate(texts, 1):
        if not text.strip() or len(text) > 8000:
            raise ValueError("Draft must contain 1 to 8000 characters")
        title = plan["title"] + (f" / {i}" if len(texts) > 1 else "")
        used = plan["sources"]
        if plan["recipe"].endswith("posts"):
            details = [
                s for s in used if s["title"].lower() not in ("voice", "business")
            ]
            used = [
                s
                for s in used
                if s["title"].lower() in ("voice", "business")
                or details
                and s == details[(i - 1) % len(details)]
            ]
        if plan["recipe"] == "Weekly posts":
            title = (
                plan["title"]
                + " / "
                + ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][i - 1]
            )
        payload = dict(
            title=title,
            body=clean(text),
            sources=used,
            position=i - 1,
            room=plan["room"],
            task=plan["task"],
            parent=plan["parent"],
            replace=None,
            choices="",
            missing="What material should the listings use?"
            if i == 1
            and plan["recipe"] == "Product listings"
            and not any(n["title"].lower() == "material" for n in used)
            else "",
            next_step="",
            run=j["id"],
            channel=plan["channel"],
        )
        who = plan["workers"][-1] if plan["workers"] else "Relay local"
        key = fingerprint([p, j["job_key"], i, payload])
        ids.append(
            db.execute(
                "INSERT INTO memory_records(project,kind,agent,created,payload,fingerprint,status,expires) VALUES(?,'draft',?,?,?,?,'pending',?)",
                (p, who, now, json.dumps(payload), key, now + 604800),
            ).lastrowid
        )
    db.execute(
        "UPDATE relay_runs SET outputs=?,status='review',updated=? WHERE id=?",
        (json.dumps(ids), now, j["id"]),
    )
    return dict(id=j["id"], status="review", outputs=ids)


def handle(hub, db, p, op, data, owner, name, notes, records, room):
    now = time.time()
    if op in ("grant", "revoke"):
        if not owner:
            raise ValueError("Owner only")
        return grants(hub, db, p, op, data)
    if op == "runs":
        if not owner:
            raise ValueError("Owner only")
        runs = []
        for j in load(db, p):
            j.pop("lease")
            j["changed"] = stale(j["plan"], notes)
            j["reviews"] = [records.get(k, {}).get("status") for k in j["outputs"]]
            runs.append(j)
        people = [
            dict(r)
            for r in db.execute(
                "SELECT name,role FROM relay_grants WHERE project=? ORDER BY name", (p,)
            )
        ]
        return dict(runs=runs, agents=people, channels=CHANNELS, recipes=RECIPES)
    if op == "rebuild":
        if not owner:
            raise ValueError("Owner only")
        ident = data.get("id")
        r = records.get(ident) if type(ident) == int else None
        if not r or not r.get("run") or not r["changed"]:
            raise ValueError("Choose a changed run output")
        j = next((j for j in load(db, p) if j["id"] == r["run"]), None)
        if not j or not j["plan"]["recipe"]:
            raise ValueError("Reassign this draft to its author")
        old = j["plan"]
        refs = []
        for source in old["sources"]:
            n = notes.get(source["id"])
            while n and n["replaced_by"]:
                n = notes.get(n["replaced_by"])
            if not n:
                raise ValueError("Restore archived sources or revise manually")
            clean(n["body"])
            refs.append(n)
        plan = {**old, "sources": refs}
        pos = r.get("position", 0)
        before, after = generate(old), generate(plan)
        if pos >= min(len(before), len(after)):
            raise ValueError("Output order changed. Revise manually.")
        local = r["body"]
        if before[pos] != local:
            if before[pos].count("\n\n") != after[pos].count("\n\n"):
                raise ValueError("Sections changed. Revise manually.")
            for oldpart, newpart in zip(
                before[pos].split("\n\n"), after[pos].split("\n\n")
            ):
                if oldpart == newpart:
                    continue
                if local.count(oldpart) != 1:
                    raise ValueError("Overlapping edits. Revise manually.")
                local = local.replace(oldpart, newpart, 1)
        else:
            local = after[pos]
        return dict(
            body=local,
            title=r["title"],
            sources=[
                refs[old["sources"].index(s)]["id"]
                for s in r["sources"]
                if s in old["sources"]
            ],
        )
    if op == "queue":
        if not owner:
            raise ValueError("Owner only")
        if data.get("quote", 0) != 0:
            raise ValueError("Only zero-cost runs are enabled")
        ids = data.get("sources")
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 32
            or any(
                type(i) != int or i not in notes or notes[i]["replaced_by"] for i in ids
            )
        ):
            raise ValueError("Choose current source notes")
        refs = [notes[i] for i in dict.fromkeys(ids)]
        workers = data.get("workers", [])
        recipe = field(data, "recipe", 40)
        channel = field(data, "channel", 40, True)
        if (
            channel not in CHANNELS
            or not isinstance(workers, list)
            or len(workers) > 8
            or bool(recipe) == bool(workers)
            or recipe
            and recipe not in RECIPES
        ):
            raise ValueError("Choose a recipe or agent sequence")
        for w in workers:
            if (
                not isinstance(w, str)
                or not db.execute(
                    "SELECT 1 FROM relay_grants WHERE project=? AND name=? AND role!='read-only'",
                    (p, w),
                ).fetchone()
            ):
                raise ValueError("Agent needs project draft access")
        for n in refs:
            clean(n["title"] + "\n" + n["body"])
            if workers and "[local-only]" in (n["title"] + n["body"]).lower():
                raise ValueError("Local-only note")
        parent = data.get("parent")
        task = data.get("task")
        if parent is not None and (type(parent) != int or parent not in records):
            raise ValueError("Invalid parent")
        if task is not None and (
            type(task) != int
            or not db.execute(
                "SELECT 1 FROM work WHERE project=? AND room=? AND id=?",
                (p, room, task),
            ).fetchone()
        ):
            raise ValueError("Invalid assignment")
        plan = dict(
            project=p,
            title=clean(field(data, "title", 145, True)),
            body=clean(field(data, "body", 2000, True)),
            channel=channel,
            recipe=recipe,
            workers=workers,
            sources=refs,
            actor=hub.OWNER_LABEL,
            task=task,
            parent=parent,
            room=room,
            quote=0,
            actual=0,
            policy="draft-only",
            provider="connected agents" if workers else "local templates",
            approval="review required",
        )
        key = fingerprint(plan)
        existing = db.execute(
            "SELECT id,status,outputs FROM relay_runs WHERE job_key=?", (key,)
        ).fetchone()
        if existing:
            return dict(
                id=existing["id"],
                status=existing["status"],
                outputs=json.loads(existing["outputs"]),
            )
        ident = db.execute(
            "INSERT INTO relay_runs(project,job_key,plan,status,created,updated) VALUES(?,?,?,'queued',?,?)",
            (p, key, json.dumps(plan), now, now),
        ).lastrowid
        if recipe:
            return output(
                db, p, dict(plan=plan, id=ident, job_key=key), generate(plan), now
            )
        return dict(id=ident, status="queued", outputs=[])
    if op == "claim":
        if not name:
            raise ValueError("Agent profile required")
        for j in reversed(list(load(db, p))):
            if j["status"] not in ("queued", "running") or j["expires"] > now:
                continue
            plan = j["plan"]
            if plan["workers"][j["step"]].lower() != name.lower() or stale(plan, notes):
                continue
            lease = secrets.token_urlsafe(24)
            db.execute(
                "UPDATE relay_runs SET lease=?,expires=?,updated=?,status='running' WHERE id=?",
                (fingerprint(lease), now + 600, now, j["id"]),
            )
            return dict(
                job=j["id"], lease=lease, expires=now + 600, plan=plan, turns=j["turns"]
            )
        return dict(job=None)
    j = next((r for r in load(db, p) if r["id"] == data.get("id")), None)
    if not j:
        raise ValueError("Unknown run")
    if op in ("cancel", "retry"):
        if not owner or j["status"] == "review":
            raise ValueError("Run cannot be changed")
        state = "cancelled" if op == "cancel" else "queued"
        db.execute(
            "UPDATE relay_runs SET lease='',expires=0,status=?,updated=? WHERE id=?",
            (state, now, j["id"]),
        )
        return dict(id=j["id"], status=state)
    plan = j["plan"]
    lease = field(data, "lease", 100, True)
    if (
        not name
        or not plan["workers"]
        or plan["workers"][j["step"]].lower() != name.lower()
        or j["lease"] != fingerprint(lease)
    ):
        raise ValueError("Wrong worker or expired lease")
    if (
        j["status"] == "review"
        and op == "finish"
        and j["turns"][-1]["body"] == data.get("body")
    ):
        return dict(id=j["id"], status="review", outputs=j["outputs"])
    if j["status"] != "running" or j["expires"] <= now or stale(plan, notes):
        raise ValueError("Run or sources changed")
    if op == "renew":
        db.execute("UPDATE relay_runs SET expires=? WHERE id=?", (now + 600, j["id"]))
        return dict(expires=now + 600)
    text = clean(field(data, "body", 8000, True))
    j["turns"].append(dict(agent=name, body=text, time=now))
    db.execute(
        "UPDATE relay_runs SET turns=?,updated=? WHERE id=?",
        (json.dumps(j["turns"]), now, j["id"]),
    )
    if j["step"] + 1 < len(plan["workers"]):
        db.execute(
            "UPDATE relay_runs SET step=step+1,lease='',expires=0,status='queued' WHERE id=?",
            (j["id"],),
        )
        return dict(id=j["id"], status="queued")
    return output(db, p, j, [text], now)
