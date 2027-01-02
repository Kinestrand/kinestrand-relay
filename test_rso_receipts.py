"""Local fixture tests. The optional end-to-end test needs receipt-capable RSO."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import relay_memory as memory
import server as hub


class Receipts(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "hub").mkdir()
        env = patch.dict(
            os.environ,
            KINESTRAND_RELAY_DATA_DIR=str(self.root / "hub"),
            KINESTRAND_RELAY_PROJECTS_FILE=str(self.root / "none"),
            RSO_CONTEXT_HOME=str(self.root / "evidence"),
        )
        env.start()
        self.addCleanup(env.stop)
        hub.init_db()
        with hub.connect() as db:
            for p in ("red", "blue"):
                project = self.root / p
                project.mkdir()
                (project / "voice.md").write_text(f"Voice should be {p} cedar.\n")
                (project / "hours.md").write_text("Hours are eight until noon.\n")
                db.execute("INSERT INTO projects(slug,name,paths,updated) VALUES(?,?,?,0)",
                           (p, p, str(project)))

    def req(self, op, p="red", owner=True, **kw):
        return memory.handle(hub, dict(op=op, project=p, agent="writer", **kw), owner)

    def test_no_legacy_or_mixed_metadata(self):
        root = self.root / "red"
        f = root / "voice.md"
        hit = dict(relative_path=f.name, source_hash=hashlib.sha256(f.read_bytes()).hexdigest(),
                   line_start=1, line_end=1, text=f.read_text(), project_id="red",
                   passage_hash=hashlib.sha256(f.read_text().encode()).hexdigest(),
                   span_id="b"*64, claims=[dict(id="own", trust_state="observed",
                       validations=[dict(validator="reader", result="pass")])])
        packet = dict(project=dict(id="red"), packet_hash="a"*64,
                      evidence=[hit, dict(hit, project_id="blue", text="excluded")],
                      validations=[dict(validator="excluded")], claims=[dict(id="excluded")])
        with patch("relay_memory.rso_source", return_value=self.root), patch("subprocess.run") as run:
            run.return_value.stdout = json.dumps(packet)
            with self.assertRaises(ValueError):
                self.req("evidence", query="cedar")
            packet["schema"] = "rso-isolated/v1"
            run.return_value.stdout = json.dumps(packet)
            result = self.req("evidence", query="cedar")
            self.assertEqual(len(result["hits"]), 1)
            self.assertNotIn("excluded", str(result))
            self.assertIn("reader", str(result["hits"][0]["claims"]))

    def test_optional_and_owner_only(self):
        with patch.dict(os.environ, KINESTRAND_RELAY_RSO="off"):
            self.assertFalse(self.req("read")["rso"])
            with self.assertRaises(ValueError):
                self.req("evidence", query="cedar")
            self.assertIn("id", self.req("draft", title="A", body="Standalone"))
        with patch("subprocess.run") as run:
            for op in ("verify", "evidence", "refresh-index"):
                with self.assertRaises(ValueError):
                    self.req(op, owner=False, query="cedar")
            run.assert_not_called()

    def test_redirected_project_refused(self):
        red = self.root / "red"
        alias = self.root / "redirect"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(red), str(alias))
        else:
            alias.symlink_to(red, target_is_directory=True)
        with hub.connect() as db:
            db.execute("UPDATE projects SET paths=? WHERE slug='red'", (str(alias),))
        with patch("relay_memory.rso_source", return_value=self.root), patch("subprocess.run") as run:
            for op in ("evidence", "refresh-index"):
                with self.assertRaises(ValueError):
                    self.req(op, query="cedar", folder=str(alias))
            run.assert_not_called()

    def test_pre_receipt_version_not_used(self):
        # Emulate an existing pre-receipt CLI. Normal Relay notes remain available.
        old = self.root / ".local/RSOContextAlpha/src/rso_context"
        old.mkdir(parents=True)
        (old / "__main__.py").touch()
        with patch("relay_memory.Path.home", return_value=self.root), patch(
            "relay_memory.__file__", str(self.root / "relay_memory.py")
        ):
            self.assertFalse(self.req("read")["rso"])
            with self.assertRaises(ValueError):
                self.req("evidence", query="cedar")

    def test_cli_impact_isolated(self):
        if not memory.rso_source():
            self.skipTest("Requires the optional receipt-capable RSO CLI")
        for p in ("red", "blue"):
            self.req("refresh-index", p, folder=str(self.root / p))
        red = self.req("evidence", query="cedar")["hits"][0]
        blue = self.req("evidence", "blue", query="cedar")["hits"][0]
        self.assertIn("red cedar", red["text"])
        self.assertIn("blue cedar", blue["text"])
        with self.assertRaises(ValueError):
            self.req("draft", "blue", title="x", body="Injected", receipt=red["receipt"])
        draft = dict(title="Welcome", body="Welcome home", receipt=red["receipt"])
        d = self.req("draft", **draft)
        self.assertEqual(d, self.req("draft", **draft))
        current = self.req("verify")["results"][0]
        self.assertTrue(current["current"])
        self.assertTrue(current["receipt"]["receipt_id"])
        rec = self.req("read")["records"][0]
        self.assertNotIn("receipt_id", str(self.req("read", owner=False)))
        note = self.req("approve", id=d["id"], fingerprint=rec["fingerprint"])["note"]
        self.req("handoff", title="Continue", next_step="Edit", body="Saved", sources=[note])
        hours = self.req("evidence", query="hours")["hits"][0]
        self.req("draft", title="Hours", body="At noon", receipt=hours["receipt"])
        (self.root / "red/voice.md").write_text("Voice should be mellow.\n")
        results = self.req("verify")["results"]
        self.assertEqual({"Continue", "Welcome"}, {r["title"] for r in results if r["affected"]})
        self.assertEqual({"Hours"}, {r["title"] for r in results if r["current"]})
        with self.assertRaises(ValueError):
            self.req("draft", title="stale", body="Stale", receipt=red["receipt"])
        self.assertEqual([], self.req("verify", "blue")["results"])
