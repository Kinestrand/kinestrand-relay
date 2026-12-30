# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO = Path(__file__).resolve().parent

# These tests choose the settings themselves. A value left in the environment
# must not move the database or open the hub to another host.
for _name in (
    'KINESTRAND_RELAY_BIND',
    'KINESTRAND_RELAY_PORT',
    'KINESTRAND_RELAY_PUBLIC_HOSTS',
    'KINESTRAND_RELAY_DATA_DIR',
    'KINESTRAND_RELAY_R2_BUCKET',
    'KINESTRAND_RELAY_R2_ENDPOINT',
    'KINESTRAND_RELAY_R2_ACCESS_KEY_ID',
    'KINESTRAND_RELAY_R2_SECRET_ACCESS_KEY',
    'KINESTRAND_RELAY_TOKEN',
    'KINESTRAND_RELAY_CLOUD',
):
    os.environ.pop(_name, None)


class Hub:
    def __init__(self, extra=None, port=None):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        shutil.copy(REPO / 'server.py', self.root / 'server.py')
        shutil.copy(REPO / 'index.html', self.root / 'index.html')
        self.env = dict(os.environ)
        self.env['KINESTRAND_RELAY_OWNER'] = 'Owner'
        if extra:
            self.env.update(extra)
        if port is None:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
        self.port = port
        self.url = f'http://127.0.0.1:{port}'
        command = [sys.executable, str(self.root / 'server.py')]
        if port is not None and 'KINESTRAND_RELAY_PORT' not in (extra or {}):
            command.extend(['--port', str(port)])
        self.proc = subprocess.Popen(
            command,
            cwd=self.root,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._line = None
        self._reader = threading.Thread(target=self._read_line, daemon=True)
        self._reader.start()

    def _read_line(self):
        self._line = self.proc.stdout.readline().decode('utf-8', 'replace')

    def wait_up(self, path='/api/config'):
        deadline = time.monotonic() + 5
        last = ''
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                err = self.proc.stderr.read().decode('utf-8', 'replace')
                raise RuntimeError(err or self._line or 'server exited')
            try:
                with urlopen(self.url + path, timeout=1) as response:
                    response.read()
                    return
            except Exception as exc:
                last = str(exc)
                time.sleep(0.05)
        self.stop()
        raise RuntimeError(last or 'hub did not start')

    def startup_line(self):
        self._reader.join(timeout=5)
        return self._line or ''

    def request(self, path, headers=None):
        return urlopen(Request(self.url + path, headers=headers or {}), timeout=5)

    def call(self, path, body=None, **headers):
        """(status, JSON, Set-Cookie). Header names use _ for -."""
        headers = {'Content-Type': 'application/json', **{k.replace('_', '-'): v for k, v in headers.items()}}
        data = None if body is None else json.dumps(body).encode()
        try:
            with urlopen(Request(self.url + path, data=data, headers=headers), timeout=5) as response:
                return response.status, json.loads(response.read()), response.headers.get('Set-Cookie') or ''
        except HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read()), exc.headers.get('Set-Cookie') or ''

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.communicate()
        self.temp.cleanup()


