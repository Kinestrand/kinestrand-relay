"""Owner-only evidence features, live optional CLI and browser fixtures."""

import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import relay_maintenance as maintenance
import relay_memory as memory
import server as hub


class Maintenance(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.hub = self.root / "hub"
        self.hub.mkdir()
        env = patch.dict(
            os.environ,
            KINESTRAND_RELAY_DATA_DIR=str(self.hub),
            KINESTRAND_RELAY_PROJECTS_FILE=str(self.root / "none"),
            RSO_CONTEXT_HOME=str(self.root / "ledger"),
        )
        env.start()
        self.addCleanup(env.stop)
        hub.init_db()
        self.one, self.two = [self.root / x for x in ("north", "south")]
        self.folders = [str(self.one), str(self.two)]
        for folder in (self.one, self.two):
            folder.mkdir()
            (folder / "team.md").write_text("Studio is " + folder.name + " market.\n")
        (self.two / "sale.md").write_text("Price: $25\n")
        (self.two / "list.md").write_text("Price: $28\nSee [[Missing]].\n")
        with hub.connect() as db:
            db.execute(
                "INSERT INTO projects(slug,name,paths,updated) VALUES('shop','Shop',?,0)",
                (";".join(self.folders),),
            )
            db.execute(
                "INSERT OR REPLACE INTO room_state(room,project) VALUES('general','shop')"
            )

    def req(self, op, owner=True, **kw):
        return memory.handle(
            hub, dict(op=op, project="shop", agent="Reviewer", **kw), owner
        )

    def use(self, op, **kw):
        return self.req(op, folder=str(self.two), **kw)

    def test_scope_and_missing_cli(self):
        self.assertFalse(self.req("read", owner=False)["folders"])
        self.assertEqual(self.req("read")["folders"], self.folders)
        with patch("relay_memory._rso") as cli:
            for op in maintenance.ACTIONS | {"evidence"}:
                with self.assertRaises(ValueError):
                    self.use(op, owner=False, enabled=True)
                with self.assertRaises(ValueError):
                    self.req(op, folder=str(self.root), enabled=True)
            with self.assertRaises(ValueError):
                self.req("evidence", query="market")
            cli.assert_not_called()
        with patch.dict(os.environ, KINESTRAND_RELAY_RSO="off"):
            self.assertFalse(self.req("read")["maintenance"])
            self.assertIsNone(maintenance.start(hub))
            with self.assertRaises(ValueError):
                self.use("rso-watch", enabled=True)
            self.assertIn(
                "id",
                self.req("handoff", title="Send", body="Notes", next_step="Continue"),
            )

    def test_discovery_prefers_modern(self):
        local = (
            self.root
            / "optional"
            / ("RSOContextAlpha" if os.name == "nt" else "share/RSOContextAlpha")
        )
        standalone = self.root / ".local" / "RSOContextAlpha"
        for folder in (local, standalone):
            code = folder / "src" / "rso_context"
            code.mkdir(parents=True)
            for f in ["__main__.py", "isolated.py", "receipts.py"]:
                (code / f).touch()
        with patch.dict(os.environ, KINESTRAND_RELAY_RSO=""), patch(
            "relay_memory.Path.home", return_value=self.root
        ), patch("relay_memory.__file__", str(self.root / "relay_memory.py")):
            self.assertEqual(memory.rso_source(), local / "src")
            self.assertFalse(maintenance.supported())
            (standalone / "src/rso_context/maintenance.py").touch()
            self.assertEqual(memory.rso_source(), standalone / "src")
            (local / "src/rso_context/maintenance.py").touch()
            self.assertEqual(memory.rso_source(), local / "src")

    def test_watch_and_restart(self):
        with patch("relay_maintenance.supported", return_value=True), patch(
            "relay_memory._rso", return_value={"operations": ["changes"]}
        ), patch("relay_memory.evidence") as run:
            maintenance.run_due(hub, True)
            run.assert_not_called()
            self.use("rso-watch", enabled=True)
            maintenance.run_due(hub)
            maintenance.run_due(hub)
            run.assert_called_once_with([str(self.two)], "", True)
            self.assertTrue(self.use("rso-status")["success"])
            self.assertFalse(self.req("rso-status", folder=str(self.one))["enabled"])
            with patch.dict(os.environ, RSO_CONTEXT_HOME=str(self.root / "clone")):
                self.assertFalse(self.use("rso-status")["enabled"])
            self.use("rso-watch", enabled=True)
            self.two.rename(self.root / "away")
            maintenance.run_due(hub, True)
            self.assertTrue(self.use("rso-status")["error"])
            self.two.mkdir()
            maintenance.run_due(hub, True)
            self.assertEqual(run.call_count, 1)
            self.use("rso-watch", enabled=False)
            maintenance.run_due(hub, True)
            self.assertEqual(run.call_count, 1)
            self.use("rso-watch", enabled=True)
            with hub.connect() as db:
                db.execute(
                    "UPDATE projects SET paths=? WHERE slug='shop'", (str(self.one),)
                )
            maintenance.run_due(hub, True)
            self.assertEqual(run.call_count, 1)

    @unittest.skipUnless(
        maintenance.supported(), "Optional RSO with maintenance required"
    )
    def test_live_maintenance(self):
        self.use("rso-watch", enabled=True)
        maintenance.run_due(hub, True)
        self.assertTrue(self.use("rso-status")["success"])
        (self.two / "sale.md").write_text("Price: $29\n")
        maintenance.run_due(hub, True)
        self.assertIn(
            "edit", {change["reason"] for change in self.use("rso-changes")["changes"]}
        )
        review = self.use("rso-review")
        (conflict,) = review["conflicts"]
        self.assertIn("broken link", [s["kind"] for s in review["suggestions"]])
        kwargs = dict(
            conflict_id=conflict["id"],
            choice=conflict["options"][0]["id"],
            reason="Current list",
        )
        self.use("rso-resolve", **kwargs)
        self.assertFalse(self.use("rso-review")["unresolved"])
        first = self.use("rso-changes")
        self.assertEqual(first, self.use("rso-changes"))
        with self.assertRaises(ValueError):
            self.use("rso-ack", cursor=first["cursor"] + 1)
        self.use("rso-ack", cursor=first["cursor"])
        self.assertFalse(self.use("rso-changes")["changes"])
        self.req("refresh-index", folder=str(self.one))
        for folder in (self.one, self.two):
            hit = self.req("evidence", folder=str(folder), query="market")["hits"][0]
            self.assertIn(folder.name, hit["text"])
            self.req(
                "draft", title=folder.name, body=hit["text"], receipt=hit["receipt"]
            )
        self.assertTrue(all(r["current"] for r in self.req("verify")["results"]))
        self.assertIn("south market", self.use("rso-resume")["evidence"][0]["text"])
        (self.two / "team.md").write_text("Studio is changed.\n")
        (self.two / "sale.md").write_text("Price: $19\n")
        maintenance.run_due(hub, True)
        with self.assertRaises(ValueError):
            self.use("rso-resolve", **kwargs)
        self.assertEqual(
            {r["path"] for r in self.use("rso-changes")["changes"]},
            {"sale.md", "team.md"},
        )
        self.assertEqual(
            [r["title"] for r in self.req("verify")["results"] if r["affected"]],
            ["south"],
        )
        self.assertTrue(self.use("rso-resume")["changed"])
        with hub.connect() as db:
            db.execute(
                "UPDATE projects SET paths=? WHERE slug='shop'", (str(self.one),)
            )
        self.assertNotIn("receipt", self.req("read")["records"][0])
        self.assertEqual(self.req("verify")["results"][-1]["receipt"], {})

    @unittest.skipUnless(
        maintenance.supported() and os.getenv("PW_EXE") and os.getenv("PW_CORE"),
        "Optional RSO and Chromium fixture required",
    )
    def test_owner_browser(self):
        http = hub.FastThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
        http.owner_window = secrets.token_hex(32)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{http.server_port}/#window=" + http.owner_window
        test = r"""
        const {chromium}=require(process.env.PW_CORE);
        (async()=>{
          const browser=await chromium.launch({executablePath:process.env.PW_EXE});
          try {
            const p=await browser.newPage({viewport:{width:1366,height:900}});
            p.setDefaultTimeout(18000);
            const errors=[];p.on('pageerror',e=>errors.push(e.message));
            const panel=p.locator('#memory');
            const click=label=>p.getByRole('button',{name:label,exact:true}).first().click();
            const find=t=>panel.getByText(t,{exact:true}).first();
            await p.goto(process.env.FIXTURE);
            await click('Memory');await find('Shop').waitFor();await click('Evidence');
            await panel.getByLabel('Project folder').selectOption({index:1});
            await click('Update index');await click('Index this folder');
            await panel.getByText(/Index updated|Index is current/).waitFor();
            await find('Automatic refresh').click();
            await click('Enable updates');await click('Enable for this folder');
            await click('Stop updates');await p.getByRole('button',{name:'Enable updates'}).waitFor();
            await panel.getByLabel('Search indexed project files').fill('market');
            await click('Search RSO');await find('Studio is south market.').waitFor();
            await click('Prepare cited draft');await click('Submit for review');
            await find('RSO conflicts and weekly review').click();
            await find('1 open conflict').waitFor();
            await find('Resolve conflict').click();
            await panel.getByLabel('Resolution',{exact:true}).selectOption({index:1});
            await panel.getByLabel('Reason',{exact:true}).fill('Current list');
            await click('Save decision');await find('0 open conflicts').waitFor();
            await click('Runs');await find('Source changes').click();
            await click('Mark changes reviewed');await find('File changes (0)').waitFor();
            await click('Handoffs');await find('Resume with project evidence').click();
            await find('Studio is south market.').waitFor();
            await p.setViewportSize({width:390,height:844});
            if(await panel.evaluate(n=>n.scrollWidth>n.clientWidth+2))throw Error("Narrow view overflow");
            if(errors.length)throw Error(errors.join(','));
          } finally { await browser.close() }
        })().catch(e=>{console.error(e.message.slice(0,600));process.exitCode=1});
        """
        p = subprocess.run(
            ["node", "-"],
            input=test,
            text=True,
            capture_output=True,
            timeout=100,
            env=dict(os.environ, FIXTURE=url),
        )
        self.assertEqual(p.returncode, 0, p.stderr.replace(http.owner_window, "hidden"))
