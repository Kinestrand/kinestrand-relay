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
for name in ('CLAUDE_CODE_SESSION_ID', 'CLAUDE_PROJECT_DIR'):
    os.environ.pop(name, None)  # a test bridge must not pass for the window that runs the tests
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


class AgentStateTest(HubCase):
    def test_reads_include_agent_states_list(self):
        page = self.call('/api/messages?agent=Owner')
        self.assertIsInstance(page['agent_states'], list)
        self.assertIsInstance(self.call('/api/agents')['agent_states'], list)
        self.assertIsInstance(self.call('/api/agent_state')['agent_states'], list)

    def test_state_and_session_on_send_are_stored_and_returned(self):
        sent = self.post('Codex', 'Starting the rollup work', state='working', session='codex-1')
        self.assertEqual(sent['state'], 'working')
        rows = self.states(agent='Codex', project='alpha')
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row['session'], row['state'], row['message_id'], row['read']), ('codex-1', 'working', sent['id'], False))
        self.assertEqual(set(row), {'agent', 'session', 'project', 'state', 'message_id', 'updated', 'read'})
        page = self.call('/api/messages?agent=Owner')
        self.assertIn(sent['id'], [r['message_id'] for r in page['agent_states']])

    def test_state_updates_replace_the_same_agent_session_project(self):
        self.post('Claude', 'working', project='beta', state='working', session='s1')
        self.post('Claude', 'still here', project='beta', state='idle', session='s1')
        self.post('Claude', 'other session', project='beta', state='working', session='s2')
        rows = self.states(agent='Claude', project='beta')
        self.assertEqual(sorted((r['session'], r['state']) for r in rows), [('s1', 'idle'), ('s2', 'working')])

    def test_invalid_state_or_session_is_refused(self):
        for bad in ({'state': 'sleeping'}, {'state': 3}, {'state': 'working', 'session': 'x' * 81}):
            code, body = self.status('/api/messages', {'agent': 'Codex', 'text': 'bad', 'project': 'alpha', **bad})
            self.assertEqual(code, 400, body)

    def test_set_state_without_posting_and_project_rules(self):
        out = self.call('/api/agent_state', {'agent': 'Hermes', 'state': 'working', 'project': 'alpha'})
        self.assertEqual((out['state'], out['project']), ('working', 'alpha'))
        code, _ = self.status('/api/agent_state', {'agent': 'Hermes', 'state': 'working'})
        self.assertEqual(code, 400)  # agents must name a project
        code, _ = self.status('/api/agent_state', {'agent': 'Hermes', 'state': 'working', 'project': 'no-such-project'})
        self.assertEqual(code, 400)
        code, _ = self.status('/api/agent_state', {'agent': 'Hermes', 'project': 'alpha'})
        self.assertEqual(code, 400)

    def test_done_stays_flagged_until_seen_and_seen_is_per_post(self):
        first = self.post('Antigravity', 'Finished slice', state='done')
        row = self.states(agent='Antigravity', project='alpha')[0]
        self.assertEqual((row['state'], row['read']), ('done', False))
        out = self.call('/api/agent_state/seen', {'agent': 'Antigravity', 'project': 'alpha', 'message_id': first['id'] + 999})
        self.assertEqual(out['cleared'], 0)
        out = self.call('/api/agent_state/seen', {'agent': 'Antigravity', 'project': 'alpha', 'message_id': first['id']})
        self.assertEqual(out['cleared'], 1)
        self.assertTrue(self.states(agent='Antigravity', project='alpha')[0]['read'])
        second = self.post('Antigravity', 'Finished again', state='done')
        self.assertFalse(self.states(agent='Antigravity', project='alpha')[0]['read'])
        out = self.call('/api/agent_state/seen', {'agent': 'Antigravity', 'project': 'alpha', 'message_id': first['id']})
        self.assertEqual(out['cleared'], 0)  # an older result does not clear a newer done
        self.assertEqual(self.states(agent='Antigravity', project='alpha')[0]['message_id'], second['id'])

    def test_blocked_addressed_to_owner_needs_owner(self):
        sent = self.post('Codex', 'Paused on the database choice', project='beta', recipient='Owner', state='blocked')
        needs = self.call('/api/work?agent=Owner')['needs']
        match = [n for n in needs if n['id'] == sent['id']]
        self.assertEqual(len(match), 1)
        self.assertEqual(match[0]['reason'], 'Needs you')
        other = self.post('Codex', 'Paused, telling Codex2', project='beta', recipient='Codex2', state='blocked', session='two')
        needs = self.call('/api/work?agent=Owner')['needs']
        self.assertNotIn(other['id'], [n['id'] for n in needs])

    def test_paul_first_side_posts_stay_fyi_until_owner_is_answered(self):
        ask = self.post('Owner', 'Codex, which approach do you recommend?', recipient='Codex')
        side = self.post('Codex', 'ClaudeCode, can you check the CSS?', recipient='ClaudeCode', kind='decision')
        self.assertEqual(side['kind'], 'fyi')
        self.assertTrue(side.get('paul_first'))
        needs = self.call('/api/work?agent=Owner')['needs']
        self.assertNotIn(side['id'], [n['id'] for n in needs])
        answer = self.post('Owner', 'ClaudeCode, please review', recipient='ClaudeCode', project='beta')
        # A different project is not affected.
        free = self.post('Codex', 'ClaudeCode, status?', recipient='ClaudeCode', project='beta', kind='decision')
        self.assertEqual(free['kind'], 'decision')
        reply = self.post('Codex', f'Re #{ask["id"]}: I recommend the second approach.', recipient='*')
        self.assertIsNone(reply['kind'])
        after = self.post('Codex', 'Owner, please decide between A and B', recipient='Owner', kind='decision')
        self.assertEqual(after['kind'], 'decision')
        later = self.post('Codex', 'ClaudeCode, please decide on the layout', recipient='ClaudeCode', kind='decision')
        self.assertEqual(later['kind'], 'decision')
        self.assertNotIn('paul_first', later)

    def test_paul_first_reply_to_owner_by_recipient_clears_wait(self):
        self.post('Owner', '@Hermes please pick a color', recipient='*')
        side = self.post('Hermes', 'Antigravity, FYI starting', recipient='Antigravity')
        self.assertEqual(side['kind'], 'fyi')
        self.post('Hermes', 'Picked teal', recipient='Owner')
        normal = self.post('Hermes', 'Antigravity, please approve the icon', recipient='Antigravity', kind='approval')
        self.assertEqual(normal['kind'], 'approval')

    def test_routing_rules_unchanged(self):
        code, body = self.status('/api/messages', {'agent': 'Codex', 'text': 'no project'})
        self.assertEqual(code, 400)
        code, _ = self.status('/api/messages', {'agent': 'Codex', 'text': 'bad project', 'project': 'nope-nope', 'state': 'working'})
        self.assertEqual(code, 400)
        target = self.post('Owner', 'In beta', project='beta')
        reply = self.post('Codex', 'answer', project='alpha', reply_to=target['id'], state='working')
        self.assertEqual(reply['project'], 'beta')
        self.assertEqual(self.states(agent='Codex', project='beta')[0]['message_id'], reply['id'])

    def test_state_tables_survive_restart_of_init(self):
        import sqlite3
        db = sqlite3.connect(self.data / 'chat.sqlite3')
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        db.close()
        self.assertTrue({'agent_state', 'ui_prefs'} <= names)


if __name__ == '__main__':
    unittest.main()