class PublicHostTests(unittest.TestCase):
    def test_unset_public_hosts_reject_the_hosted_name(self):
        hub = Hub()
        try:
            hub.wait_up()
            with self.assertRaises(HTTPError) as caught:
                hub.request('/', headers={'Host': 'relay.kinestrand.com'})
            self.assertEqual(caught.exception.code, 403)
        finally:
            hub.stop()

    def test_public_host_allows_that_name_and_https_origin_only(self):
        hub = Hub(extra={'KINESTRAND_RELAY_PUBLIC_HOSTS': 'Relay.Kinestrand.com, preview.example'})
        try:
            hub.wait_up('/healthz')
            with hub.request('/', headers={'Host': 'relay.kinestrand.com'}) as response:
                self.assertEqual(response.status, 200)
                self.assertIn(b'<html', response.read().lower())
            with hub.request('/', headers={
                'Host': 'relay.kinestrand.com',
                'Origin': 'https://relay.kinestrand.com',
            }) as response:
                self.assertEqual(response.status, 200)
            with hub.request('/', headers={'Host': 'preview.example'}) as response:
                self.assertEqual(response.status, 200)
            with hub.request('/', headers={'Host': f'127.0.0.1:{hub.port}'}) as response:
                self.assertEqual(response.status, 200)
            for headers in (
                {'Host': 'evil.example'},
                {'Host': 'relay.kinestrand.com.evil.example'},
                {'Host': 'relay.kinestrand.com', 'Origin': 'https://evil.example'},
                {'Host': f'127.0.0.1:{hub.port}', 'Origin': 'https://relay.kinestrand.com'},
            ):
                with self.assertRaises(HTTPError) as caught:
                    hub.request('/', headers=headers)
                self.assertEqual(caught.exception.code, 403, headers)
        finally:
            hub.stop()

    def test_bind_defaults_to_loopback_and_can_listen_on_all_interfaces(self):
        loopback = Hub()
        try:
            loopback.wait_up()
            self.assertIn('http://127.0.0.1:', loopback.startup_line())
            self.assertNotIn('0.0.0.0', loopback.startup_line())
        finally:
            loopback.stop()

        opened = Hub(extra={'KINESTRAND_RELAY_BIND': '0.0.0.0'})
        try:
            opened.wait_up()
            self.assertIn(f'http://0.0.0.0:{opened.port}', opened.startup_line())
            with opened.request('/api/config') as response:
                self.assertEqual(response.status, 200)
        finally:
            opened.stop()

    def test_hub_answers_while_a_reverse_lookup_would_stall(self):
        # The stock HTTP server looks up a hostname after it binds and before
        # it listens. A stalled lookup leaves the port taken but not open, so
        # a client times out instead of connecting.
        import http.server
        import server

        def stalled(name=''):
            time.sleep(5)
            return 'stalled.example'

        httpd = None
        thread = None
        try:
            started = time.monotonic()
            with mock.patch.object(http.server.socket, 'getfqdn', stalled):
                httpd = server.FastThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()
                port = httpd.server_address[1]
                with urlopen(f'http://127.0.0.1:{port}/api/config', timeout=2) as response:
                    self.assertEqual(response.status, 200)
                    body = json.loads(response.read().decode('utf-8'))
            self.assertEqual(body['name'], 'Kinestrand Relay')
            self.assertLess(time.monotonic() - started, 3)
            self.assertEqual(httpd.server_name, '127.0.0.1')
            self.assertEqual(httpd.server_port, port)
        finally:
            if httpd is not None:
                httpd.shutdown()
                if thread is not None:
                    thread.join(timeout=3)
                httpd.server_close()

    def test_port_can_come_from_the_environment(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        hub = Hub(extra={'KINESTRAND_RELAY_PORT': str(port)}, port=port)
        try:
            hub.wait_up()
            self.assertIn(f':{port}', hub.startup_line())
        finally:
            hub.stop()


class HealthTests(unittest.TestCase):
    def test_healthz_needs_no_token_and_no_local_host(self):
        hub = Hub(extra={'KINESTRAND_RELAY_TOKEN': 'secret-token-123'})
        try:
            deadline = time.monotonic() + 5
            response = None
            while time.monotonic() < deadline:
                if hub.proc.poll() is not None:
                    raise RuntimeError(hub.proc.stderr.read().decode('utf-8', 'replace'))
                try:
                    response = hub.request('/healthz', headers={'Host': '172.19.3.4:8080'})
                    break
                except (HTTPError, OSError):
                    time.sleep(0.05)
            self.assertIsNotNone(response)
            with response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers['Content-Type'], 'application/json')
                body = json.loads(response.read().decode('utf-8'))
            self.assertEqual(body, {'ok': True})
            with self.assertRaises(HTTPError) as caught:
                hub.request('/api/config')
            self.assertEqual(caught.exception.code, 401)
            with self.assertRaises(HTTPError) as caught:
                hub.request('/', headers={'Host': 'relay.kinestrand.com'})
            self.assertEqual(caught.exception.code, 403)
        finally:
            hub.stop()


