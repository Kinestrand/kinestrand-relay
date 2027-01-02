"""Launch the full Relay hub with isolated persistent review data or a temporary test."""

import os, sys, tempfile, threading, secrets, subprocess, webbrowser
from pathlib import Path

import argparse

parser = argparse.ArgumentParser()
parser.add_argument("--source", type=Path)
parser.add_argument("--demo", action="store_true")
parser.add_argument("--test", action="store_true")
parser.add_argument("--without-rso", action="store_true")
args = parser.parse_args()
samples = args.test or args.demo
configured = os.environ.get("KINESTRAND_RELAY_DATA_DIR") or os.environ.get(
    "KINESTRAND_RELAY_IMPORT_FROM"
)
for k in list(os.environ):
    if k.startswith(("KINESTRAND_RELAY_", "AGENT_CHAT_", "AGENTWIKI_HOME")):
        del os.environ[k]
here = Path(__file__).resolve().parent
test = args.test
temp = tempfile.TemporaryDirectory() if test else None
base = (
    Path(temp.name)
    if temp
    else Path(os.getenv("LOCALAPPDATA", Path.home()))
    / "Kinestrand"
    / ("RelayReview01" if samples else "RelayReviewProjects")
)
base.mkdir(parents=True, exist_ok=True)
data = base / "data"
data.mkdir(exist_ok=True)
reg = base / "projects.md"
os.environ.update(
    KINESTRAND_RELAY_DATA_DIR=str(data),
    KINESTRAND_RELAY_PROJECTS_FILE=str(reg),
    KINESTRAND_RELAY_CONFIG=str(base / "empty.json"),
    RSO_CONTEXT_HOME=str(base / "evidence"),
)
import server as hub, relay_memory

if not samples:
    import relay_import

    if args.source or configured or not (data / "chat.sqlite3").exists():
        source = args.source or (Path(configured) if configured else None)
        if not source:
            choices = list(
                dict.fromkeys(
                    [
                        p
                        for p in (
                            here,
                            here.parent / "Kinestrand Agent Chat",
                            here.parent / "Kinestrand Relay",
                        )
                        if (p / "chat.sqlite3").is_file()
                        and (p == here or p.resolve() != here)
                    ]
                )
            )
            if len(choices) != 1:
                raise SystemExit(
                    "Choose your Relay data folder with preview.cmd --source PATH, or use --demo for samples."
                )
            source = choices[0]
        relay_import.transfer(source, data, hub.UPLOAD_ID)
    hub.init_db(keep_registry=True)
    hub._registry_mtime = -1.0
    with hub.connect() as db:
        if not db.execute("SELECT 1 FROM projects").fetchone():
            hub.sync_registry_projects(db, True)
else:
    entries = []
    for project, name in (("wick", "Red Wick"), ("bay", "Blue Bay")):
        folder = base / project
        folder.mkdir(exist_ok=True)
        entries.append(f"| {project} | {name} | {folder} |")
        for title, line in {
            "Business": name + " studio",
            "Voice": "Keep it simple.",
            "Product": name + " candle",
            "Scent": "Cedar and orange peel",
            "Studio": "Hand poured in small batches",
            "Vessel": "Amber glass",
            "Size": "Eight ounces",
            "Collection": "After Hours",
            "Care": "Find the care card inside the box.",
            "Join": "Join the studio list.",
            "Sample": "Leave room for quiet.",
            "Client": "Fern House",
            "Lesson": "Read the label before lighting.",
            "Calendar": "The collection opens Friday.",
        }.items():
            f = folder / (title + ".md")
            if not f.exists():
                f.write_text(line + "\n")
    reg.write_text(
        "<!-- REGISTRY:START -->\n" + "\n".join(entries) + "\n<!-- REGISTRY:END -->"
    )
    hub.init_db()
    with hub.connect() as db:
        hub.sync_registry_projects(db, True)
        if not db.execute("select 1 from project_notes").fetchone():
            for project in ("wick", "bay"):
                for file in sorted((base / project).glob("*.md")):
                    db.execute(
                        "insert into project_notes(project,agent,title,body,created) values(?,?,?,?,?)",
                        (
                            project,
                            "Studio",
                            file.stem,
                            file.read_text().strip()
                            + (" [[Business]]" if file.stem != "Business" else ""),
                            hub.time.time(),
                        ),
                    )
                db.execute(
                    "insert into work(room,title,owner,updated,project) values('general','Write a welcome','Editor',?,?)",
                    (hub.time.time(), project),
                )
            db.execute(
                "insert or replace into room_state(room,project) values('general','wick')"
            )
if args.without_rso:
    os.environ["KINESTRAND_RELAY_RSO"] = "off"
import setup_rso, relay_maintenance
if not test:
    setup_rso.check_optional()
if samples and relay_memory.rso_source():
    for project in ("wick", "bay"):
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import sys,runpy;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('rso_context',run_name='__main__')",
                str(relay_memory.rso_source()),
                "use",
                "--path",
                str(base / project),
                "--agent",
                "relay",
            ],
            check=test,
            stdout=subprocess.DEVNULL,
        )
http = hub.FastThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
http.owner_window = secrets.token_hex(32)
relay_maintenance.start(hub)
url = f"http://127.0.0.1:{http.server_port}/#window=" + http.owner_window
if test:
    threading.Thread(target=http.serve_forever, daemon=True).start()
    try:
        subprocess.run(
            ["node", "preview.cjs"],
            env=dict(
                os.environ,
                REVIEW_URL=url,
                WITH_RSO=str(bool(relay_memory.rso_source())),
            ),
            check=True,
            cwd=here,
        )
    finally:
        http.shutdown()
        http.server_close()
else:
    print("Full Relay review. Close this window to stop.")
    webbrowser.open(url)
    http.serve_forever()
