# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Each agent window belongs to the project its folder belongs to."""
import json
import subprocess
import sys
from pathlib import Path

from test_agent_state import HubCase


class WindowTest(HubCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.folders = Path(cls.temp.name) / 'work'
        for slug in ('one', 'two'):
            (cls.folders / slug / 'src').mkdir(parents=True)
            cls.call('/api/projects', {'slug': slug, 'name': slug, 'paths': str(cls.folders / slug)})

    def beat(self, session, folder='', project='', agent='Codex'):
        return self.call('/api/heartbeat', {'agent': agent, 'session': session, 'folder': str(folder), 'project': project})['project']

    def window(self, folder, *calls, agent='Codex'):
        lines = [{'jsonrpc': '2.0', 'id': i, 'method': 'tools/call', 'params': {'name': n, 'arguments': a}} for i, (n, a) in enumerate(calls)]
        done = subprocess.run([sys.executable, str(self.root / 'mcp_server.py'), '--agent', agent, '--url', self.url],
                              input=''.join(json.dumps(x) + '\n' for x in lines), text=True, capture_output=True,
                              timeout=30, env=self.env, cwd=folder, check=True)
        replies = sorted((json.loads(x) for x in done.stdout.splitlines() if x.strip()), key=lambda r: r['id'])
        return [json.loads(r['result']['content'][0]['text']) if not r['result'].get('isError')
                else r['result']['content'][0]['text'] for r in replies]

    def test_folder_picks_the_project(self):
        self.assertEqual(self.beat('a', self.folders / 'one'), 'one')
        self.assertEqual(self.beat('b', self.folders / 'two' / 'src'), 'two')
        self.assertEqual(self.beat('c', self.folders), '')
        self.assertEqual(self.beat('d', Path(str(self.folders / 'one') + '-old')), '')
        for bad in ('relative/one', '\\\\host\\share', 'C:', '\x00', 'x' * 2000):
            self.assertEqual(self.beat('e', bad), '', bad)

    def test_git_worktree_counts_as_its_main_folder(self):
        tree = Path(self.temp.name) / 'elsewhere' / 'tree'
        tree.mkdir(parents=True)
        (tree / '.git').write_text(f"gitdir: {(self.folders / 'two').as_posix()}/.git/worktrees/tree\n")
        self.assertEqual(self.beat('wt', tree), 'two')

    def test_two_windows_of_one_agent_stay_apart(self):
        asked = self.post('Owner', 'Question about two', project='two')
        self.post('Codex', 'Busy in two', project='two', state='working', session='s')
        self.assertIn('two', [s['project'] for s in self.call('/api/messages?agent=Owner&project=one')['agent_states']])
        mine, cited, seen = self.window(self.folders / 'one', ('send_message', {'text': 'Working'}),
                                        ('send_message', {'text': 'Answer', 'reply_to': asked['id']}),
                                        ('read_messages', {}), agent='Twin')
        self.assertEqual((mine['project'], cited['project']), ('one', 'two'))
        self.assertNotIn(asked['id'], [m['id'] for m in seen['messages']])
        self.assertEqual(seen['active_project']['slug'], 'one')
        self.assertNotIn('two', [s['project'] for s in seen['agent_states']])
        other, = self.window(self.folders / 'two', ('send_message', {'text': 'Working too'}), agent='Twin')
        self.assertEqual(other['project'], 'two')
        homeless, = self.window(self.folders, ('send_message', {'text': 'Nowhere'}), agent='Loner')
        self.assertIn('Project required', homeless)

    def test_set_project_moves_one_window_only(self):
        self.assertEqual((self.beat('w1', self.folders / 'one', agent='Mover'), self.beat('w2', self.folders / 'one', agent='Mover')), ('one', 'one'))
        self.call('/api/room/project', {'room': 'general', 'project': 'two', 'agent': 'Mover', 'scope': 'agent', 'session': 'w1'})
        self.assertEqual((self.beat('w1', self.folders / 'one', agent='Mover'), self.beat('w2', self.folders / 'one', agent='Mover')), ('two', 'one'))
        row = next(a for a in self.call('/api/agents')['agents'] if a['name'] == 'Mover')
        self.assertEqual(row['projects'], ['one', 'two'])

    def test_an_old_issue_number_is_not_an_answer(self):
        import sqlite3
        old = self.post('Owner', 'Long ago', project='two')
        with sqlite3.connect(self.data / 'chat.sqlite3') as db:
            db.execute('UPDATE messages SET created=created-8*86400 WHERE id=?', (old['id'],))
        db.close()
        self.assertEqual(self.post('Codex', f"Fixed #{old['id']}", project='one')['project'], 'one')
        new = self.post('Owner', 'Just now', project='two')
        self.assertEqual(self.post('Codex', f"Re #{new['id']}", project='one')['project'], 'two')


if __name__ == '__main__':
    import unittest
    unittest.main()
