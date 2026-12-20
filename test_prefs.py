import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

os.environ['KINESTRAND_RELAY_OWNER'] = 'Owner'
HERE = Path(__file__).parent


class HubCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name) / 'app'
        cls.root.mkdir()
        cls.data = Path(cls.temp.name) / 'data'
        cls.data.mkdir()
        for name in ('server.py', 'mcp_server.py', 'index.html'):
            shutil.copy(HERE / name, cls.root / name)
        shutil.copytree(HERE / 'assets', cls.root / 'assets')
        cls.reg = Path(cls.temp.name) / 'projects.json'
        cls.reg.write_text('{"projects":[]}')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            cls.port = sock.getsockname()[1]
        cls.url = f'http://127.0.0.1:{cls.port}'
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(('AGENT_CHAT_', 'KINESTRAND_RELAY_', 'AGENTWIKI_HOME'))}
        env.update(KINESTRAND_RELAY_OWNER='Owner', KINESTRAND_RELAY_DATA_DIR=str(cls.data),
                   KINESTRAND_RELAY_PROJECTS_FILE=str(cls.reg))
        cls.env = env
        cls.server = subprocess.Popen([sys.executable, str(cls.root / 'server.py'), '--port', str(cls.port)],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cls.root)
        for _ in range(100):
            try:
                cls.call('/api/agents')
                break
            except Exception:
                time.sleep(0.05)
        else:
            raise RuntimeError('hub failed to start')
        for slug in ('alpha', 'beta'):
            cls.call('/api/projects', {'slug': slug, 'name': slug.title()})

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        cls.server.communicate(timeout=5)
        cls.temp.cleanup()

    @classmethod
    def call(cls, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        with urlopen(Request(cls.url + path, data=data, headers={'Content-Type': 'application/json'}), timeout=30) as r:
            return json.load(r)

    def status(self, path, payload=None):
        try:
            return 200, self.call(path, payload)
        except HTTPError as exc:
            return exc.code, json.load(exc)

    def post(self, agent, text, project='alpha', recipient='*', **extra):
        return self.call('/api/messages', {'agent': agent, 'text': text, 'project': project, 'recipient': recipient, **extra})

    def states(self, **filters):
        rows = self.call('/api/agents')['agent_states']
        for key, value in filters.items():
            rows = [r for r in rows if r[key] == value]
        return rows


class PrefsTest(HubCase):
    def test_empty_prefs(self):
        data = self.call('/api/prefs')
        self.assertEqual(data['prefs'], {})
        self.assertEqual(data['updated'], 0)

    def test_merge_and_read_back(self):
        out = self.call('/api/prefs', {'prefs': {'relay': {'text': {'size': 110}}, 'theme': 'Forest'}})
        self.assertEqual(out['prefs'], {'relay': {'text': {'size': 110}}, 'theme': 'Forest'})
        out = self.call('/api/prefs', {'prefs': {'theme': 'Ember', 'icons': None}})
        self.assertEqual(out['prefs'], {'relay': {'text': {'size': 110}}, 'theme': 'Ember'})
        self.assertGreater(out['updated'], 0)
        self.assertEqual(self.call('/api/prefs')['prefs']['theme'], 'Ember')

    def test_bad_prefs_refused(self):
        for bad in ({}, {'prefs': []}, {'prefs': {'bad key': 1}}, {'prefs': {'big': 'x' * 40000}}):
            code, _ = self.status('/api/prefs', bad)
            self.assertEqual(code, 400, bad)

    def test_prefs_persist_in_sqlite(self):
        self.call('/api/prefs', {'prefs': {'persist': [1, 2]}})
        import sqlite3
        db = sqlite3.connect(self.data / 'chat.sqlite3')
        row = db.execute("SELECT value FROM ui_prefs WHERE key='persist'").fetchone()
        db.close()
        self.assertEqual(json.loads(row[0]), [1, 2])


if __name__ == '__main__':
    unittest.main()
