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
            hub.wait_up()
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


if __name__ == '__main__':
    unittest.main()
