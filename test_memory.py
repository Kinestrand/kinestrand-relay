import shutil, json, subprocess, sys
from test_agent_state import HubCase, HERE


class Memory(HubCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        shutil.copy(HERE / "relay_jobs.py", cls.root)
        shutil.copy(HERE / "relay_maintenance.py", cls.root)
        shutil.copy(HERE / "relay_vault.py", cls.root)
        if (HERE / "relay_memory.py").exists():
            shutil.copy(HERE / "relay_memory.py", cls.root)

    def memory(self, op="read", project="alpha", **kw):
        return self.call(
            "/api/memory", dict(project=project, op=op, agent="Tester", **kw)
        )

    def test_resume(self):
        n = self.call(
            "/api/knowledge",
            dict(project="alpha", agent="A", title="Voice", body="Keep it brief."),
        )
        params = dict(
            title="Copy", body="Draft", next_step="Check facts", sources=[n["id"]]
        )
        saved = self.memory("handoff", **params)
        self.assertEqual(saved, self.memory("handoff", **params))
        self.assertNotIn("Keep it brief.", str(self.memory(project="beta")))
        self.assertEqual(
            self.memory()["records"][0]["sources"][0]["body"], "Keep it brief."
        )
        self.assertEqual(
            self.status(
                "/api/memory", dict(op="draft", project="beta", agent="B", **params)
            )[0],
            400,
        )

    def test_agent(self):
        def call(name, args, agent):
            payload = dict(
                jsonrpc="2.0",
                id=1,
                method="tools/call",
                params=dict(name=name, arguments=args),
            )
            p = subprocess.run(
                [
                    sys.executable,
                    str(self.root / "mcp_server.py"),
                    "--url",
                    self.url,
                    "--agent",
                    agent,
                    "--project",
                    "beta",
                ],
                input=json.dumps(payload) + "\n",
                capture_output=True,
                text=True,
                env=self.env,
                check=True,
            )
            result = json.loads(p.stdout)["result"]
            self.assertFalse(result.get("isError"), result)
            return json.loads(result["content"][0]["text"])

        call(
            "save_handoff",
            dict(title="Editing", body="Cut one", next_step="Check sound"),
            "Editor",
        )
        self.assertEqual(
            call("resume_project", {}, "Sound")["records"][0]["next_step"],
            "Check sound",
        )

    def test_wait_betweencalls(self):
        import urllib.parse

        agent = "MemoryTester"
        query = dict(room="general", agent=agent, project="alpha", after=10000000)

        def read():
            return self.call("/api/messages?" + urllib.parse.urlencode(query))[
                "active_project"
            ]

        first = read()
        query.update(
            wait=3,
            seen_project="alpha",
            seen_note=first["latest_note_id"],
            seen_memory=first["latest_memory_id"],
            seen_runs=first["run_revision"],
        )
        self.memory("handoff", title="Wrap", body="Checked", next_step="Continue")
        import time

        start = time.monotonic()
        self.assertGreater(read()["latest_memory_id"], first["latest_memory_id"])
        self.assertLess(time.monotonic() - start, 2)