class DataDirTests(unittest.TestCase):
    def test_sqlite_and_uploads_follow_the_data_dir(self):
        data = tempfile.TemporaryDirectory()
        try:
            hub = Hub(extra={'KINESTRAND_RELAY_DATA_DIR': data.name})
            try:
                hub.wait_up()
                payload = json.dumps({'agent': 'Owner', 'text': 'stored on the volume'}).encode()
                with urlopen(Request(
                    hub.url + '/api/messages',
                    data=payload,
                    headers={'Content-Type': 'application/json'},
                ), timeout=5) as response:
                    self.assertEqual(response.status, 200)
                database = Path(data.name) / 'chat.sqlite3'
                self.assertTrue(database.is_file())
                self.assertFalse((hub.root / 'chat.sqlite3').exists())
                self.assertTrue((Path(data.name) / 'uploads').is_dir())
                db = sqlite3.connect(database)
                try:
                    text = db.execute('SELECT text FROM messages').fetchone()[0]
                finally:
                    db.close()
                self.assertEqual(text, 'stored on the volume')
            finally:
                hub.stop()
        finally:
            data.cleanup()

    def test_relative_data_dir_is_refused(self):
        root = tempfile.TemporaryDirectory()
        try:
            folder = Path(root.name)
            shutil.copy(REPO / 'server.py', folder / 'server.py')
            shutil.copy(REPO / 'index.html', folder / 'index.html')
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            env = dict(os.environ)
            env['KINESTRAND_RELAY_DATA_DIR'] = 'relative-data'
            proc = subprocess.Popen(
                [sys.executable, str(folder / 'server.py'), '--port', str(port)],
                cwd=folder,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and proc.poll() is None:
                    time.sleep(0.05)
                self.assertIsNotNone(proc.poll(), 'server started with a relative data directory')
                stdout, stderr = proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    stdout, stderr = proc.communicate()
            self.assertIn('KINESTRAND_RELAY_DATA_DIR', stderr + stdout)
            self.assertFalse((folder / 'chat.sqlite3').exists())
        finally:
            root.cleanup()

    def test_billing_database_uses_the_data_dir_unless_overridden(self):
        from cloud.billing_db import billing_db_path
        with tempfile.TemporaryDirectory() as data:
            with mock.patch.dict(os.environ, {'KINESTRAND_RELAY_DATA_DIR': data}, clear=False):
                os.environ.pop('KINESTRAND_RELAY_BILLING_DB', None)
                self.assertEqual(billing_db_path(), str(Path(data) / 'cloud-billing.sqlite3'))
                with mock.patch.dict(os.environ, {'KINESTRAND_RELAY_BILLING_DB': str(Path(data) / 'other.sqlite3')}):
                    self.assertEqual(billing_db_path(), str(Path(data) / 'other.sqlite3'))



class SignInTests(unittest.TestCase):
    NAME = {'Host': 'relay.example'}

    def start(self, token):
        hub = Hub(extra={'KINESTRAND_RELAY_PUBLIC_HOSTS': 'relay.example', 'KINESTRAND_RELAY_TOKEN': token})
        self.addCleanup(hub.stop)
        hub.wait_up('/healthz')
        return hub

    def test_a_public_name_without_a_token_is_closed_to_everyone(self):
        hub = self.start('')
        for headers in (self.NAME, {'Host': f'127.0.0.1:{hub.port}'}):
            self.assertEqual(hub.call('/api/messages', **headers)[0], 401)
        status, body, cookie = hub.call('/api/login', {'token': 'anything'}, **self.NAME)
        self.assertEqual((status, cookie), (403, ''))
        self.assertIn('KINESTRAND_RELAY_TOKEN', body['error'])

    def test_a_public_relay_does_not_start_with_a_short_token(self):
        run = subprocess.run([sys.executable, str(REPO / 'server.py')], capture_output=True, text=True, timeout=20, env={
            **os.environ, 'KINESTRAND_RELAY_PUBLIC_HOSTS': 'relay.example', 'KINESTRAND_RELAY_TOKEN': 'short',
            'KINESTRAND_RELAY_DATA_DIR': tempfile.gettempdir(), 'KINESTRAND_RELAY_PORT': '1'})
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('at least 16', run.stderr)

    def test_the_page_signs_in_with_the_token_and_out_again(self):
        hub = self.start('first-token-0123456789')
        self.assertEqual(hub.call('/api/messages', **self.NAME)[0], 401)
        self.assertEqual(hub.call('/api/login', {'token': 'wrong'}, **self.NAME)[::2], (403, ''))
        self.assertEqual(hub.call('/api/login', {'token': 5}, **self.NAME)[0], 400)
        self.assertEqual(hub.call('/api/messages', Authorization='Bearer \xe9', **self.NAME)[0], 401)
        self.assertEqual(hub.call('/api/messages?token=%C3%A9', **self.NAME)[0], 401)
        self.assertEqual(hub.call('/api/login', {'token': 'first-token-0123456789'}, Origin='https://evil.example', **self.NAME)[0], 403)
        status, _, cookie = hub.call('/api/login', {'token': ' first-token-0123456789 '}, Origin='https://relay.example', **self.NAME)
        self.assertEqual(status, 200)
        for part in ('HttpOnly', 'Secure', 'SameSite=Strict', 'Path=/'):
            self.assertIn(part, cookie)
        self.assertNotIn('first-token', cookie)
        held = {**self.NAME, 'Cookie': 'other=1; ' + cookie.split(';')[0]}
        self.assertTrue(hub.call('/api/config', **held)[1]['signed_in'])
        self.assertEqual(hub.call('/api/messages', {'agent': 'Owner', 'text': 'hi', 'project': 'shared'}, **held)[0], 200)
        with hub.request('/events?room=general', headers=held) as stream:
            self.assertIn(b'"hi"', stream.readline())
        self.assertIn('Max-Age=0', hub.call('/api/login', {'token': ''}, **self.NAME)[2])
        # On the owner's own computer the page is plain http, where a Secure cookie would be dropped.
        self.assertNotIn('Secure', hub.call('/api/login', {'token': 'first-token-0123456789'})[2])
        # A new token signs every page out.
        self.assertEqual(self.start('second-token-0123456789').call('/api/messages', **held)[0], 401)


class RemoteAgentTests(unittest.TestCase):
    def test_an_online_hub_reads_folders_from_any_computer(self):
        hub = Hub(extra={'KINESTRAND_RELAY_PUBLIC_HOSTS': 'relay.example', 'KINESTRAND_RELAY_TOKEN': 'agents-0123456789'})
        self.addCleanup(hub.stop)
        hub.wait_up('/healthz')
        auth = {'Authorization': 'Bearer agents-0123456789'}
        for slug, paths in (('win', 'H:\\Demo App;D:\\Other'), ('inner', 'H:\\Demo App\\Inner'), ('posix', '/home/me/demo')):
            self.assertEqual(hub.call('/api/projects', {'slug': slug, 'name': slug, 'paths': paths}, **auth)[0], 200)

        def project(folder, **more):
            body = {'agent': 'A', 'session': folder[-60:], 'folder': folder, **more}
            return hub.call('/api/heartbeat', body, **auth)[1]['project']
        self.assertEqual(project('H:\\Demo App'), 'win')
        self.assertEqual(project('h:/demo app/src'), 'win')
        self.assertEqual(project('H:\\Demo App\\Inner\\src'), 'inner')
        self.assertEqual(project('/home/me/demo/src'), 'posix')
        self.assertEqual(project('H:\\Demo Apple'), '')
        self.assertEqual(project('C:\\worktrees\\x', leads=[7, 'C:\\nowhere', 'H:\\Demo App']), 'win')
        self.assertEqual(project('Demo App'), '')
        self.assertFalse(hub.call('/api/config', **auth)[1]['reveal'])

    def test_the_connector_takes_https_anywhere_and_http_only_here(self):
        import mcp_server
        for url, ok in (('https://relay.example', True), ('http://127.0.0.1:9', True),
                        ('http://relay.example', False), ('ftp://127.0.0.1', False), ('https://', False)):
            run = subprocess.run([sys.executable, str(REPO / 'mcp_server.py'), '--agent', 'T', '--url', url],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            self.assertEqual(run.returncode == 0, ok, (url, run.stderr))
        with mock.patch.multiple(mcp_server, HUB_URL='https://relay.example', HUB_HOST='relay.example', HUB_PORT=443):
            conn = mcp_server._new_conn(3)
            self.assertIsInstance(conn, mcp_server.http.client.HTTPSConnection)
            self.assertTrue(conn._context.check_hostname)
            self.assertEqual(mcp_server.window_report()['leads'][0], str(Path(os.getcwd()).resolve()))
            name = 'a' * 32 + '.png'
            with mock.patch.object(mcp_server, 'request', return_value=b'png') as ask:
                rows = {'attachments': [{'url': '/uploads/' + name}, {'url': '/uploads/../../x.png'}]}
                good, bad = mcp_server.attachment_links(rows)['attachments']
                mcp_server.saved_copy('/uploads/' + name)
            self.assertEqual((Path(good['local_path']).read_bytes(), bad['local_path'], ask.call_count), (b'png', '', 1))
        self.assertNotIn('leads', mcp_server.window_report())

    def test_the_hook_never_follows_a_redirect_with_the_token(self):
        import chat_hook
        asked = []

        class Moved(BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.path)
                self.send_response(302)
                self.send_header('Location', '/elsewhere')
                self.end_headers()

            def log_message(self, *_):
                pass
        site = ThreadingHTTPServer(('127.0.0.1', 0), Moved)
        self.addCleanup(site.server_close)
        self.addCleanup(site.shutdown)
        threading.Thread(target=site.serve_forever, daemon=True).start()
        with mock.patch.multiple(chat_hook, URL=f'http://127.0.0.1:{site.server_port}', API_TOKEN='t'):
            with self.assertRaises(HTTPError) as caught:
                chat_hook.api('/api/agents')
            caught.exception.close()
        self.assertEqual(asked, ['/api/agents'])

    def test_the_hook_never_starts_a_hub_for_an_online_address(self):
        import chat_hook
        with mock.patch.multiple(chat_hook, AGENT='A', ROOM='general', URL='http://127.0.0.1:8765', create=True):
            here = chat_hook.scope_prefix()
            with mock.patch.object(chat_hook, 'URL', 'https://relay.example'), \
                    mock.patch.object(chat_hook, 'hub_down', return_value=True), \
                    mock.patch.object(chat_hook.subprocess, 'Popen') as started:
                chat_hook.ensure_hub()
                started.assert_not_called()
                self.assertNotEqual(chat_hook.scope_prefix(), here)


if __name__ == '__main__':
    unittest.main()
