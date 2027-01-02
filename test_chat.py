# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
import concurrent.futures
import contextlib
import base64
import sqlite3
import struct
import zlib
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
from urllib.request import urlopen, Request
from urllib.error import HTTPError, URLError

os.environ['KINESTRAND_RELAY_OWNER'] = 'Owner'  # fixed so the tests do not depend on local config
for name in ('CLAUDE_CODE_SESSION_ID', 'CLAUDE_PROJECT_DIR'):
    os.environ.pop(name, None)  # a test bridge must not pass for the window that runs the tests


class ChatTest(unittest.TestCase):
    raw_posts = False  # True sends /api/messages payloads exactly as given

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        for name in ('server.py', 'mcp_server.py', 'index.html'):
            shutil.copy(Path(__file__).parent / name, cls.root / name)
        shutil.copytree(Path(__file__).parent / 'assets', cls.root / 'assets')
        cls.reg_file = cls.root / 'projects.md'
        cls.reg_file.write_text(
            '<!-- REGISTRY:START -->\n'
            '| slug | name | paths |\n'
            '|:---|---:|---|\n'
            '| demo-suite | Demo Suite | C:\\Projects\\demo-suite |\n'
            '<!-- REGISTRY:END -->\n',
            encoding='utf-8',
        )
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            cls.port = sock.getsockname()[1]
        cls.url = f'http://127.0.0.1:{cls.port}'
        cls.start()

    @classmethod
    def start(cls):
        env = dict(os.environ)
        env['KINESTRAND_RELAY_PROJECTS_FILE'] = str(cls.reg_file)
        env['KINESTRAND_RELAY_ALIASES'] = json.dumps({'claudecode': ['aliasagent']})
        cls.reveal_log = cls.root / 'revealed.txt'
        env['KINESTRAND_RELAY_REVEAL_SINK'] = str(cls.reveal_log)
        cls.server = subprocess.Popen(
            [sys.executable, str(cls.root / 'server.py'), '--port', str(cls.port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        for _ in range(80):
            try:
                cls.call('/api/agents')
                return
            except Exception:
                time.sleep(0.05)
        raise RuntimeError('Hub failed to start')

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        cls.server.communicate(timeout=5)
        cls.temp.cleanup()

    @classmethod
    def call(cls, path, payload=None, headers=None):
        if (path == '/api/messages' and isinstance(payload, dict) and payload.get('agent', '').lower() != 'owner'
                and not payload.get('project') and not payload.get('reply_to') and not cls.raw_posts):
            # Agents must name a project or a reply target; older tests predate that rule, so file them in shared.
            payload = {**payload, 'project': 'shared'}
        data = json.dumps(payload).encode() if payload is not None else None
        with urlopen(
            Request(cls.url + path, data=data, headers=headers or {'Content-Type': 'application/json'}),
            timeout=30,
        ) as response:
            return json.load(response)

    def test_rename_project_survives_registry_reload(self):
        room = 'rename-test'
        slug = 'demo-suite'
        active = self.call('/api/room/project', {'room': room, 'project': slug})['active']
        try:
            self.call('/api/projects/rename', {'slug': slug, 'name': '  New title  '})
            os.utime(self.reg_file, (time.time() + 5, time.time() + 5))
            data = self.call('/api/projects?room=' + room)
            self.assertEqual(data['active']['name'], 'New title')
            project = next(p for p in data['projects'] if p['slug'] == slug)
            self.assertEqual(project['name'], 'New title')
            self.assertEqual(project['paths'], active['paths'])
            for invalid in ({'slug': slug, 'name': ' '}, {'slug': 'never-created', 'name': 'Unknown'}):
                with self.assertRaises(HTTPError) as error:
                    self.call('/api/projects/rename', invalid)
                self.assertEqual(error.exception.code, 400)
        finally:
            self.call('/api/projects/rename', {'slug': slug, 'name': active['name']})

    def test_explicit_project_knowledge(self):
        room = 'note-room'
        self.call('/api/projects', {'slug': 'notes-test', 'name': 'Notes Test'})
        self.call('/api/messages', {'room': room, 'agent': 'Owner', 'recipient': 'Codex',
                                    'project': 'notes-test', 'text': 'Private context'})
        note = self.call('/api/knowledge', {'room': room, 'agent': 'Owner', 'project': 'notes-test',
                                            'title': 'For @Codex', 'body': 'Shared finding'})
        self.call('/api/room/project', {'room': 'notes-reader', 'project': 'notes-test'})
        active = self.call('/api/messages?room=notes-reader&agent=Other')['active_project']
        self.assertEqual(active['latest_note_id'], note['id'])
        page = self.call('/api/knowledge?project=notes-test&room=other')
        self.assertEqual(page, {'entries': [note], 'more': False})
        self.assertEqual(self.call('/api/knowledge?project=demo-suite')['entries'], [])
        self.assertEqual(self.call(f"/api/knowledge?project=notes-test&before={note['id']}")['entries'], [])
        visible = self.call('/api/messages?room=note-room&agent=Other')['messages']
        self.assertEqual(len(visible), 1)
        self.assertEqual(visible[0]['recipient'], '*')
        self.assertIn(f"Published project note #{note['id']}", visible[0]['text'])
        self.assertNotIn('Shared finding', visible[0]['text'])
        wide_body = '\U0001f680' * 8000
        wide_note = self.call('/api/knowledge', {'project': 'notes-test', 'agent': 'Owner',
                                                 'room': room, 'title': 'Unicode', 'body': wide_body})
        self.assertEqual(wide_note['body'], wide_body)
        with self.assertRaises(HTTPError) as error:
            self.call('/api/knowledge', {'project': 'unknown-slug', 'agent': 'Owner', 'title': 'A', 'body': 'B'})
        self.assertEqual(error.exception.code, 400)

    def test_note_wakes_listener_in_another_room_on_same_project(self):
        self.call('/api/room/project', {'room': 'note-listener', 'project': 'demo-suite'})
        with concurrent.futures.ThreadPoolExecutor() as pool:
            waiting = pool.submit(self.call, '/api/messages?room=note-listener&wait=5&limit=1')
            time.sleep(0.2)
            note = self.call('/api/knowledge', {'room': 'note-publisher', 'project': 'demo-suite', 'agent': 'Owner',
                                                'title': 'Cross-room notice', 'body': 'The note is available.'})
            page = waiting.result(timeout=2)
        self.assertEqual(page['messages'], [])
        self.assertEqual(page['active_project']['latest_note_id'], note['id'])

    def test_concurrent_note_paging(self):
        self.call('/api/projects', {'slug': 'parallel-notes', 'name': 'Parallel Notes'})

        def publish(i):
            return self.call('/api/knowledge', {'project': 'parallel-notes', 'room': 'parallel-notes',
                                                'agent': f'Author{i}', 'title': 'Result', 'body': str(i)})

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            entries = list(pool.map(publish, range(21)))
        path = '/api/knowledge?project=parallel-notes'
        first = self.call(path)
        self.assertTrue(first['more'])
        second = self.call(path + f"&before={first['entries'][-1]['id']}")
        self.assertFalse(second['more'])
        self.assertEqual(first['entries'] + second['entries'], sorted(entries, key=lambda e: -e['id']))
        self.assertEqual(len(self.call('/api/messages?room=parallel-notes')['messages']), 21)

    def test_concurrent_messages_and_rooms(self):
        def post(i):
            return self.call('/api/messages', {'agent': f'agent{i}', 'room': 'parallel', 'text': f'message {i}'})
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(post, range(24)))
        self.assertEqual(len({r['id'] for r in results}), 24)
        rows = self.call('/api/messages?room=parallel')['messages']
        self.assertEqual(len(rows), 24)
        self.assertEqual([r['id'] for r in rows], sorted(r['id'] for r in rows))
        self.assertEqual(self.call('/api/messages?room=other')['messages'], [])

    def test_work_rows_threads_and_questions_for_the_viewer(self):
        def post(agent, text, recipient='*', kind=None):
            return self.call('/api/messages', {'agent': agent, 'room': 'work', 'text': text, 'recipient': recipient,
                                               **({'kind': kind} if kind else {})})

        def work():
            return self.call('/api/work?room=work&agent=Owner')

        first = post('Codex', 'WORK: Ship the board\nStarting now.')
        number = int(first['work'][0].removeprefix('W-'))
        post('PeerA', f'W-{number} state: shipped')  # Not the owner: ignored.
        post('Codex', f'W-{number} state: Blocked\nW-{number} eta: 2026-01-02 09:30\nW-{number} eta: soon')
        tagged = post('PeerA', f'Reviewed W-{number}.')
        post('PeerA', f'W-{number}0 is something else.')
        row = work()['work'][0]
        self.assertEqual((row['owner'], row['state'], row['eta']), ('Codex', 'blocked', '2026-01-02T09:30'))
        self.assertEqual(len(row['thread']), 4)
        self.assertIn(first['id'], row['thread'])
        self.assertIn(tagged['id'], row['thread'])
        self.assertEqual(row['latest']['agent'], 'Codex')

        self.call('/api/work', {'agent': 'Owner', 'id': number, 'due': '2026-01-03T17:00'})
        row = work()['work'][0]
        self.assertEqual((row['due'], row['state']), ('2026-01-03T17:00', 'blocked'))
        made = self.call('/api/work', {'agent': 'Owner', 'room': 'work', 'title': 'From a message', 'source_id': tagged['id']})
        self.assertEqual(made['work']['state'], 'open')
        for bad in ({'agent': 'Owner', 'id': number, 'state': 'finished'}, {'agent': 'Owner', 'id': number, 'due': 'friday'},
                    {'agent': 'Owner', 'room': 'work', 'title': ' '}, {'agent': 'Owner', 'dismiss': 'x'},
                    {'agent': 'Owner', 'room': 'work', 'title': 't', 'source_id': 10**9}, {'id': number, 'state': 'open'}):
            with self.assertRaises(HTTPError) as failure:
                self.call('/api/work', bad)
            self.assertEqual(failure.exception.code, 400)

        one = post('Codex', 'Owner, ship it today?', kind='approval')
        two = post('Codex', 'Which color should it be?', 'Owner', 'decision')
        three = post('PeerA', 'Needs Owner: pick a name.')
        post('PeerA', 'Owner, here is the link https://example.com/a?b=1')  # Not a question.
        post('PeerB', 'Anyone seen this?')  # Not to the viewer.
        self.assertEqual([n['id'] for n in work()['needs']], [three['id'], two['id'], one['id']])
        post('Owner', f"Re #{one['id']}: yes", 'Codex')
        self.assertEqual([n['id'] for n in work()['needs']], [three['id'], two['id']])
        post('Owner', 'Blue.', 'Codex')
        self.assertEqual([n['id'] for n in work()['needs']], [three['id']])
        self.call('/api/work', {'agent': 'Owner', 'dismiss': three['id']})
        self.assertEqual(work()['needs'], [])
        self.assertEqual(len(self.call('/api/messages?room=work&agent=Owner')['messages']), 12)

        # Someone else's edit is not word from the owner, and cannot take over the row.
        before = [w for w in work()['work'] if w['id'] == number][0]['owner_heard']
        self.call('/api/work', {'agent': 'Owner', 'id': number, 'due': '2026-01-04T17:00'})
        self.assertEqual([w for w in work()['work'] if w['id'] == number][0]['owner_heard'], before)
        for bad in ({'agent': 'PeerA', 'id': number, 'state': 'shipped'}, {'agent': 'PeerA', 'dismiss': two['id']},
                    {'agent': 'Codex', 'id': number, 'due': '2030-01-01T00:00'}):
            with self.assertRaises(HTTPError) as failure:
                self.call('/api/work', bad)
            self.assertEqual(failure.exception.code, 400)
        self.call('/api/work', {'agent': 'Codex', 'id': number, 'state': 'shipped'})

    def test_repeat_work_lines_update_the_open_row(self):
        def post(text, agent='PeerA'):
            return self.call('/api/messages', {'agent': agent, 'room': 'repeat', 'text': text})

        first = post('WORK: Pod E heartbeat 5:31 PM CT. @Codex @Owner')
        again = post('WORK: Pod E heartbeat 6:11 PM CT. @PeerB @Owner')
        self.assertEqual(again['work'], first['work'])
        number = first['work'][0]
        numbered = post(f'WORK: {number} closing summary')
        self.assertEqual(numbered['work'], [number])
        other = post('WORK: Fix crash #12')
        self.assertNotEqual(post('WORK: Fix crash #13')['work'], other['work'])
        self.assertNotEqual(post('WORK: Pod E heartbeat 7:00 PM CT.', 'Codex')['work'], first['work'])
        self.assertNotEqual(post(f'WORK: {number} review', 'Codex')['work'], first['work'])
        rows = self.call('/api/work?room=repeat&agent=Owner')['work']
        self.assertEqual(len(rows), 5)
        row = [w for w in rows if f"W-{w['id']}" == number][0]
        self.assertEqual(row['title'], 'Pod E heartbeat 5:31 PM CT. @Codex @Owner')
        self.assertEqual(row['thread'][:3], [first['id'], again['id'], numbered['id']])

        next_run = post(f'{number} state: shipped\nWORK: Pod E heartbeat 8:00 PM CT.')['work']
        self.assertNotEqual(next_run, first['work'])
        stamped = post('WORK: Pod E heartbeat 2026-12-01T17:31:22-06:00')['work']
        self.assertEqual(stamped, next_run)
        # A number that is not the sender's own row falls back to the wording.
        borrowed = post(f'WORK: {number} review 5:00', 'Codex')['work']
        self.assertEqual(post(f'WORK: {number} review 5:01', 'Codex')['work'], borrowed)
        for one, two in (('Fix C++ build', 'Fix C# build'), ('Export icons @2x', 'Export icons @3x')):
            self.assertNotEqual(post(f'WORK: {one}')['work'], post(f'WORK: {two}')['work'])

    def test_repeat_titles_respect_project_and_manual_source(self):
        room = 'project-work'
        def post(project, text):
            return self.call('/api/messages', {'agent': 'Codex', 'room': room, 'project': project, 'text': text})

        first = post('demo-suite', 'WORK: Publish')
        second = post('kinestrand-relay', 'WORK: Publish')
        self.assertNotEqual(first['work'], second['work'])
        self.assertEqual(post('Demo-Suite', 'WORK: Publish')['work'], first['work'])
        self.assertEqual(post('demo-suite', 'WORK: ' + second['work'][0] + ' follow up')['work'], second['work'])
        source = post('demo-suite', 'Please stage this')
        row = self.call('/api/work', {'room': room, 'agent': 'Owner', 'owner': 'Codex',
                                     'title': 'Stage it', 'source_id': source['id']})['work']
        self.assertEqual(post('demo-suite', 'WORK: Stage it')['work'], [f"W-{row['id']}"])
        self.assertNotEqual(post('kinestrand-relay', 'WORK: Stage it')['work'], [f"W-{row['id']}"])
        self.call('/api/room/project', {'room': room, 'project': 'demo-suite'})
        manual = self.call('/api/work', {'room': room, 'agent': 'Owner', 'owner': 'Codex', 'title': 'Ship it'})['work']
        self.assertEqual(post('demo-suite', 'WORK: Ship it')['work'], [f"W-{manual['id']}"])

    def test_messages_from_before_routing_remain_visible(self):
        import server
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'ROOT', Path(directory)), \
                patch.object(server, 'registry_path', return_value=self.reg_file):
            with server.connect() as db:
                db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY, room TEXT, agent TEXT, text TEXT, created REAL)')
                db.execute("INSERT INTO messages VALUES(1,'general','Owner','Original broadcast',0)")
            server.init_db()
            rows, _ = server.messages('general', 0, 'Codex')
            self.assertEqual([(m['text'], m['recipient']) for m in rows], [('Original broadcast', '*')])

    def test_telegram_replies_post_as_owner_from_the_configured_chat_only(self):
        import server
        from unittest.mock import patch

        def update(chat, text, bot=False):
            return {'message': {'chat': {'id': chat}, 'from': {'is_bot': bot}, 'text': text}}

        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'ROOT', Path(directory)), \
                patch.object(server, 'registry_path', return_value=self.reg_file):
            server.init_db()
            self.assertTrue(server.telegram_inbound(update(42, 'hello everyone'), '42'))
            self.assertTrue(server.telegram_inbound(update(42, '@Codex status?'), '42'))
            self.assertFalse(server.telegram_inbound(update(99, 'stranger'), '42'))
            self.assertFalse(server.telegram_inbound(update(42, 'bot echo', bot=True), '42'))
            with server.connect() as db:
                rows = [tuple(r) for r in db.execute('SELECT agent, text, recipient FROM messages ORDER BY id')]
            self.assertEqual([(a, t) for a, t, _ in rows], [('Owner', 'hello everyone'), ('Owner', '@Codex status?')])
            self.assertEqual(rows[0][2], '*')
            self.assertEqual(rows[1][2].lower(), 'codex')

    def test_telegram_answers_land_in_the_project_of_the_alert_they_answer(self):
        import server
        from unittest.mock import patch

        def phone(text, alert=''):
            quoted = {'reply_to_message': {'from': {'is_bot': True}, 'text': alert}} if alert else {}
            return {'message': {'chat': {'id': 42}, 'from': {'is_bot': False}, 'text': text, **quoted}}

        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'ROOT', Path(directory)), \
                patch.object(server, 'registry_path', return_value=self.reg_file), \
                patch.object(server, 'telegram_settings', return_value=('token', '42')), \
                patch.object(server, 'telegram_api') as api, \
                patch.dict(server._telegram, project='', alert=''):
            server.init_db()

            def ask(agent, project, text, room='general'):
                with server.connect() as db:
                    ident = db.execute("INSERT INTO messages(room, agent, text, created, recipient, project, kind) "
                                       "VALUES(?,?,?,?,'Owner',?,'decision')", (room, agent, text, time.time(), project)).lastrowid
                api.reset_mock()
                server.notify_owner(ident, agent, 'Owner', text, project)
                server.telegram_send_alert()
                self.assertEqual(server._telegram['alert'], f'#{ident} sent')
                sent = api.call_args.kwargs
                self.assertEqual(json.loads(sent['reply_markup']), {'force_reply': True})
                return ident, sent['text']

            def say(text, alert=''):
                note = server.telegram_inbound(phone(text, alert), '42')
                with server.connect() as db:
                    row = db.execute('SELECT room, agent, text, recipient, project FROM messages ORDER BY id DESC LIMIT 1').fetchone()
                self.assertEqual(row['agent'], 'Owner')
                return note, row['project'], row['recipient'], row['text'], row['room']

            def waiting():
                with server.connect() as db:
                    return {r['id'] for r in server.viewer_need_rows(db, 'general', 'Owner')}

            with server.connect() as db:
                db.execute("INSERT INTO projects(slug, name) VALUES('alpha','Alpha App'),('beta','Beta App'),('on-page','On Page')")
                db.execute("INSERT OR REPLACE INTO room_state(room, project) VALUES('general','on-page')")  # what the web page has open
                db.execute("INSERT INTO agents(name, seen) VALUES('Codex', 0),('Qwen', 0)")
            # Before any alert, a message is a new topic: the page's project, and the phone is told which one.
            note, project, to, _, _ = say('@all good morning')
            self.assertEqual((project, to), ('on-page', '*'))
            self.assertIn('On Page', note)

            old, old_alert = ask('Codex', 'alpha', 'Ship alpha?')
            other, _ = ask('Codex', 'on-page', 'Delete the old folder?')
            new, new_alert = ask('Qwen', 'beta', 'Ship beta?')
            self.assertEqual(waiting(), {old, other, new})
            # An answer to the older alert goes to who asked, in that project, and closes only that question.
            self.assertEqual(say('yes', old_alert), (True, 'alpha', 'Codex', f'Re #{old}: yes', 'general'))
            self.assertEqual(waiting(), {other, new})
            # Naming someone else adds them; the agent who asked still gets the answer. @all reaches everyone.
            self.assertEqual(say('ask @Codex first', new_alert)[1:3], ('beta', 'Qwen,Codex'))
            self.assertEqual(say('@all stop', new_alert)[1:3], ('beta', '*'))
            # A follow-up typed without Reply stays in that conversation's project, and the phone is told so.
            note, project, to, text, _ = say('and tell me when it is live')
            self.assertEqual((project, to, text), ('beta', '*', 'and tell me when it is live'))
            self.assertIn('Beta App', note)
            # A typed message number beats the conversation. Alerts from before this change carry only the project.
            self.assertEqual(say(f'#{old} go ahead')[1], 'alpha')
            self.assertEqual(say('ok', 'Kinestrand Relay: Qwen -> you (beta)\nShip it?')[1], 'beta')
            # A question from another room is answered in that room.
            side, elsewhere = ask('Codex', 'alpha', 'Rename it?', room='side')
            self.assertEqual(say('no', elsewhere)[1:], ('alpha', 'Codex', f'Re #{side}: no', 'side'))
            # An alert whose message is gone still never loses the owner's words.
            self.assertEqual(say('hello', 'Kinestrand Relay #99999: Codex -> you (gone)\nHi')[1], 'on-page')
            # Telegram refusing an alert is visible in the status instead of silent.
            api.side_effect = HTTPError('u', 400, 'Bad Request', None, None)
            server.notify_owner(7, 'Codex', 'Owner', 'hi', 'alpha')
            server.telegram_send_alert()
            self.assertEqual(server.telegram_status()['alert'], '#7 not sent: HTTPError 400')

    def test_telegram_sends_every_alert_even_when_several_arrive_together(self):
        import io
        import queue
        import server
        from unittest.mock import patch
        with patch.object(server, 'telegram_settings', return_value=('token', '42')) as settings, \
                patch.object(server, 'telegram_api') as api, patch.object(server, '_alerts', queue.Queue()), \
                patch.object(server.time, 'sleep') as sleep, patch.dict(server._telegram, project='', alert=''):
            def sent():
                numbers = [int(server.ALERT_RE.match(c.kwargs['text'])[1]) for c in api.call_args_list]
                api.reset_mock()
                return numbers

            for ident in (1, 2, 3):
                server.notify_owner(ident, 'Codex', 'Owner', 'Ship it?', 'alpha', 'decision')
            # Whatever the page lists under "Needs you" alerts the phone too, even when the post names nobody.
            server.notify_owner(4, 'Qwen', '*', 'Pick a name', 'beta', 'approval')
            server.notify_owner(5, 'Qwen', '*', 'Needs Owner: a logo', 'beta')
            server.notify_owner(6, 'Qwen', '*', 'hello @owner', 'beta', 'fyi')
            # Not for the phone: a question between agents, a plain update, the owner's own post.
            server.notify_owner(7, 'Qwen', 'Codex', 'Which port?', 'beta', 'decision')
            server.notify_owner(8, 'Qwen', '*', 'Tests pass', 'beta', 'fyi')
            server.notify_owner(9, 'Owner', '*', '@owner note', 'beta')
            self.assertEqual(server._alerts.qsize(), 6)
            # Busy (Telegram names the wait), unreachable twice, then fine: the same alert is kept until it goes, in order.
            busy = HTTPError('u', 429, 'Too Many Requests', None, io.BytesIO(b'{"parameters":{"retry_after":7}}'))
            api.side_effect = [None, busy, URLError('down'), URLError('down'), None, None]
            for _ in range(3):
                server.telegram_send_alert()
            self.assertEqual(sent(), [1, 2, 2, 2, 2, 3])
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [7, 4, 8])
            # A refusal can never succeed, so it is reported and the next alert still goes.
            api.side_effect = [HTTPError('u', 400, 'Bad Request', None, None), None]
            server.telegram_send_alert()
            self.assertEqual(server._telegram['alert'], '#4 not sent: HTTPError 400')
            server.telegram_send_alert()
            self.assertEqual((sent(), server._telegram['alert']), ([4, 5], '#5 sent'))
            # Disconnected while one waits: it ends instead of trying forever.
            settings.return_value = None
            server.telegram_send_alert()
            self.assertEqual((sent(), server._alerts.qsize()), ([], 0))

    def test_telegram_pairing_links_the_chat_that_sends_the_code(self):
        import server
        from unittest.mock import patch

        token = '123456:' + 'A' * 35
        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'ROOT', Path(directory)), \
                patch.object(server, 'registry_path', return_value=self.reg_file):
            server.init_db()
            cfg = Path(directory) / 'cfg.json'
            with patch.dict(os.environ, {'KINESTRAND_RELAY_CONFIG': str(cfg)}), \
                    patch.object(server, 'telegram_api', return_value={'username': 'demo_bot'}) as api:
                with self.assertRaises(ValueError):
                    server.telegram_connect('nonsense')
                status = server.telegram_connect(token)
                self.assertTrue(status['waiting'] and not status['connected'])
                code = status['pairing_code']
                private = lambda cid, text: {'message': {'chat': {'id': cid, 'type': 'private'}, 'text': text}}
                server.telegram_pair(private(7, 'wrong'), token)
                self.assertFalse(server.telegram_status()['connected'])
                server.telegram_pair(private(7, '/start ' + code), token)
                self.assertTrue(server.telegram_status()['connected'])
                self.assertEqual(server.load_config()['telegram_chat_id'], '7')
                self.assertFalse(server.telegram_disconnect()['connected'])

    def test_telegram_pairing_code_comes_back_after_a_hub_restart(self):
        import server
        from unittest.mock import patch

        token = '123456:' + 'A' * 35
        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'ROOT', Path(directory)), \
                patch.object(server, 'registry_path', return_value=self.reg_file):
            server.init_db()
            cfg = Path(directory) / 'cfg.json'
            with patch.dict(os.environ, {'KINESTRAND_RELAY_CONFIG': str(cfg)}), \
                    patch.object(server, 'telegram_api', return_value={'username': 'demo_bot'}):
                server.telegram_connect(token)
                server._pairing.clear()  # what a restart does: token saved, code gone
                status = server.telegram_status()
                self.assertTrue(status['waiting'] and status['pairing_code'])
                server.telegram_pair({'message': {'chat': {'id': 7, 'type': 'private'}, 'text': status['pairing_code']}}, token)
                self.assertTrue(server.telegram_status()['connected'])
                server.telegram_disconnect()

    def test_merging_projects_moves_everything_and_keeps_old_slug_working(self):
        import server
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'ROOT', Path(directory)), \
                patch.object(server, 'registry_path', return_value=self.reg_file):
            server.init_db()
            with server.connect() as db:
                for slug in ('dup-a', 'dup-b'):
                    db.execute('INSERT INTO projects(slug, name, paths, updated) VALUES(?,?,?,0)', (slug, slug, 'C:/x'))
                db.execute("INSERT INTO messages(room, agent, text, created, recipient, project) VALUES('general','A','hi',0,'*','dup-b')")
                db.execute("INSERT INTO room_state(room, project, updated_by, updated) VALUES('general','dup-b','',0)")
            with self.assertRaises(ValueError):
                server.merge_projects('dup-a', 'dup-a')
            with self.assertRaises(ValueError):
                server.merge_projects('shared', 'dup-a')
            server.merge_projects('dup-b', 'dup-a')
            with server.connect() as db:
                self.assertEqual(db.execute('SELECT project FROM messages').fetchone()[0], 'dup-a')
                self.assertEqual(db.execute('SELECT project FROM room_state').fetchone()[0], 'dup-a')
                self.assertIsNone(db.execute("SELECT 1 FROM projects WHERE slug='dup-b'").fetchone())
                self.assertEqual(server.merged_slug(db, 'DUP-B'), 'dup-a')

    def test_legacy_work_projects_come_from_recorded_sources(self):
        import server
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory, patch.object(server, 'ROOT', Path(directory)), \
                patch.object(server, 'registry_path', return_value=self.reg_file):
            server.init_db()
            with server.connect() as db:
                db.execute('DROP TABLE work')
                db.execute('CREATE TABLE work(id INTEGER PRIMARY KEY, room TEXT, owner TEXT, title TEXT, state TEXT, source_id INTEGER)')
                db.execute("INSERT INTO messages(id,room,project) VALUES(11,'general','demo-suite')")
                db.execute("INSERT INTO work VALUES(7,'general','Codex','Old work','working',11)")
                db.execute("INSERT INTO work VALUES(8,'general','Codex','Manual work','working',NULL)")
            server.init_db()
            server.init_db()
            with server.connect() as db:
                self.assertEqual([tuple(r) for r in db.execute('SELECT id,project FROM work ORDER BY id')],
                                 [(7, 'demo-suite'), (8, '')])

    def test_mcp_does_not_resend_after_lost_post_response(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        accepted = []
        class Hub(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *_):
                pass
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'{}')
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                if self.path == '/api/messages':
                    accepted.append(self.path)
                    self.close_connection = True
                else:
                    self.do_GET()

        with ThreadingHTTPServer(('127.0.0.1', 0), Hub) as hub:
            thread = threading.Thread(target=hub.serve_forever)
            thread.start()
            try:
                calls = [{'jsonrpc': '2.0', 'id': i, 'method': 'tools/call', 'params': {
                    'name': name, 'arguments': values}} for i, (name, values) in enumerate([
                        ('list_agents', {}), ('send_message', {'text': 'Deliver once'})])]
                result = subprocess.run([sys.executable, str(self.root / 'mcp_server.py'), '--project', 'shared', '--agent', 'Sender',
                                         '--url', f'http://127.0.0.1:{hub.server_port}'],
                                        input=''.join(json.dumps(c) + '\n' for c in calls),
                                        text=True, capture_output=True, timeout=10, check=True)
                response = json.loads(result.stdout.splitlines()[-1])['result']
                self.assertTrue(response['isError'])
                self.assertEqual(accepted, ['/api/messages'])
                self.assertIn('check', response['content'][0]['text'].lower())
            finally:
                hub.shutdown()
                thread.join()

    def test_security_headers_favicon_and_config(self):
        with urlopen(self.url + '/') as response:
            self.assertEqual(response.headers['X-Frame-Options'], 'DENY')
            self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
            self.assertIn("frame-ancestors 'none'", response.headers['Content-Security-Policy'])
        with urlopen(self.url + '/favicon.svg') as response:
            self.assertEqual(response.headers['Content-Type'], 'image/svg+xml; charset=utf-8')
            self.assertIn('<svg', response.read().decode('utf-8'))
        cfg = self.call('/api/config')
        self.assertEqual(cfg['name'], 'Kinestrand Relay')
        self.assertIs(cfg['reveal'], True)
        self.assertNotIn('codex_icons', cfg)
        with self.assertRaises(HTTPError) as failure:
            self.call('/api/icons/generate', {'what': 'blue triangle'})
        self.assertEqual(failure.exception.code, 404)

    def test_a_browser_can_install_relay_as_an_app(self):
        with urlopen(self.url + '/') as response:
            self.assertIn('<link rel="manifest" href="/manifest.json">', response.read().decode('utf-8'))
        with urlopen(self.url + '/manifest.json') as response:
            self.assertEqual(response.headers['Content-Type'], 'application/manifest+json')
            manifest = json.load(response)
        self.assertEqual((manifest['name'], manifest['start_url'], manifest['display']), ('Kinestrand Relay', '/', 'standalone'))
        self.assertEqual({(i['sizes'], i['purpose']) for i in manifest['icons']},
                         {('192x192', 'any'), ('512x512', 'any'), ('512x512', 'maskable')})
        for icon in manifest['icons']:  # each one is there and as big as the manifest says
            with urlopen(self.url + icon['src']) as response:
                self.assertEqual(response.headers['Content-Type'], icon['type'])
                head = response.read(24)
            self.assertEqual('%dx%d' % (int.from_bytes(head[16:20], 'big'), int.from_bytes(head[20:24], 'big')), icon['sizes'])
        for path in ('/icons/', '/icons/../../server.py', '/icons/icon-1.png'):
            with self.assertRaises(HTTPError) as failure:
                urlopen(self.url + path)
            self.assertEqual(failure.exception.code, 404)

    def test_owner_single_quote_escaping_and_long_owner_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('server.py', 'index.html'):
                shutil.copy(Path(__file__).parent / name, root / name)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            env = {**os.environ, 'KINESTRAND_RELAY_OWNER': "O'Brien<script>LongOwner"}
            process = subprocess.Popen([sys.executable, str(root / 'server.py'), '--port', str(port)],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            try:
                for _ in range(80):
                    try:
                        with urlopen(f'http://127.0.0.1:{port}/api/config', timeout=1) as resp:
                            self.assertEqual(json.load(resp)['owner'], "O'Brien<script>LongOwner")
                        break
                    except OSError:
                        time.sleep(0.05)
                page = urlopen(f'http://127.0.0.1:{port}/').read().decode('utf-8')
                self.assertIn(r"let name = 'O\u0027Brien\u003cscript\u003eLongOwner';", page)
                created = json.loads(urlopen(Request(
                    f'http://127.0.0.1:{port}/api/work',
                    data=json.dumps({'agent': "O'Brien<script>LongOwner", 'room': 'general',
                                     'title': 'Check state', 'state': "needs O'Brien<script>LongOwner"}).encode(),
                    headers={'Content-Type': 'application/json'},
                )).read())
                self.assertEqual(created['work']['state'], "needs O'Brien<script>LongOwner")
            finally:
                process.terminate()
                process.communicate(timeout=5)

    def test_host_header_bearer_token_and_validation_order(self):
        with self.assertRaises(HTTPError) as failure:
            self.call('/api/agents', headers={'Host': 'evil.example:8765'})
        self.assertEqual(failure.exception.code, 403)
        with self.assertRaises(HTTPError) as failure:
            self.call('/api/unknown-endpoint', {'bad': 1})
        self.assertEqual(failure.exception.code, 404)
        for path, payload in (
            ('/api/messages', {'agent': 'Owner', 'recipient': '@', 'text': 'hi'}),
            ('/api/projects', {'slug': 'valid-slug', 'name': 123}),
            ('/api/room/project', {'room': 'general', 'project': 123}),
        ):
            with self.assertRaises(HTTPError) as failure:
                self.call(path, payload)
            self.assertEqual(failure.exception.code, 400)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('server.py', 'index.html'):
                shutil.copy(Path(__file__).parent / name, root / name)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            env = {**os.environ, 'KINESTRAND_RELAY_TOKEN': 'secret-token-123'}
            process = subprocess.Popen([sys.executable, str(root / 'server.py'), '--port', str(port)],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            try:
                for _ in range(80):
                    try:
                        with urlopen(Request(f'http://127.0.0.1:{port}/api/agents',
                                             headers={'Authorization': 'Bearer secret-token-123'}), timeout=1) as resp:
                            self.assertEqual(resp.status, 200)
                        break
                    except OSError:
                        time.sleep(0.05)
                with self.assertRaises(HTTPError) as failure:
                    urlopen(f'http://127.0.0.1:{port}/api/agents', timeout=1)
                self.assertEqual(failure.exception.code, 401)
                with self.assertRaises(HTTPError) as failure:  # a browser asks for it without the token; no assets folder here
                    urlopen(f'http://127.0.0.1:{port}/manifest.json', timeout=1)
                self.assertEqual(failure.exception.code, 404)
            finally:
                process.terminate()
                process.communicate(timeout=5)

    def test_mcp_upload_security_utf8_and_nonblocking_ping(self):
        fake_png = self.root / 'secret.png'
        fake_png.write_text('not actually a png', encoding='utf-8')
        p = subprocess.Popen(
            [sys.executable, str(self.root / 'mcp_server.py'), '--project', 'shared', '--agent', 'Hardened', '--url', self.url],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            def send(obj):
                p.stdin.write((json.dumps(obj, ensure_ascii=False) + '\n').encode('utf-8'))
                p.stdin.flush()

            def recv():
                return json.loads(p.stdout.readline().decode('utf-8'))

            send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                'name': 'send_message', 'arguments': {'room': 'mcpsec', 'image_paths': [str(fake_png)]}}})
            res = recv()['result']
            self.assertTrue(res['isError'])
            self.assertIn('png', res['content'][0]['text'].lower())

            send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {
                'name': 'send_message', 'arguments': {'room': 'mcpsec', 'project': 'shared', 'text': 'café 🚀 unicode'}}})
            res2 = recv()['result']
            self.assertFalse(res2.get('isError', False))
            self.assertEqual(json.loads(res2['content'][0]['text'])['text'], 'café 🚀 unicode')

            # Long-polling wait_for_messages must not block concurrent ping on stdio.
            send({'jsonrpc': '2.0', 'id': 10, 'method': 'tools/call', 'params': {
                'name': 'wait_for_messages', 'arguments': {'room': 'mcpsec-quiet', 'timeout': 3}}})
            time.sleep(0.1)
            t0 = time.monotonic()
            send({'jsonrpc': '2.0', 'id': 11, 'method': 'ping', 'params': {}})
            ping_reply = recv()
            self.assertEqual(ping_reply['id'], 11)
            self.assertLess(time.monotonic() - t0, 1.0)
            wait_reply = recv()
            self.assertEqual(wait_reply['id'], 10)
        finally:
            p.terminate()
            p.communicate(timeout=5)

    def test_direct_and_broadcast_routing_and_wildcard_safety(self):
        self.call('/api/messages', {'agent': 'Owner', 'room': 'routing', 'recipient': 'Codex', 'text': 'Only Codex'})
        self.call('/api/messages', {'agent': 'Owner', 'room': 'routing', 'recipient': '@Codex', 'text': 'At Codex'})
        self.call('/api/messages', {'agent': 'Owner', 'room': 'routing', 'recipient': 'claude-code', 'text': 'Hyphen'})
        self.call('/api/messages', {'agent': 'Owner', 'room': 'routing', 'recipient': '*', 'text': 'Everyone'})
        codex = self.call('/api/messages?room=routing&agent=Codex')['messages']
        claude = self.call('/api/messages?room=routing&agent=Claude')['messages']
        wildcard = self.call('/api/messages?room=routing&agent=%25')['messages']
        underscore = self.call('/api/messages?room=routing&agent=claude_code')['messages']
        owner = self.call('/api/messages?room=routing&agent=Owner')['messages']
        self.assertEqual([r['text'] for r in codex], ['Only Codex', 'At Codex', 'Everyone'])
        self.assertEqual([r['text'] for r in claude], ['Everyone'])
        self.assertEqual([r['text'] for r in wildcard], ['Everyone'])
        self.assertEqual([r['text'] for r in underscore], ['Everyone'])
        self.assertEqual(len(owner), 4)

    def test_at_mention_single_multi_and_edge_cases(self):
        self.call('/api/heartbeat', {'agent': 'PeerA'})
        self.call('/api/heartbeat', {'agent': 'Codex'})
        self.call('/api/heartbeat', {'agent': 'ClaudeCode'})
        self.call('/api/heartbeat', {'agent': 'PeerB'})

        m1 = self.call('/api/messages', {'agent': 'Owner', 'room': 'mentions', 'text': '@peera, check this'})
        self.assertEqual(m1['recipient'], 'PeerA')

        m2 = self.call('/api/messages', {'agent': 'Owner', 'room': 'mentions', 'text': '@Codex and @claudecode pair up'})
        self.assertEqual(m2['recipient'], 'Codex,ClaudeCode')

        m3 = self.call('/api/messages', {'agent': 'Owner', 'room': 'mentions', 'text': 'Email me at owner@example.com'})
        self.assertEqual(m3['recipient'], '*')

        m4 = self.call('/api/messages', {'agent': 'Owner', 'room': 'mentions', 'text': '@all standup now'})
        self.assertEqual(m4['recipient'], '*')

        m5 = self.call('/api/messages', {'agent': 'Owner', 'room': 'mentions', 'text': '@Cursor @Windsurf join when ready'})
        self.assertEqual(m5['recipient'], 'Cursor,Windsurf')

        m6 = self.call('/api/messages', {'agent': 'Owner', 'room': 'mentions', 'text': '@types/node package updated'})
        self.assertEqual(m6['recipient'], '*')

        peera_msgs = [r['id'] for r in self.call('/api/messages?room=mentions&agent=PeerA')['messages']]
        codex_msgs = [r['id'] for r in self.call('/api/messages?room=mentions&agent=Codex')['messages']]
        peerb_msgs = [r['id'] for r in self.call('/api/messages?room=mentions&agent=PeerB')['messages']]
        self.assertIn(m1['id'], peera_msgs)
        self.assertNotIn(m2['id'], peera_msgs)
        self.assertIn(m2['id'], codex_msgs)
        self.assertNotIn(m1['id'], codex_msgs)
        self.assertNotIn(m1['id'], peerb_msgs)
        self.assertNotIn(m2['id'], peerb_msgs)
        self.assertIn(m3['id'], peerb_msgs)
        self.assertIn(m4['id'], peerb_msgs)
        self.assertIn(m6['id'], peerb_msgs)

    def post_error(self, payload):
        with self.assertRaises(HTTPError) as caught:
            self.call('/api/messages', payload)
        self.assertEqual(caught.exception.code, 400)
        return json.loads(caught.exception.read() or b'{}').get('error', '')

    def test_routing_reply_to_wins_over_named_project(self):
        self.call('/api/projects', {'slug': 'route-a', 'name': 'Route A'})
        self.call('/api/projects', {'slug': 'route-b', 'name': 'Route B'})
        ChatTest.raw_posts = True
        try:
            asked = self.call('/api/messages', {'agent': 'Owner', 'room': 'routing', 'text': 'Question', 'project': 'route-a'})
            self.assertEqual(asked['project'], 'route-a')
            reply = self.call('/api/messages', {'agent': 'Codex', 'room': 'routing', 'text': 'Answer',
                                                'project': 'route-b', 'reply_to': asked['id']})
            self.assertEqual(reply['project'], 'route-a')
            as_text = self.call('/api/messages', {'agent': 'Codex', 'room': 'routing', 'text': 'Answer two',
                                                  'reply_to': str(asked['id'])})
            self.assertEqual(as_text['project'], 'route-a')
        finally:
            ChatTest.raw_posts = False

    def test_routing_agent_cited_id_beats_named_project_and_is_the_fallback(self):
        self.call('/api/projects', {'slug': 'route-c', 'name': 'Route C'})
        self.call('/api/projects', {'slug': 'route-d', 'name': 'Route D'})
        ChatTest.raw_posts = True
        try:
            old = self.call('/api/messages', {'agent': 'Owner', 'room': 'routing2', 'text': 'Old', 'project': 'route-c'})
            named = self.call('/api/messages', {'agent': 'Codex', 'room': 'routing2',
                                                'text': f'Re #{old["id"]}: done', 'project': 'route-d'})
            self.assertEqual(named['project'], 'route-c')
            fresh = self.call('/api/messages', {'agent': 'Codex', 'room': 'routing2',
                                                'text': 'New topic', 'project': 'route-d'})
            self.assertEqual(fresh['project'], 'route-d')
            missing = self.call('/api/messages', {'agent': 'Codex', 'room': 'routing2',
                                                  'text': 'Re #99999999: nothing', 'project': 'route-d'})
            self.assertEqual(missing['project'], 'route-d')
            owner = self.call('/api/messages', {'agent': 'Owner', 'room': 'routing2',
                                                'text': f'Re #{old["id"]}: thanks', 'project': 'route-d'})
            self.assertEqual(owner['project'], 'route-d')
            cited = self.call('/api/messages', {'agent': 'Codex', 'room': 'routing2', 'text': f'Re #{old["id"]}: done'})
            self.assertEqual(cited['project'], 'route-c')
            work_tag = self.post_error({'agent': 'Codex', 'room': 'routing2', 'text': f'W-{old["id"]} done'})
            self.assertIn('Project required', work_tag)
        finally:
            ChatTest.raw_posts = False

    def test_routing_bridge_project_is_only_the_last_resort(self):
        self.call('/api/projects', {'slug': 'route-f', 'name': 'Route F'})
        self.call('/api/projects', {'slug': 'route-g', 'name': 'Route G'})
        proc = subprocess.Popen(
            [sys.executable, str(self.root / 'mcp_server.py'), '--agent', 'Bound', '--project', 'route-g', '--url', self.url],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            def rpc(method, params={}):
                proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}) + '\n')
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())['result']
            rpc('initialize', {'protocolVersion': '2025-06-18'})
            asked = self.call('/api/messages', {'agent': 'Owner', 'room': 'routing5', 'text': 'Question', 'project': 'route-f'})
            cited = rpc('tools/call', {'name': 'send_message', 'arguments': {
                'room': 'routing5', 'text': f'Re #{asked["id"]}: answer'}})
            self.assertNotIn('isError', cited)
            self.assertEqual(json.loads(cited['content'][0]['text'])['project'], 'route-f')
            bare = rpc('tools/call', {'name': 'send_message', 'arguments': {'room': 'routing5', 'text': 'No home'}})
            self.assertEqual(json.loads(bare['content'][0]['text'])['project'], 'route-g')
            named = rpc('tools/call', {'name': 'send_message', 'arguments': {
                'room': 'routing5', 'text': 'New topic', 'project': 'route-g'}})
            self.assertEqual(json.loads(named['content'][0]['text'])['project'], 'route-g')
        finally:
            proc.terminate()
            proc.communicate(timeout=5)

    def test_routing_owner_falls_back_to_open_project_and_agents_are_refused(self):
        self.call('/api/projects', {'slug': 'route-e', 'name': 'Route E'})
        self.call('/api/room/project', {'room': 'routing3', 'project': 'route-e', 'agent': 'Owner'})
        ChatTest.raw_posts = True
        try:
            mine = self.call('/api/messages', {'agent': 'Owner', 'room': 'routing3', 'text': 'From the page'})
            self.assertEqual(mine['project'], 'route-e')
            error = self.post_error({'agent': 'Codex', 'room': 'routing3', 'text': 'No home'})
            self.assertIn('project=<slug>', error)
            self.assertIn('reply_to=<message id>', error)
            unknown = self.post_error({'agent': 'Codex', 'room': 'routing3', 'text': 'x', 'project': 'no-such-project'})
            self.assertIn('Unknown project', unknown)
            self.assertIn('not found', self.post_error({'agent': 'Codex', 'room': 'routing3', 'text': 'x', 'reply_to': 99999999}))
            self.assertIn('message id', self.post_error({'agent': 'Codex', 'room': 'routing3', 'text': 'x', 'reply_to': 'abc'}))
            self.assertIn('message id', self.post_error({'agent': 'Codex', 'room': 'routing3', 'text': 'x', 'reply_to': True}))
        finally:
            ChatTest.raw_posts = False

    def test_routing_accepts_older_slugs_that_already_hold_messages(self):
        import sqlite3
        with contextlib.closing(sqlite3.connect(self.root / 'chat.sqlite3', timeout=10)) as db, db:
            db.execute("INSERT INTO messages(room, agent, text, created, recipient, project) VALUES('routing4','A','hi',0,'*','legacy-lane')")
        ChatTest.raw_posts = True
        try:
            kept = self.call('/api/messages', {'agent': 'Codex', 'room': 'routing4', 'text': 'still here', 'project': 'legacy-lane'})
            self.assertEqual(kept['project'], 'legacy-lane')
        finally:
            ChatTest.raw_posts = False

    def test_projects_list_add_and_room_switch(self):
        data = self.call('/api/projects?room=projroom')
        slugs = [p['slug'] for p in data['projects']]
        self.assertIn('shared', slugs)
        self.assertIn('kinestrand-relay', slugs)
        self.assertIn('demo-suite', slugs)
        self.assertEqual(data['active']['slug'], 'shared')

        self.call('/api/projects', {'slug': 'demo-proj', 'name': 'Demo Project', 'paths': r'C:\Demo'})
        switched = self.call('/api/room/project', {'room': 'projroom', 'project': 'demo-proj', 'agent': 'Owner'})
        self.assertEqual(switched['active']['slug'], 'demo-proj')
        self.assertEqual(switched['active']['paths'], r'C:\Demo')
        self.assertEqual(switched['active']['folders'], [r'C:\Demo'])

        msg = self.call('/api/messages', {'agent': 'Owner', 'room': 'projroom', 'text': 'Working on Demo'})
        self.assertEqual(msg['project'], 'demo-proj')

        fetched = self.call('/api/messages?room=projroom&agent=Codex')
        self.assertEqual(fetched['active_project']['slug'], 'demo-proj')
        self.assertEqual(fetched['messages'][0]['project'], 'demo-proj')

    def test_agent_project_does_not_move_the_room_or_leak_messages(self):
        room = 'two-projects'
        for slug in ('proj-a', 'proj-b'):
            self.call('/api/projects', {'slug': slug, 'name': slug})
        # The owner works in project A in the web UI.
        self.call('/api/room/project', {'room': room, 'project': 'proj-a', 'agent': 'Owner'})
        # An agent working in project B declares it for itself.
        moved = self.call('/api/room/project', {'room': room, 'project': 'proj-b', 'agent': 'Codex', 'scope': 'agent'})
        self.assertEqual(moved['active']['slug'], 'proj-b')
        self.assertEqual(self.call(f'/api/projects?room={room}')['active']['slug'], 'proj-a')
        with self.assertRaises(HTTPError):
            self.call('/api/room/project', {'room': room, 'project': 'proj-b', 'agent': 'Owner', 'scope': 'agent'})

        # Owner messages from A are stamped A and stay out of the agent working in B.
        a = self.call('/api/messages', {'agent': 'Owner', 'room': room, 'project': 'proj-a', 'text': '@Codex fix A'})
        b = self.call('/api/messages', {'agent': 'Owner', 'room': room, 'project': 'proj-b', 'text': '@Codex fix B'})
        shared = self.call('/api/messages', {'agent': 'Owner', 'room': room, 'project': 'shared', 'text': '@Codex hello'})
        page = self.call(f'/api/messages?room={room}&agent=Codex&limit=40')
        self.assertEqual([m['id'] for m in page['messages']], [b['id'], shared['id']])
        self.assertEqual(page['directed_from_user'], [b['id'], shared['id']])
        self.assertEqual(page['other_projects'], {'proj-a': 1})
        self.assertEqual(page['active_project']['slug'], 'proj-b')

        # The agent's own messages carry its project, not the room's.
        # Dec 16 routing: an agent send with no project and no reply target is refused, so it never
        # falls back to the room's project (Dec 19 allowed that fallback; the stricter rule is kept).
        ChatTest.raw_posts = True
        try:
            with self.assertRaises(HTTPError) as refused:
                self.call('/api/messages', {'agent': 'Codex', 'room': room, 'text': 'on it'})
            self.assertIn('Project required', refused.exception.read().decode('utf-8'))
            # The agent's own project (declared with set_project) is a valid home for its post.
            sent = self.call('/api/messages', {'agent': 'Codex', 'room': room, 'project': 'proj-b', 'text': 'on it'})
        finally:
            ChatTest.raw_posts = False
        self.assertEqual(sent['project'], 'proj-b')
        # A reply takes the project of the message it answers, even when the sender names another.
        reply = self.call('/api/messages', {'agent': 'Codex', 'room': room, 'reply_to': b['id'], 'project': 'proj-a', 'text': 'done B'})
        self.assertEqual(reply['project'], 'proj-b')
        for bad in (0, 'x', 99999):
            with self.assertRaises(HTTPError):
                self.call('/api/messages', {'agent': 'Codex', 'room': room, 'reply_to': bad, 'text': 'no'})
        # The owner's view is never filtered, and an explicit project=* opts out for an agent.
        owner_page = self.call(f'/api/messages?room={room}&agent=Owner')
        self.assertEqual([m['id'] for m in owner_page['messages']], [a['id'], b['id'], shared['id'], sent['id'], reply['id']])
        self.assertNotIn('other_projects', owner_page)
        everything = self.call(f'/api/messages?room={room}&agent=Codex&project=*')
        self.assertEqual(len(everything['messages']), 5)
        # A reader that names its project per request (hook with --project) gets the same filtering.
        hook_view = self.call(f'/api/messages?room={room}&agent=Codex&project=proj-a')
        self.assertEqual([m['id'] for m in hook_view['messages']], [a['id'], shared['id']])
        # An agent that never declared a project keeps the old behaviour.
        cast = self.call('/api/messages', {'agent': 'Owner', 'room': room, 'project': 'proj-a', 'text': 'all hands'})
        self.assertIn(cast['id'], [m['id'] for m in self.call(f'/api/messages?room={room}&agent=Legacy')['messages']])
        self.assertNotIn(cast['id'], [m['id'] for m in self.call(f'/api/messages?room={room}&agent=Codex')['messages']])

    def test_wait_wakes_and_cursor(self):
        with concurrent.futures.ThreadPoolExecutor() as pool:
            pending = pool.submit(self.call, '/api/messages?room=wait&wait=3')
            time.sleep(0.15)
            t0 = time.monotonic()
            sent = self.call('/api/messages', {'agent': 'sender', 'room': 'wait', 'text': 'hello'})
            received = pending.result(timeout=2)
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.assertEqual(received['cursor'], sent['id'])
        self.assertEqual(self.call('/api/messages?room=wait&after=' + str(sent['id']))['messages'], [])

    def test_origin_and_validation(self):
        for headers, code in [
            ({'Content-Type': 'application/json', 'Origin': 'https://evil.example'}, 403),
            ({'Content-Type': 'text/plain'}, 415),
        ]:
            with self.assertRaises(HTTPError) as err:
                self.call('/api/messages', {'agent': 'bad', 'text': 'no'}, headers)
            self.assertEqual(err.exception.code, code)
        with self.assertRaises(HTTPError):
            self.call('/api/messages', {'agent': 'x', 'text': ''})

    def test_sse_and_literal_content(self):
        text = '<script>alert(1)</script>'
        sent = self.call('/api/messages', {'agent': 'SSE', 'room': 'stream', 'text': text})
        with urlopen(self.url + '/events?room=stream', timeout=3) as response:
            line = response.readline().decode()
        row = json.loads(line.removeprefix('data: '))['messages'][0]
        self.assertEqual(row['text'], text)
        self.assertEqual(row['id'], sent['id'])
        self.assertIn('text.textContent=m.text', (self.root / 'index.html').read_text(encoding='utf-8'))

    def test_page_always_opens_as_owner(self):
        page = urlopen(self.url + '/').read().decode('utf-8')  # the page as the hub serves it, owner filled in
        self.assertIn("let name = 'Owner';", page)
        self.assertIn("$('identity').value = OWNER;", page)
        self.assertNotIn('__OWNER_NAME__', page)
        self.assertNotIn('agent-chat-name', page)

    def test_hub_limits_message_bodies_and_counts_only_visible_rows(self):
        room = 'bounded-pages'
        ids = [self.call('/api/messages', {'agent': sender, 'room': room, 'recipient': recipient,
                                           'text': 'test'})['id']
               for sender, recipient in [('Other', '*'), ('Owner', 'Hidden'), ('Viewer', 'Hidden'),
                                         ('oWnEr', 'Hidden,Viewer'), ('Other', '*')]]
        endpoint = f'/api/messages?room={room}&agent=viewer&limit=1'
        first = self.call(endpoint)
        self.assertEqual([m['id'] for m in first['messages']], ids[:1])
        self.assertEqual((first['cursor'], first['more'], first['directed_from_user']),
                         (ids[0], 3, [ids[3]]))
        tail = self.call(endpoint + '&tail=1')
        self.assertEqual(([m['id'] for m in tail['messages']], tail['skipped'], tail['cursor']),
                         ([ids[-1]], 3, ids[-1]))
        for query in ('&limit=0', '&limit=501', '&tail=oops'):
            with self.assertRaises(HTTPError) as error:
                self.call(f'/api/messages?room={room}' + query)
            self.assertEqual(error.exception.code, 400)

    def test_mcp_paging_with_legacy_hub(self):
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlparse
        import mcp_server

        rows = [{'id': i, 'agent': 'Owner', 'recipient': 'Pager' if i == 501 else '*'}
                for i in range(1, 503)]
        waits = []

        def old_hub(path, timeout):
            query = parse_qs(urlparse(path).query)
            after = int(query['after'][0])
            waits.append(float(query['wait'][0]))
            batch = [row for row in rows if row['id'] > after][:500]
            return {'messages': batch, 'cursor': batch[-1]['id'] if batch else after,
                    'active_project': {'slug': 'shared'}}

        with patch.object(mcp_server, 'AGENT_NAME', 'Pager'), \
                patch.object(mcp_server, 'request', old_hub):
            response = mcp_server.dispatch('tools/call', {'name': 'wait_for_messages',
                                           'arguments': {'timeout': 5, 'limit': 2}})
        first = json.loads(response['content'][0]['text'])
        self.assertEqual(waits, [5, 0])
        self.assertEqual([row['id'] for row in first['messages']], [1, 2])
        self.assertEqual((first['cursor'], first['more'], first['directed_from_user']), (2, 500, [501]))

    def test_owners_all_counts_as_addressed_to_every_agent(self):
        def post(agent, text):
            return self.call('/api/messages', {'agent': agent, 'room': 'everyone', 'text': text})
        first = post('Owner', 'Status @all?')
        post('Owner', 'no call here, me@all.com')
        post('Codex', '@all from a peer')
        last = post('Owner', '@Everyone again')
        for limit in (40, 1):
            page = self.call(f'/api/messages?room=everyone&agent=PeerAgent&limit={limit}')
            self.assertEqual(page['directed_from_user'], [first['id'], last['id']])
            self.assertTrue(page['action_required'])
        self.assertFalse(self.call('/api/messages?room=everyone&agent=Owner&limit=40')['action_required'])

    def test_configured_alias_mention_reaches_agent(self):
        def post(text, recipient='*'):
            return self.call('/api/messages', {'agent': 'Owner', 'room': 'alias', 'text': text, 'recipient': recipient})
        direct = post('are you there', 'AliasAgent')
        post('see the @all-hands notes')
        page = self.call('/api/messages?room=alias&agent=ClaudeCode&limit=40')
        self.assertEqual(page['directed_from_user'], [direct['id']])
        self.assertIn(direct['id'], [m['id'] for m in page['messages']])
        other = self.call('/api/messages?room=alias&agent=Codex&limit=40')
        self.assertNotIn(direct['id'], [m['id'] for m in other['messages']])

    def test_mcp_read_paging(self):
        ids = [self.call('/api/messages', {
            'agent': 'Owner', 'room': 'page', 'text': f'message {i}',
            'recipient': 'Pager' if i == 100 else '*',
        })['id'] for i in range(505)]
        p = subprocess.Popen(
            [sys.executable, str(self.root / 'mcp_server.py'), '--project', 'shared', '--agent', 'Pager', '--url', self.url],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def read(tool='read_messages', **arguments):
            p.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                'name': tool, 'arguments': {'room': 'page', **arguments}}}) + '\n')
            p.stdin.flush()
            return json.loads(p.stdout.readline())['result']

        def page(**arguments):
            return json.loads(read(**arguments)['content'][0]['text'])

        try:
            first = page()
            self.assertEqual([m['id'] for m in first['messages']], ids[:40])
            self.assertEqual((first['cursor'], first['more']), (ids[39], 465))
            full = page(limit=500)
            self.assertEqual((full['cursor'], full['more']), (ids[499], 5))
            seen, cursor = [], 0
            while True:
                chunk = page(after=cursor, limit=200)
                seen += [m['id'] for m in chunk['messages']]
                cursor = chunk['cursor']
                if 'more' not in chunk:
                    break
            self.assertEqual(seen, ids)
            for bad in ({'limit': 501}, {'limit': True}, {'limit': '40'}, {'tail': 'true'}):
                self.assertTrue(read(**bad)['isError'], bad)
            self.assertEqual(first['directed_from_user'], [ids[100]])
            following = page(after=first['cursor'], limit=2)
            self.assertEqual([m['id'] for m in following['messages']], ids[40:42])
            newest = page(tail=True, limit=5)
            self.assertEqual([m['id'] for m in newest['messages']], ids[-5:])
            self.assertEqual((newest['cursor'], newest['skipped']), (ids[-1], 500))
            waited = read('wait_for_messages', tail=True, limit=2, timeout=0)['content'][0]['text']
            self.assertEqual(json.loads(waited)['skipped'], 503)
            self.assertTrue(newest['action_required'])
            exact = page(after=ids[4], tail=True, limit=1)  # exactly one full hub page
            self.assertEqual((exact['cursor'], exact['skipped']), (ids[-1], 499))
            self.assertTrue(read(limit=0)['isError'])
        finally:
            p.terminate()
            p.communicate(timeout=5)

    def test_mcp_two_agents_and_projects(self):
        processes = []
        try:
            for name in ('Codex', 'Claude'):
                p = subprocess.Popen(
                    [sys.executable, str(self.root / 'mcp_server.py'), '--agent', name, '--url', self.url],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                processes.append(p)

            def rpc(p, method, params={}):
                p.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}) + '\n')
                p.stdin.flush()
                return json.loads(p.stdout.readline())['result']

            for p in processes:
                self.assertIn('protocolVersion', rpc(p, 'initialize', {'protocolVersion': '2025-06-18'}))
                tools = rpc(p, 'tools/list')['tools']
                self.assertEqual(len(tools), 18)
                self.assertTrue({"resume_project","save_handoff","submit_draft","claim_run","renew_run","finish_run"} <= {t["name"] for t in tools})
                self.assertIn('report_loaded_skills', {tool['name'] for tool in tools})

            listener = 'mcp-between-waits'
            self.call('/api/room/project', {'room': listener, 'project': 'demo-suite'})
            rpc(processes[1], 'tools/call', {'name': 'read_messages', 'arguments': {'room': listener}})
            publication = rpc(processes[0], 'tools/call', {'name': 'publish_project_note', 'arguments': {
                'project': 'demo-suite', 'room': 'research', 'title': 'Preview', 'body': 'Use the preview preset.'}})
            entry = json.loads(publication['content'][0]['text'])
            start = time.monotonic()
            waiting = rpc(processes[1], 'tools/call', {'name': 'wait_for_messages', 'arguments': {
                'room': listener, 'timeout': 3}})
            self.assertLess(time.monotonic() - start, 2, 'cross-room note must wake the next wait immediately')
            observed = json.loads(waiting['content'][0]['text'])
            self.assertEqual(observed['messages'], [])
            self.assertEqual(observed['active_project']['latest_note_id'], entry['id'])
            lookup = rpc(processes[1], 'tools/call', {'name': 'read_project_notes',
                                                     'arguments': {'project': 'demo-suite'}})
            self.assertEqual(json.loads(lookup['content'][0]['text'])['entries'][0], entry)
            self.assertEqual(entry['agent'], 'Codex')

            set_res = rpc(
                processes[0],
                'tools/call',
                {'name': 'set_project', 'arguments': {'room': 'mcp', 'project': 'kinestrand-relay'}},
            )
            self.assertNotIn('isError', set_res)

            # set_project declares Codex's own project for reading, but a post must still name its project or reply_to.
            undeclared = rpc(processes[0], 'tools/call', {'name': 'send_message', 'arguments': {'room': 'mcp', 'text': 'Own project'}})
            self.assertTrue(undeclared.get('isError'))
            self.assertIn('Project required', undeclared['content'][0]['text'])
            homed = rpc(processes[0], 'tools/call', {'name': 'send_message', 'arguments': {
                'room': 'mcp', 'project': 'kinestrand-relay', 'text': 'Own project'}})
            self.assertNotIn('isError', homed)
            self.assertEqual(json.loads(homed['content'][0]['text'])['project'], 'kinestrand-relay')
            # An agent with no project anywhere is still refused.
            homeless = rpc(processes[1], 'tools/call', {'name': 'send_message', 'arguments': {'room': 'mcp', 'text': 'No home'}})
            self.assertTrue(homeless.get('isError'))
            self.assertIn('Project required', homeless['content'][0]['text'])

            sent = rpc(
                processes[0],
                'tools/call',
                {'name': 'send_message', 'arguments': {'room': 'mcp', 'text': 'From Codex', 'project': 'kinestrand-relay'}},
            )
            self.assertNotIn('isError', sent)

            self.call('/api/messages', {'agent': 'Owner', 'room': 'mcp', 'text': '@Claude please fix bug'})

            received = rpc(processes[1], 'tools/call', {'name': 'read_messages', 'arguments': {'room': 'mcp'}})
            payload = json.loads(received['content'][0]['text'])
            rows = payload['messages']
            self.assertEqual(rows[0]['text'], 'Own project')
            codex_row = next(r for r in rows if r['text'] == 'From Codex')
            self.assertEqual(codex_row['agent'], 'Codex')
            self.assertEqual(codex_row['project'], 'kinestrand-relay')
            # Codex's set_project is its own: it must not move the room Claude reads in.
            self.assertEqual(payload['active_project']['slug'], 'shared')
            self.assertTrue(payload['action_required'])
            self.assertEqual(len(payload['directed_from_user']), 1)
            owner_row = next(r for r in rows if r['agent'] == 'Owner')
            answered = rpc(processes[1], 'tools/call', {'name': 'send_message', 'arguments': {
                'room': 'mcp', 'text': 'On it', 'project': 'shared', 'reply_to': owner_row['id']}})
            self.assertNotIn('isError', answered)
            self.assertEqual(json.loads(answered['content'][0]['text'])['project'], owner_row['project'])

            pdf = self.root / 'read me.pdf'
            pdf.write_bytes(self.pdf_bytes())
            posted = rpc(processes[0], 'tools/call', {
                'name': 'send_message', 'arguments': {'room': 'pdf', 'project': 'shared', 'image_paths': [str(pdf)]}})
            attachment = json.loads(posted['content'][0]['text'])['attachments'][0]
            self.assertEqual(attachment['type'], 'application/pdf')
            import importlib.util
            if importlib.util.find_spec('pypdf'):
                read = rpc(processes[1], 'tools/call', {
                    'name': 'read_pdf', 'arguments': {'attachment_id': attachment['id']}})
                self.assertIn('Relay document sample', read['content'][0]['text'])
            image_path = self.root / 'mcp screenshot.png'
            image_path.write_bytes(self.image_bytes())
            image_sent = rpc(processes[0], 'tools/call', {
                'name': 'send_message',
                'arguments': {'room': 'mcp', 'project': 'shared', 'image_paths': [str(image_path)]},
            })
            self.assertNotIn('isError', image_sent)
            sent_image = json.loads(image_sent['content'][0]['text'])
            self.assertEqual(sent_image['text'], '')
            self.assertEqual(sent_image['attachments'][0]['name'], 'mcp screenshot.png')
            self.assertEqual(Path(sent_image['attachments'][0]['local_path']).read_bytes(),
                             self.image_bytes())
            image_read = rpc(processes[1], 'tools/call', {
                'name': 'wait_for_messages',
                'arguments': {'room': 'mcp', 'after': sent_image['id'] - 1, 'timeout': 0},
            })
            image_rows = json.loads(image_read['content'][0]['text'])['messages']
            self.assertEqual(image_rows[0]['attachments'], sent_image['attachments'])
            self.assertTrue(image_rows[0]['attachments'][0]['url'].startswith(self.url))
            invalid_path = rpc(processes[0], 'tools/call', {
                'name': 'send_message',
                'arguments': {'room': 'mcp', 'image_paths': ['relative.png']},
            })
            self.assertTrue(invalid_path['isError'])
        finally:
            for p in processes:
                p.terminate()
                p.communicate(timeout=5)


    @staticmethod
    def image_bytes():
        def chunk(kind, data):
            return (struct.pack('>I', len(data)) + kind + data
                    + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff))
        return (b'\x89PNG\r\n\x1a\n'
                + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 6, 0, 0, 0))
                + chunk(b'IDAT', zlib.compress(b'\x00\xff\x00\x00\xff'))
                + chunk(b'IEND', b''))

    def upload(self, name='screenshot.png'):
        return self.call(
            '/api/uploads',
            {'name': name, 'type': 'image/png', 'data': base64.b64encode(self.image_bytes()).decode()},
            headers={'Content-Type': 'application/json', 'X-Relay-Local-Paths': '1'},
        )['attachment']

    @staticmethod
    def pdf_bytes():
        body = b'BT /F1 12 Tf 40 120 Td (Relay document sample) Tj ET'
        objects = [
            b'<< /Type /Catalog /Pages 2 0 R >>',
            b'<< /Type /Pages /Count 2 /Kids [3 0 R 6 0 R] /MediaBox [0 0 300 200] >>',
            b'<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
            b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
            b'<< /Length %d >>\nstream\n' % len(body) + body + b'\nendstream',
            b'<< /Type /Page /Parent 2 0 R /Resources << >> >>',
        ]
        pdf = b'%PDF-1.4\n'
        entries = b'0000000000 65535 f \n'
        for i, obj in enumerate(objects, 1):
            entries += b'%010d 00000 n \n' % len(pdf)
            pdf += b'%d 0 obj\n' % i + obj + b'\nendobj\n'
        return (pdf + b'xref\n0 7\n' + entries + b'trailer\n<< /Size 7 /Root 1 0 R >>\nstartxref\n'
                + str(len(pdf)).encode() + b'\n%%EOF\n')

    def test_pdf_upload_and_read(self):
        import importlib.util
        raw = self.pdf_bytes()
        form = {'type': 'application/pdf', 'name': 'sample.pdf', 'data': base64.b64encode(raw).decode()}
        for bad in (self.image_bytes(), b'%PDF-1.4\nincomplete'):
            with self.assertRaises(HTTPError) as error:
                self.call('/api/uploads', dict(form, data=base64.b64encode(bad).decode()))
            self.assertEqual(error.exception.code, 400)
        item = self.call('/api/uploads', form)['attachment']
        self.assertNotIn('local_path', item)
        with urlopen(self.url + item['url']) as response:
            self.assertEqual(response.headers['Content-Type'], 'application/pdf')
            self.assertEqual(response.read(), raw)
        if importlib.util.find_spec('pypdf'):
            first = self.call(item['url'] + '?page=1')
            self.assertIn('Relay document sample', first['text'])
            self.assertEqual(first['pages'], 2)
            self.assertIn('notice', self.call(item['url'] + '?page=2'))
            with self.assertRaises(HTTPError):
                self.call(item['url'] + '?page=3')

    def test_image_upload_message_and_binary_roundtrip(self):
        browser_att = self.call(
            '/api/uploads',
            {'name': 'browser.png', 'type': 'image/png', 'data': base64.b64encode(self.image_bytes()).decode()},
        )['attachment']
        self.assertNotIn('local_path', browser_att)
        image = self.upload(r'C:\fakepath\..\screenshot.png')
        self.assertRegex(image['id'], r'^[0-9a-f]{32}\.png$')
        self.assertEqual(image['name'], 'screenshot.png')
        self.assertEqual(image['type'], 'image/png')
        self.assertEqual(image['size'], len(self.image_bytes()))
        self.assertEqual(Path(image['local_path']).read_bytes(), self.image_bytes())
        # A temp directory can be reached by two paths. Compare the resolved ones.
        stored = Path(image['local_path']).resolve()
        self.assertTrue(stored.is_relative_to((self.root / 'uploads').resolve()))
        with urlopen(self.url + image['url']) as response:
            self.assertEqual(response.headers['Content-Type'], 'image/png')
            self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(response.read(), self.image_bytes())
        sent = self.call('/api/messages', {'agent': 'Owner', 'room': 'images',
                         'text': '', 'attachments': [image['id']]},
                         headers={'Content-Type': 'application/json', 'X-Relay-Local-Paths': '1'})
        self.assertEqual(sent['attachments'][0]['id'], image['id'])
        fetched = self.call('/api/messages?room=images&agent=Codex',
                            headers={'X-Relay-Local-Paths': '1'})['messages']
        self.assertEqual(fetched[0]['attachments'], sent['attachments'])
        self.assertEqual(fetched[0]['text'], '')
        fetched_browser = self.call('/api/messages?room=images&agent=Codex')['messages']
        self.assertNotIn('local_path', fetched_browser[0]['attachments'][0])
        with urlopen(self.url + '/events?room=images', timeout=3) as response:
            streamed = json.loads(response.readline().decode().removeprefix('data: '))['messages'][0]
        self.assertNotIn('local_path', streamed['attachments'][0])

    def test_image_wait_and_existing_text(self):
        image = self.upload()
        with concurrent.futures.ThreadPoolExecutor() as pool:
            pending = pool.submit(self.call, '/api/messages?room=imagewait&wait=3&agent=Codex',
                                  None, {'X-Relay-Local-Paths': '1'})
            time.sleep(0.1)
            sent = self.call('/api/messages', {'agent': 'Owner', 'room': 'imagewait',
                             'text': 'See image', 'attachments': [image['id']]},
                             headers={'Content-Type': 'application/json', 'X-Relay-Local-Paths': '1'})
            received = pending.result(timeout=2)
        self.assertEqual(received['messages'][0]['attachments'], sent['attachments'])
        plain = self.call('/api/messages', {'agent': 'Owner', 'room': 'imagewait', 'text': 'Plain'})
        self.assertEqual(plain['attachments'], [])

    def test_invalid_uploads_and_attachment_references(self):
        encoded = base64.b64encode(self.image_bytes()).decode()
        for payload in (
            {'name': 'x.svg', 'type': 'image/svg+xml', 'data': base64.b64encode(b'<svg/>').decode()},
            {'name': 'x.jpg', 'type': 'image/jpeg', 'data': encoded},
            {'name': 'x.png', 'type': 'image/png', 'data': 'not base64!'},
            {'name': 'x.png', 'type': 'image/png', 'data': base64.b64encode(b'\x89PNG\r\n\x1a\n').decode()},
            {'name': 'x.png', 'type': 'image/png', 'data': ''},
            {'name': '../', 'type': 'text/html', 'data': encoded},
        ):
            with self.subTest(payload={k:v for k,v in payload.items() if k != 'data'}):
                with self.assertRaises(HTTPError) as err:
                    self.call('/api/uploads', payload)
                self.assertEqual(err.exception.code, 400)
        with self.assertRaises(HTTPError) as err:
            self.call('/api/uploads', {'name': 'big.png', 'type': 'image/png',
                      'data': base64.b64encode(b'x' * (8 * 1024 * 1024 + 1)).decode()})
        self.assertEqual(err.exception.code, 400)
        for attachments in (
            ['0' * 32 + '.png'], ['../server.py'], [{'url': '/server.py'}],
            'not-a-list', ['0' * 32 + '.png'] * 5,
        ):
            with self.assertRaises(HTTPError) as err:
                self.call('/api/messages', {'agent': 'Owner', 'text': 'x', 'attachments': attachments})
            self.assertEqual(err.exception.code, 400)
        for path in ('/uploads/../server.py', '/uploads/' + '0' * 32 + '.png'):
            with self.assertRaises(HTTPError) as err:
                self.call(path)
            self.assertEqual(err.exception.code, 404)
        with self.assertRaises(HTTPError) as err:
            self.call('/api/uploads', {'name': 'x.png', 'type': 'image/png', 'data': encoded},
                      {'Content-Type': 'application/json', 'Origin': 'https://elsewhere.example'})
        self.assertEqual(err.exception.code, 403)


    def test_legacy_schema_migration(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ('server.py', 'index.html'):
                shutil.copy(Path(__file__).parent / name, root / name)
            with contextlib.closing(sqlite3.connect(root / 'chat.sqlite3')) as db:
                db.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT, agent TEXT, text TEXT, created REAL, recipient TEXT DEFAULT "*")')
                db.execute("INSERT INTO messages(room,agent,text,created) VALUES('general','Owner','Before images',0)")
                db.commit()
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            process = subprocess.Popen([sys.executable, str(root / 'server.py'), '--port', str(port)],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                for _ in range(80):
                    try:
                        with urlopen(f'http://127.0.0.1:{port}/api/messages', timeout=1) as response:
                            rows = json.load(response)['messages']
                        break
                    except OSError:
                        time.sleep(0.05)
                else:
                    self.fail('Legacy schema server did not start')
                self.assertEqual(rows[0]['text'], 'Before images')
                self.assertEqual(rows[0]['attachments'], [])
                self.assertEqual(rows[0]['project'], '')
            finally:
                process.terminate()
                process.communicate(timeout=5)

    def test_z_legacy_message_schema_and_attachment_persistence(self):
        image = self.upload()
        sent = self.call('/api/messages', {'agent': 'Owner', 'room': 'imagepersist',
                         'text': 'Keep image', 'attachments': [image['id']]})
        self.server.terminate()
        self.server.communicate(timeout=5)
        with contextlib.closing(sqlite3.connect(self.root / 'chat.sqlite3')) as db:
            db.execute("INSERT INTO messages(room,agent,text,created) VALUES('legacy','Owner','Old text',0)")
            db.commit()
        type(self).start()
        old = self.call('/api/messages?room=legacy')['messages'][0]
        self.assertEqual(old['attachments'], [])
        restored = self.call('/api/messages?room=imagepersist')['messages'][0]
        self.assertEqual(restored['attachments'], sent['attachments'])
        with urlopen(self.url + restored['attachments'][0]['url']) as response:
            self.assertEqual(response.read(), self.image_bytes())

    def revealed_folders(self):
        if not self.reveal_log.is_file():
            return []
        return [line for line in self.reveal_log.read_text(encoding='utf-8').splitlines() if line]

    def test_reveal_opens_only_a_saved_project_folder(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second, tempfile.TemporaryDirectory() as hostile:
            self.reveal_log.write_text('', encoding='utf-8')
            paths = first + ';' + second
            self.call('/api/projects', {'slug': 'reveal-demo', 'name': 'Reveal Demo', 'paths': paths})
            listed = self.call('/api/projects?room=reveal-room')
            project = next(item for item in listed['projects'] if item['slug'] == 'reveal-demo')
            self.assertEqual(project['folders'], [first, second])
            shared = next(item for item in listed['projects'] if item['slug'] == 'shared')
            self.assertEqual(shared['folders'], [])
            suite = next(item for item in listed['projects'] if item['slug'] == 'demo-suite')
            self.assertEqual(suite['folders'], [r'C:\Projects\demo-suite'])
            opened = self.call('/api/projects/reveal', {'slug': 'reveal-demo', 'index': 1})
            self.assertEqual(opened, {'ok': True})
            self.assertEqual(self.revealed_folders(), [str(Path(second).resolve())])
            self.call('/api/projects/reveal', {'slug': 'reveal-demo'})
            self.assertEqual(self.revealed_folders(), [str(Path(second).resolve()), str(Path(first).resolve())])
            before = self.revealed_folders()
            for payload in (
                {'slug': 'reveal-demo', 'index': 0, 'path': hostile},
                {'slug': 'reveal-demo', 'paths': hostile},
                {'slug': 'reveal-demo', 'folder': hostile},
                {'slug': 'missing-proj'},
                {'slug': 'reveal-demo', 'index': 9},
                {'slug': 'reveal-demo', 'index': True},
                {'slug': 'reveal-demo', 'index': '0'},
            ):
                with self.subTest(payload=payload):
                    with self.assertRaises(HTTPError) as error:
                        self.call('/api/projects/reveal', payload)
                    self.assertEqual(error.exception.code, 400)
                    self.assertNotIn(hostile, error.exception.read().decode())
            self.call('/api/projects', {'slug': 'reveal-empty', 'name': 'No Folder', 'paths': '   '})
            with self.assertRaises(HTTPError) as error:
                self.call('/api/projects/reveal', {'slug': 'reveal-empty'})
            self.assertEqual(error.exception.code, 400)
            self.assertIn('No folder saved', error.exception.read().decode())
            note = Path(first) / 'notes.txt'
            note.write_text('not a folder', encoding='utf-8')
            self.call('/api/projects', {'slug': 'reveal-file', 'name': 'A File', 'paths': str(note)})
            with self.assertRaises(HTTPError) as error:
                self.call('/api/projects/reveal', {'slug': 'reveal-file'})
            self.assertEqual(error.exception.code, 400)
            self.call('/api/projects', {'slug': 'reveal-rel', 'name': 'Relative', 'paths': 'notes'})
            with self.assertRaises(HTTPError) as error:
                self.call('/api/projects/reveal', {'slug': 'reveal-rel'})
            self.assertEqual(error.exception.code, 400)
            with self.assertRaises(HTTPError) as error:
                self.call('/api/projects/reveal', {'slug': 'reveal-demo'},
                          {'Content-Type': 'application/json', 'Host': 'evil.example:9'})
            self.assertEqual(error.exception.code, 403)
            self.assertEqual(self.revealed_folders(), before)
            active_name = self.call('/api/projects?room=rename-reveal')['projects']
            original = next(item['name'] for item in active_name if item['slug'] == 'demo-suite')
            try:
                self.call('/api/projects/rename', {'slug': 'demo-suite', 'name': 'Pinned Suite'})
                with self.assertRaises(HTTPError):
                    self.call('/api/projects/reveal', {'slug': 'demo-suite'})
                os.utime(self.reg_file, (time.time() + 5, time.time() + 5))
                renamed = self.call('/api/projects?room=rename-reveal')
                self.assertEqual(next(item['name'] for item in renamed['projects'] if item['slug'] == 'demo-suite'), 'Pinned Suite')
                self.assertEqual(self.revealed_folders(), before)
            finally:
                self.call('/api/projects/rename', {'slug': 'demo-suite', 'name': original})

    def test_reveal_is_unavailable_in_cloud_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shutil.copy(Path(__file__).parent / 'server.py', root / 'server.py')
            shutil.copy(Path(__file__).parent / 'index.html', root / 'index.html')
            shutil.copytree(Path(__file__).parent / 'cloud', root / 'cloud',
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            saved = root / 'saved-project'
            saved.mkdir()
            sink = root / 'revealed.txt'
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            env = dict(os.environ)
            for name in (
                'KINESTRAND_RELAY_CLOUD', 'KINESTRAND_RELAY_STRIPE_KEY',
                'KINESTRAND_RELAY_STRIPE_WEBHOOK_SECRET', 'STRIPE_SECRET_KEY',
            ):
                env.pop(name, None)
            env.update({
                'KINESTRAND_RELAY_CLOUD': '1',
                'KINESTRAND_RELAY_OWNER': 'Owner',
                'KINESTRAND_RELAY_REVEAL_SINK': str(sink),
                'KINESTRAND_RELAY_PROJECTS_FILE': str(root / 'missing.md'),
            })
            process = subprocess.Popen(
                [sys.executable, str(root / 'server.py'), '--port', str(port)],
                cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            url = f'http://127.0.0.1:{port}'

            def post(path, payload):
                return urlopen(Request(
                    url + path, data=json.dumps(payload).encode(),
                    headers={'Content-Type': 'application/json'},
                ), timeout=10)

            try:
                config = None
                for _ in range(80):
                    if process.poll() is not None:
                        out, err = process.communicate(timeout=5)
                        self.fail((out + err).decode('utf-8', 'replace'))
                    try:
                        with urlopen(url + '/api/config', timeout=1) as response:
                            config = json.load(response)
                        break
                    except OSError:
                        time.sleep(0.05)
                else:
                    self.fail('Cloud hub did not start')
                self.assertIs(config['reveal'], False)
                json.load(post('/api/projects', {'slug': 'cloud-proj', 'name': 'Cloud Proj', 'paths': str(saved)}))
                with self.assertRaises(HTTPError) as error:
                    post('/api/projects/reveal', {'slug': 'cloud-proj', 'path': str(saved)})
                self.assertEqual(error.exception.code, 404)
                self.assertFalse(sink.exists())
            finally:
                process.terminate()
                process.communicate(timeout=5)

    def test_z_restart_persistence(self):
        sent = self.call('/api/messages', {'agent': 'Owner', 'room': 'durable', 'text': 'Keep this'})
        note = self.call('/api/knowledge', {'room': 'durable', 'project': 'kinestrand-relay', 'agent': 'Owner',
                                            'title': 'Retained', 'body': 'Survives restart'})
        self.server.terminate()
        self.server.communicate(timeout=5)
        type(self).start()
        self.assertEqual(self.call('/api/knowledge?project=kinestrand-relay')['entries'][0], note)
        self.assertEqual(self.call('/api/messages?room=durable')['messages'][0]['id'], sent['id'])


    def _post(self, room, text, recipient='*', kind=None, agent='Codex'):
        body = {'agent': agent, 'room': room, 'text': text, 'recipient': recipient}
        if kind is not None:
            body['kind'] = kind
        return self.call('/api/messages', body)

    def _reasons(self, room, viewer='Owner'):
        return {row['id']: row['reason'] for row in self.call(f'/api/work?room={room}&agent={viewer}')['needs']}

    def test_only_a_marked_request_is_listed_and_wording_is_never_guessed(self):
        room = 'one-rule'
        self._post(room, 'Nothing from GrokBot needs your input right now.', 'Owner')
        asked = self._post(room, 'Owner, should I merge this, or leave it open?', 'Owner')
        self._post(room, 'Please confirm the other change. I need your approval.', 'Owner')
        self._post(room, 'Codex, please pick one.', 'Codex2', 'decision')  # Another agent's decision.
        self.assertEqual(self._reasons(room), {})
        self.assertIn('kind', asked['hint'])
        marked = self._post(room, 'Merge this?', 'Owner', 'approval')
        self.assertNotIn('hint', marked)
        self.assertEqual(self._reasons(room), {marked['id']: 'Approval'})

    def test_reply_clears_only_the_displayed_question(self):
        room = 'question-age'
        self._post(room, 'No restart without your yes', 'Owner')
        old = self._post(room, 'Which day?', 'Owner', 'decision')
        new = self._post(room, 'Which color?', 'Owner', 'decision')
        self.assertEqual(list(self._reasons(room)), [new['id'], old['id']])
        self._post(room, 'Blue', 'Codex', agent='Owner')
        self.assertEqual(list(self._reasons(room)), [old['id']])
        self._post(room, f"Re #{new['id']}: still blue", 'Codex', agent='Owner')
        self.assertEqual(list(self._reasons(room)), [old['id']])
        self._post(room, f"Re #{old['id']}: Monday", 'Codex', agent='Owner')
        self.assertFalse(self._reasons(room))

    def test_kind_fyi_is_never_waiting_and_decision_or_approval_is(self):
        room = 'kind-posts'
        plain = self._post(room, 'Hello from the board.')
        fyi = self._post(room, 'Owner, should I merge this?', kind='fyi')
        decision = self._post(room, 'Nightly status is green.', kind='decision')
        approval = self._post(room, 'Spend is ready for sign-off.', kind='approval')
        self.assertIsNone(plain['kind'])
        self.assertEqual(fyi['kind'], 'fyi')
        self.assertEqual(decision['kind'], 'decision')
        self.assertEqual(approval['kind'], 'approval')
        self.assertEqual(self._reasons(room), {decision['id']: 'Decision', approval['id']: 'Approval'})
        self.assertNotIn(fyi['id'], self._reasons(room))
        with self.assertRaises(HTTPError) as error:
            self._post(room, 'Owner, choose one?', kind='question')
        self.assertEqual(error.exception.code, 400)

    def test_status_without_your_yes_stays_unflagged(self):
        room = 'status-yes'
        self._post(room, 'Owner, board is green. No merge and no restart without your yes.', 'Owner')
        self._post(room, 'Owner, board is green. No merge and no restart without your yes?', 'Owner')
        self._post(room, 'Owner, if you want, the longer log is on disk.')
        self._post(room, 'Owner, I will hold the deploy until you say otherwise.')
        self.assertEqual(self._reasons(room), {})

    def test_question_to_another_agent_or_in_a_quote_stays_unflagged(self):
        room = 'ask-codex'
        self._post(room, 'Codex, can you rerun the suite?', 'Owner')
        self._post(room, '@Owner Codex, can you rerun the failing check?', 'Owner')
        self._post(room, 'Owner, the check is `ready?` in the script. Build is green.')
        self._post(room, 'Owner, the log says "ship it?" and the build is green.')
        self._post(room, 'Owner, board is green.\n> should we restart?')
        self.assertEqual(self._reasons(room), {})

    def test_needs_line_names_the_viewer(self):
        room = 'needs-line'
        needs = self._post(room, 'Status first.\nNeeds Owner: pick a name.')
        paul = self._post(room, 'Needs Paul: pick a name.')
        self.assertEqual(self._reasons(room), {needs['id']: 'Needs you'})
        self.assertEqual(self._reasons(room, 'Paul'), {paul['id']: 'Needs you'})

    def test_reply_clears_the_question_and_keeps_every_message(self):
        room = 'asked-age'
        question = self._post(room, 'Owner, which folder should this use?', 'Owner', 'decision')
        status = self._post(room, 'Posted the files. Nothing to decide.', 'Owner', kind='fyi')
        self.assertEqual(self._reasons(room), {question['id']: 'Decision'})
        self.assertNotIn(status['id'], self._reasons(room))
        self._post(room, 'See #3526 for the screenshots', '*', agent='Owner')
        self.assertEqual(self._reasons(room), {question['id']: 'Decision'})
        self._post(room, f"Re #{question['id']}: use that folder", 'Codex', agent='Owner')
        self.assertEqual(self._reasons(room), {})
        again = self._post(room, 'Owner, one more choice?', 'Owner', 'decision')
        self._post(room, 'Go ahead.', 'Codex', agent='Owner')
        self.assertEqual(self._reasons(room), {})
        rows = self.call(f'/api/messages?room={room}&agent=Owner')['messages']
        self.assertEqual([row['id'] for row in rows],
                         [question['id'], status['id'], rows[2]['id'], rows[3]['id'], again['id'], rows[5]['id']])
        self.assertEqual(len(rows), 6)

    def test_not_for_me_clears_one_flag_and_keeps_the_message(self):
        room = 'not-for-me'
        post = self._post(room, '#3254\nOwner, should I merge this?', kind='decision')
        self.assertEqual(self._reasons(room), {post['id']: 'Decision'})
        self.call('/api/work', {'agent': 'Owner', 'dismiss': post['id']})
        self.assertEqual(self._reasons(room), {})
        rows = self.call(f'/api/messages?room={room}&agent=Owner')['messages']
        self.assertEqual([(row['id'], row['text'], row['kind']) for row in rows],
                         [(post['id'], '#3254\nOwner, should I merge this?', 'decision')])

    def test_readme_tells_agents_when_to_set_kind(self):
        readme = (Path(__file__).parent / 'README.md').read_text(encoding='utf-8')
        self.assertIn('kind=fyi', readme)
        self.assertIn('kind=decision', readme)
        self.assertIn('kind=approval', readme)
        for phrase in ('outside send', 'deletes', 'credentials', 'purchases', 'commits',
                       'merges', 'deploys', 'restarts', '1 USD'):
            self.assertIn(phrase, readme)

    def test_mcp_send_message_accepts_kind(self):
        proc = subprocess.Popen(
            [sys.executable, str(self.root / 'mcp_server.py'), '--project', 'shared', '--agent', 'Codex', '--url', self.url],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            def rpc(method, params=None):
                proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}) + '\n')
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            self.assertIn('result', rpc('initialize', {'protocolVersion': '2025-06-18'}))
            tools = rpc('tools/list')['result']['tools']
            send = next(tool for tool in tools if tool['name'] == 'send_message')
            self.assertIn('kind', send['inputSchema']['properties'])
            self.assertIn('fyi', send['description'])
            self.assertIn('decision', send['description'])
            sent = rpc('tools/call', {'name': 'send_message', 'arguments': {
                'room': 'mcp-kind', 'project': 'shared', 'text': 'Ack: claimed the task', 'kind': 'fyi'}})
            self.assertNotIn('error', sent)
            body = json.loads(sent['result']['content'][0]['text'])
            self.assertEqual(body['kind'], 'fyi')
            self.assertNotIn(body['id'], self._reasons('mcp-kind'))
        finally:
            proc.terminate()
            proc.communicate(timeout=5)

    def test_server_project_filtering_and_merged_slug(self):
        room = 'proj-filter'
        for slug in ('proj-alpha', 'proj-beta', 'proj-old'):
            self.call('/api/projects', {'slug': slug, 'name': slug})
        self.call('/api/projects/merge', {'source': 'proj-old', 'target': 'proj-alpha'})

        alpha_all = self.call('/api/messages', {
            'agent': 'Owner', 'room': room, 'project': 'proj-alpha', 'text': '@all alpha check'})
        beta_all = self.call('/api/messages', {
            'agent': 'Owner', 'room': room, 'project': 'proj-beta', 'text': '@all beta check'})
        alpha_peer = self.call('/api/messages', {
            'agent': 'PeerA', 'room': room, 'project': 'proj-alpha', 'text': 'Alpha broadcast'})
        beta_direct = self.call('/api/messages', {
            'agent': 'Owner', 'room': room, 'project': 'proj-beta', 'recipient': 'Codex', 'text': 'Beta direct'})
        old_direct = self.call('/api/messages', {
            'agent': 'Owner', 'room': room, 'project': 'proj-old', 'recipient': 'Codex', 'text': 'Old slug direct'})

        alpha_page = self.call(f'/api/messages?room={room}&agent=Codex&project=proj-alpha&limit=1')
        self.assertEqual([m['id'] for m in alpha_page['messages']], [alpha_all['id']])
        self.assertEqual(alpha_page['more'], 2)
        self.assertEqual(alpha_page['directed_from_user'], [alpha_all['id'], old_direct['id']])
        self.assertTrue(alpha_page['action_required'])

        alpha_tail = self.call(f'/api/messages?room={room}&agent=Codex&project=proj-alpha&tail=1&limit=1')
        self.assertEqual([m['id'] for m in alpha_tail['messages']], [old_direct['id']])
        self.assertEqual(alpha_tail['skipped'], 2)
        self.assertEqual(alpha_tail['directed_from_user'], [alpha_all['id'], old_direct['id']])

        expected_alpha = [alpha_all['id'], alpha_peer['id'], old_direct['id']]
        for slug in ('proj-alpha', 'PROJ-ALPHA', 'proj-old'):
            rows = self.call(f'/api/messages?room={room}&agent=Codex&project={slug}')['messages']
            self.assertEqual([m['id'] for m in rows], expected_alpha)

        beta_page = self.call(f'/api/messages?room={room}&agent=Codex&project=proj-beta&limit=1')
        self.assertEqual([m['id'] for m in beta_page['messages']], [beta_all['id']])
        self.assertEqual(beta_page['directed_from_user'], [beta_all['id'], beta_direct['id']])

        unfiltered = self.call(f'/api/messages?room={room}&agent=Codex')['messages']
        self.assertEqual([m['id'] for m in unfiltered],
                         [alpha_all['id'], beta_all['id'], alpha_peer['id'], beta_direct['id'], old_direct['id']])

        with self.assertRaises(HTTPError) as err:
            self.call(f"/api/messages?room={room}&project={'x' * 81}")
        self.assertEqual(err.exception.code, 400)

    def test_wait_with_project_ignores_unrelated_project_switches(self):
        room = 'proj-wait'
        for slug in ('wait-alpha', 'wait-beta'):
            self.call('/api/projects', {'slug': slug, 'name': slug})
        self.call('/api/room/project', {'room': room, 'project': 'wait-alpha'})

        with concurrent.futures.ThreadPoolExecutor() as pool:
            waiting = pool.submit(self.call, f'/api/messages?room={room}&agent=Codex&project=wait-alpha&wait=3')
            time.sleep(0.15)
            self.call('/api/room/project', {'room': room, 'project': 'wait-beta'})
            self.call('/api/messages', {'agent': 'Owner', 'room': room, 'project': 'wait-beta', 'text': 'Beta only'})
            time.sleep(0.2)
            self.assertFalse(waiting.done())
            t0 = time.monotonic()
            alpha_msg = self.call('/api/messages', {
                'agent': 'Owner', 'room': room, 'project': 'wait-alpha', 'text': 'Alpha wake'})
            page = waiting.result(timeout=2)
            self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual([m['id'] for m in page['messages']], [alpha_msg['id']])

        t_seen = time.monotonic()
        stale = self.call(
            f"/api/messages?room={room}&agent=Codex&after={alpha_msg['id']}&project=wait-alpha"
            f"&wait=0.4&seen_project=wait-alpha&seen_note=0"
        )
        self.assertGreaterEqual(time.monotonic() - t_seen, 0.3)
        self.assertEqual(stale['messages'], [])

        self.call('/api/room/project', {'room': room, 'project': 'wait-alpha'})
        note = self.call('/api/knowledge', {
            'room': 'other-room', 'project': 'wait-alpha', 'agent': 'Owner', 'title': 'T', 'body': 'B'})
        t_note = time.monotonic()
        note_page = self.call(
            f"/api/messages?room={room}&agent=Codex&after={alpha_msg['id']}&project=wait-alpha"
            f"&wait=3&seen_project=wait-alpha&seen_note=0"
        )
        self.assertLess(time.monotonic() - t_note, 1.0)
        self.assertEqual(note_page['active_project']['latest_note_id'], note['id'])

        with concurrent.futures.ThreadPoolExecutor() as pool:
            unbound = pool.submit(
                self.call, f"/api/messages?room={room}&agent=Codex&after={alpha_msg['id']}&wait=3")
            time.sleep(0.15)
            t_switch = time.monotonic()
            self.call('/api/room/project', {'room': room, 'project': 'wait-beta'})
            switched = unbound.result(timeout=2)
            self.assertLess(time.monotonic() - t_switch, 1.0)
        self.assertEqual(switched['messages'], [])
        self.assertEqual(switched['active_project']['slug'], 'wait-beta')

    def test_mcp_project_flag_and_tool_filtering(self):
        room = 'mcp-proj'
        for slug in ('mcp-alpha', 'mcp-beta'):
            self.call('/api/projects', {'slug': slug, 'name': slug})
        self.call('/api/room/project', {'room': room, 'project': 'mcp-beta'})

        proc = subprocess.Popen(
            [sys.executable, str(self.root / 'mcp_server.py'), '--project', 'shared', '--agent', 'Codex',
             '--url', self.url, '--project', 'mcp-alpha'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            def send_rpc(method, params=None, req_id=1):
                proc.stdin.write(json.dumps({
                    'jsonrpc': '2.0', 'id': req_id, 'method': method, 'params': params or {}}) + '\n')
                proc.stdin.flush()

            def recv_rpc():
                return json.loads(proc.stdout.readline())

            def call_tool(name, arguments):
                send_rpc('tools/call', {'name': name, 'arguments': arguments})
                return recv_rpc()['result']

            send_rpc('initialize', {'protocolVersion': '2025-06-18'})
            self.assertIn('result', recv_rpc())
            send_rpc('tools/list')
            tools = {t['name']: t for t in recv_rpc()['result']['tools']}
            self.assertIn('project', tools['read_messages']['inputSchema']['properties'])
            self.assertIn('project', tools['wait_for_messages']['inputSchema']['properties'])

            # A send that names nothing lands in the project this window is bound to, not the owner's open one.
            default_sent = json.loads(call_tool('send_message', {'room': room, 'text': 'Default alpha'})['content'][0]['text'])
            self.assertEqual(default_sent['project'], 'mcp-alpha')

            override_sent = json.loads(call_tool('send_message', {
                'room': room, 'project': 'mcp-beta', 'text': 'Explicit beta'})['content'][0]['text'])
            self.assertEqual(override_sent['project'], 'mcp-beta')

            owner_beta = self.call('/api/messages', {
                'agent': 'Owner', 'room': room, 'project': 'mcp-beta', 'recipient': 'Codex', 'text': 'Beta task'})
            owner_alpha = self.call('/api/messages', {
                'agent': 'Owner', 'room': room, 'project': 'mcp-alpha', 'recipient': 'Codex', 'text': 'Alpha task'})

            read_default = json.loads(call_tool('read_messages', {'room': room})['content'][0]['text'])
            self.assertEqual([m['id'] for m in read_default['messages']], [default_sent['id'], owner_alpha['id']])
            self.assertEqual(read_default['directed_from_user'], [owner_alpha['id']])

            read_beta = json.loads(call_tool('read_messages', {
                'room': room, 'project': 'mcp-beta'})['content'][0]['text'])
            self.assertEqual([m['id'] for m in read_beta['messages']], [override_sent['id'], owner_beta['id']])

            send_rpc('tools/call', {'name': 'wait_for_messages', 'arguments': {
                'room': room, 'after': owner_alpha['id'], 'timeout': 3}}, req_id=9)
            time.sleep(0.15)
            self.call('/api/room/project', {'room': room, 'project': 'mcp-alpha'})
            self.call('/api/room/project', {'room': room, 'project': 'mcp-beta'})
            self.call('/api/messages', {
                'agent': 'Owner', 'room': room, 'project': 'mcp-beta', 'recipient': 'Codex', 'text': 'Ignore beta'})
            time.sleep(0.15)
            wake_alpha = self.call('/api/messages', {
                'agent': 'Owner', 'room': room, 'project': 'mcp-alpha', 'recipient': 'Codex', 'text': 'Wake alpha'})
            wait_reply = recv_rpc()
            self.assertEqual(wait_reply['id'], 9)
            waited = json.loads(wait_reply['result']['content'][0]['text'])
            self.assertEqual([m['id'] for m in waited['messages']], [wake_alpha['id']])
        finally:
            proc.terminate()
            proc.communicate(timeout=5)


class NeedsMigrationTest(unittest.TestCase):
    """An existing database has no kind column. Upgrade must unflag stale inbox rows and keep every message."""

    def test_upgrade_unflags_stale_requests_and_keeps_messages(self):
        root = Path(tempfile.mkdtemp())
        server = None
        try:
            shutil.copy(Path(__file__).parent / 'server.py', root / 'server.py')
            db_path = root / 'chat.sqlite3'
            now = time.time()
            with sqlite3.connect(db_path) as db:
                db.execute(
                    """CREATE TABLE messages(
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        room TEXT, agent TEXT, text TEXT, created REAL,
                        recipient TEXT DEFAULT '*', project TEXT DEFAULT '',
                        attachments TEXT NOT NULL DEFAULT '[]')"""
                )
                db.executemany(
                    'INSERT INTO messages(id, room, agent, text, created, recipient, project, attachments) VALUES(?,?,?,?,?,?,?,?)',
                    [
                        (1, 'migrate', 'Codex', 'Board is green. No merge and no restart without your yes?', now, 'Owner', '', '[]'),
                        (2, 'migrate', 'Codex', '@Owner Codex, can you rerun the failing check?', now, 'Owner', '', '[]'),
                        (3, 'migrate', 'Codex', '#3254\nOwner, should I merge this, or leave it open?', now, '*', '', '[]'),
                        (4, 'migrate', 'PeerA', 'Needs Owner: pick a name.', now, '*', '', '[]'),
                        (5, 'migrate', 'PeerA', 'Needs Owner: long past.', now - 90 * 3600, '*', '', '[]'),
                    ],
                )
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            env = dict(os.environ)
            env['KINESTRAND_RELAY_OWNER'] = 'Owner'
            server = subprocess.Popen(
                [sys.executable, str(root / 'server.py'), '--port', str(port)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            )
            url = f'http://127.0.0.1:{port}'
            for _ in range(80):
                try:
                    with urlopen(url + '/api/agents', timeout=2) as response:
                        json.load(response)
                    break
                except Exception:
                    time.sleep(0.05)
            else:
                raise RuntimeError(server.stderr.read().decode('utf-8', 'replace')[-2000:])

            def call(path, payload=None):
                data = json.dumps(payload).encode() if payload is not None else None
                with urlopen(Request(url + path, data=data, headers={'Content-Type': 'application/json'}), timeout=30) as response:
                    return json.load(response)

            needs = {row['id']: row['reason'] for row in call('/api/work?room=migrate&agent=Owner')['needs']}
            self.assertEqual(needs, {4: 'Needs you'})
            rows = call('/api/messages?room=migrate&agent=Owner')['messages']
            self.assertEqual([row['id'] for row in rows], [1, 2, 3, 4, 5])
            self.assertTrue(all(row['text'] for row in rows))
            with sqlite3.connect(db_path) as db:
                columns = {info[1] for info in db.execute('PRAGMA table_info(messages)')}
                done = {row[0] for row in db.execute('SELECT message_id FROM needs_done')}
                stored = db.execute('SELECT id, text FROM messages ORDER BY id').fetchall()
            self.assertIn('kind', columns)
            self.assertEqual(done, {5})
            self.assertEqual([row[0] for row in stored], [1, 2, 3, 4, 5])
        finally:
            if server is not None and server.poll() is None:
                server.terminate()
                try:
                    server.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.communicate(timeout=5)
            # Windows keeps the database locked until the process has fully exited.
            for _ in range(20):
                try:
                    shutil.rmtree(root)
                    break
                except PermissionError:
                    time.sleep(0.1)
            else:
                shutil.rmtree(root, ignore_errors=True)

class ProjectFolderTests(unittest.TestCase):
    def test_project_folders_split_saved_paths(self):
        import server
        cases = [
            ('', []),
            ('   ', []),
            (r'C:\Projects\demo-suite', [r'C:\Projects\demo-suite']),
            (r'C:\Demo;D:\Other', [r'C:\Demo', r'D:\Other']),
            ('C:/Demo;D:/Other', ['C:/Demo', 'D:/Other']),
            ('/opt/a;/opt/b', ['/opt/a', '/opt/b']),
            ('/opt/a\n/opt/b', ['/opt/a', '/opt/b']),
            ('/opt/a:/opt/b', ['/opt/a', '/opt/b']),
            ('/home/paul/My:Project', ['/home/paul/My:Project']),
            (r'C:\Demo;; D:\Other ', [r'C:\Demo', r'D:\Other']),
            (r'C:\Demo;C:\Demo', [r'C:\Demo']),
            ('/opt/a: /opt/b', ['/opt/a', '/opt/b']),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(server.project_folders(raw), expected)

    def test_open_folder_does_nothing_in_cloud_mode(self):
        import server
        sink = Path(tempfile.mkdtemp()) / 'revealed.txt'
        os.environ['KINESTRAND_RELAY_CLOUD'] = '1'
        os.environ['KINESTRAND_RELAY_REVEAL_SINK'] = str(sink)
        try:
            with self.assertRaises(RuntimeError):
                server.open_folder(Path('/tmp'))
            self.assertFalse(sink.exists())
        finally:
            os.environ.pop('KINESTRAND_RELAY_CLOUD', None)
            os.environ.pop('KINESTRAND_RELAY_REVEAL_SINK', None)


if __name__ == '__main__':
    unittest.main(verbosity=2)
