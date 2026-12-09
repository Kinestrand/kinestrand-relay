# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

import tools.offsite_backup as backup  # noqa: E402

UTC = timezone.utc
PUT_AUTHORIZATION = (
    'AWS4-HMAC-SHA256 Credential=test-access-key/20261209/auto/s3/aws4_request, '
    'SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date, '
    'Signature=cb8ce9b8d2adb57b6853e2bf30d179104590d1e3a7b39b79936908fb7a348c14'
)


class MemoryStore:
    def __init__(self):
        self.objects = {}
        self.puts = []

    def put(self, key, body, content_type):
        self.objects[key] = body
        self.puts.append(key)

    def get(self, key):
        if key not in self.objects:
            raise FileNotFoundError(key)
        return self.objects[key]

    def list_keys(self, prefix):
        return sorted(key for key in self.objects if key.startswith(prefix))

    def delete(self, key):
        self.objects.pop(key, None)


def make_db(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE notes(body TEXT)')
        db.executemany('INSERT INTO notes VALUES (?)', [(row,) for row in rows])


class SnapshotTests(unittest.TestCase):
    def test_online_backup_hides_uncommitted_rows_and_checks_the_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'chat.sqlite3'
            make_db(source, ['kept'])
            with sqlite3.connect(source) as setup:
                setup.execute('PRAGMA journal_mode=WAL')
            live = sqlite3.connect(source)
            live.execute('BEGIN')
            live.execute('INSERT INTO notes VALUES (?)', ('hidden',))
            dest = Path(temp) / 'copy.sqlite3'
            try:
                backup.snapshot_sqlite(source, dest)
                with sqlite3.connect(dest) as copy:
                    self.assertEqual(copy.execute('PRAGMA quick_check').fetchall(), [('ok',)])
                    self.assertEqual(
                        [row[0] for row in copy.execute('SELECT body FROM notes')],
                        ['kept'],
                    )
            finally:
                live.close()

    def test_collects_nested_databases_and_uploads_and_skips_local_backup_dirs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_db(root / 'chat.sqlite3', ['home'])
            make_db(root / 'tenants' / 'ab' / 'chat.sqlite3', ['customer'])
            make_db(root / 'backups' / 'chat.sqlite3', ['local-copy'])
            make_db(root / '.previous' / 'chat.sqlite3', ['old'])
            (root / 'uploads').mkdir()
            (root / 'uploads' / 'pic.png').write_bytes(b'png')
            (root / 'notes.txt').write_text('not a database', encoding='utf-8')
            (root / 'chat.sqlite3-wal').write_bytes(b'wal')
            link = root / 'linked.sqlite3'
            try:
                link.symlink_to(root / 'chat.sqlite3')
            except OSError:
                link = None
            found = dict(backup.iter_backup_files(root))
            self.assertEqual(found['chat.sqlite3'].name, 'chat.sqlite3')
            self.assertIn('tenants/ab/chat.sqlite3', found)
            self.assertIn('uploads/pic.png', found)
            self.assertNotIn('backups/chat.sqlite3', found)
            self.assertNotIn('.previous/chat.sqlite3', found)
            self.assertNotIn('notes.txt', found)
            self.assertNotIn('chat.sqlite3-wal', found)
            if link is not None:
                self.assertNotIn('linked.sqlite3', found)

    def test_a_bad_database_is_not_published(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_db(root / 'chat.sqlite3', ['ok'])
            (root / 'cloud-billing.sqlite3').write_text('not a database', encoding='utf-8')
            store = MemoryStore()
            with self.assertRaises((sqlite3.DatabaseError, RuntimeError)):
                backup.backup_data(root, store, now=datetime(2026, 12, 9, 8, tzinfo=UTC))
            self.assertEqual(store.puts, [])


class PublishTests(unittest.TestCase):
    def test_publish_then_restore_round_trip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'data'
            make_db(root / 'chat.sqlite3', ['hello'])
            (root / 'uploads').mkdir(parents=True)
            (root / 'uploads' / 'pic.png').write_bytes(b'\x89png')
            store = MemoryStore()
            when = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)
            stamp = backup.backup_data(root, store, now=when, keep_days=14)
            self.assertEqual(stamp, '20261209T080000Z')
            self.assertTrue(store.puts[-1].endswith('/manifest.json'))
            manifest = json.loads(store.get(f'offsite/{stamp}/manifest.json'))
            self.assertEqual(
                manifest['files']['chat.sqlite3']['sha256'],
                hashlib.sha256(store.get(f'offsite/{stamp}/chat.sqlite3')).hexdigest(),
            )
            restored = Path(temp) / 'restored'
            backup.restore_data(store, stamp, restored)
            with sqlite3.connect(restored / 'chat.sqlite3') as db:
                self.assertEqual(db.execute('SELECT body FROM notes').fetchone()[0], 'hello')
            self.assertEqual((restored / 'uploads' / 'pic.png').read_bytes(), b'\x89png')

    def test_restore_refuses_to_cover_a_live_folder_unless_asked(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'data'
            make_db(root / 'chat.sqlite3', ['new'])
            store = MemoryStore()
            stamp = backup.backup_data(root, store, now=datetime(2026, 12, 9, 8, tzinfo=UTC))
            live = Path(temp) / 'live'
            make_db(live / 'chat.sqlite3', ['current'])
            with self.assertRaises(FileExistsError):
                backup.restore_data(store, stamp, live)
            with sqlite3.connect(live / 'chat.sqlite3') as db:
                self.assertEqual(db.execute('SELECT body FROM notes').fetchone()[0], 'current')
            backup.restore_data(store, stamp, live, replace=True)
            with sqlite3.connect(live / 'chat.sqlite3') as db:
                self.assertEqual(db.execute('SELECT body FROM notes').fetchone()[0], 'new')
            previous = list((live / '.previous').rglob('chat.sqlite3'))
            self.assertEqual(len(previous), 1)
            with sqlite3.connect(previous[0]) as db:
                self.assertEqual(db.execute('SELECT body FROM notes').fetchone()[0], 'current')

    def test_restore_rejects_a_path_that_escapes_the_folder(self):
        store = MemoryStore()
        stamp = '20261209T080000Z'
        store.put(
            f'offsite/{stamp}/manifest.json',
            json.dumps({'stamp': stamp, 'files': {'../outside.txt': {'sha256': 'abc', 'bytes': 1}}}).encode(),
            'application/json',
        )
        store.put(f'offsite/{stamp}/../outside.txt', b'x', 'application/octet-stream')
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                backup.restore_data(store, stamp, Path(temp))
            self.assertFalse((Path(temp).parent / 'outside.txt').exists())

    def test_old_copies_are_deleted_and_the_newest_stay(self):
        store = MemoryStore()
        now = datetime(2026, 12, 9, 8, tzinfo=UTC)
        store.put('offsite/20261206T080000Z/manifest.json', b'{}', 'application/json')
        store.put('offsite/20261206T080000Z/chat.sqlite3', b'old', 'application/octet-stream')
        store.put('offsite/20261208T080000Z/chat.sqlite3', b'keep', 'application/octet-stream')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_db(root / 'chat.sqlite3', ['today'])
            backup.backup_data(root, store, now=now, keep_days=2)
        self.assertFalse(any(key.startswith('offsite/20261206T080000Z/') for key in store.objects))
        self.assertIn('offsite/20261208T080000Z/chat.sqlite3', store.objects)
        self.assertIn('offsite/20261209T080000Z/manifest.json', store.objects)


class ScheduleTests(unittest.TestCase):
    def test_runs_after_the_hour_when_today_is_missing(self):
        hour = 8
        self.assertFalse(backup.should_run(datetime(2026, 12, 9, 7, 30, tzinfo=UTC), hour, None))
        self.assertTrue(backup.should_run(datetime(2026, 12, 9, 8, 0, tzinfo=UTC), hour, None))
        self.assertTrue(backup.should_run(datetime(2026, 12, 9, 9, 0, tzinfo=UTC), hour, datetime(2026, 12, 8).date()))
        self.assertFalse(backup.should_run(datetime(2026, 12, 9, 9, 0, tzinfo=UTC), hour, datetime(2026, 12, 9).date()))
        self.assertFalse(backup.should_run(datetime(2026, 12, 9, 3, 0, tzinfo=UTC), hour, datetime(2026, 12, 8).date()))
        self.assertEqual(backup.seconds_until(datetime(2026, 12, 9, 7, 30, tzinfo=UTC), hour), 1800)
        self.assertEqual(backup.seconds_until(datetime(2026, 12, 9, 8, 0, tzinfo=UTC), hour), 86400)

    def test_a_second_tick_the_same_day_does_not_upload_again(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_db(root / 'chat.sqlite3', ['once'])
            store = MemoryStore()
            now = datetime(2026, 12, 9, 9, tzinfo=UTC)
            first = backup.scheduler_tick(root, store, now=now, hour=8)
            second = backup.scheduler_tick(root, store, now=now + timedelta(minutes=5), hour=8)
            self.assertEqual(first, '20261209T090000Z')
            self.assertIsNone(second)
            self.assertEqual(sum(key.endswith('/manifest.json') for key in store.puts), 1)

    def test_backup_stays_off_until_every_setting_is_present(self):
        self.assertEqual(backup.backup_mode({}), 'off')
        self.assertEqual(backup.backup_mode({'KINESTRAND_RELAY_R2_BUCKET': 'relay'}), 'incomplete')
        ready = {
            'KINESTRAND_RELAY_R2_BUCKET': 'relay',
            'KINESTRAND_RELAY_R2_ENDPOINT': 'https://example.r2.cloudflarestorage.com',
            'KINESTRAND_RELAY_R2_ACCESS_KEY_ID': 'test-access-key',
            'KINESTRAND_RELAY_R2_SECRET_ACCESS_KEY': 'test-secret-key',
        }
        self.assertEqual(backup.backup_mode(ready), 'ready')

    def test_command_exits_quietly_when_backup_is_off(self):
        env = dict(os.environ)
        for name in (
            'KINESTRAND_RELAY_R2_BUCKET', 'KINESTRAND_RELAY_R2_ENDPOINT',
            'KINESTRAND_RELAY_R2_ACCESS_KEY_ID', 'KINESTRAND_RELAY_R2_SECRET_ACCESS_KEY',
        ):
            env.pop(name, None)
        proc = subprocess.run(
            [sys.executable, str(REPO / 'tools' / 'offsite_backup.py'), '--once'],
            env=env, capture_output=True, text=True, cwd=REPO,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('off', proc.stdout.lower())
        self.assertNotIn('test-secret-key', proc.stdout + proc.stderr)

        env['KINESTRAND_RELAY_R2_BUCKET'] = 'relay'
        incomplete = subprocess.run(
            [sys.executable, str(REPO / 'tools' / 'offsite_backup.py'), '--once'],
            env=env, capture_output=True, text=True, cwd=REPO,
        )
        self.assertEqual(incomplete.returncode, 2)
        self.assertIn('incomplete', (incomplete.stdout + incomplete.stderr).lower())


class RequestSigningTests(unittest.TestCase):
    def test_signature_matches_the_fixed_request(self):
        header = backup.authorization_header(
            method='PUT',
            uri='/relay-bucket/offsite/20261209T080000Z/hello.txt',
            query=(),
            host='example.r2.cloudflarestorage.com',
            payload=b'hello',
            content_type='application/octet-stream',
            access_key='test-access-key',
            secret_key='test-secret-key',
            region='auto',
            amz_date='20261209T080000Z',
        )
        self.assertEqual(header, PUT_AUTHORIZATION)

    def test_store_round_trip_over_http_and_errors_hide_the_secret(self):
        secret = 'test-secret-key'
        boxes = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_PUT(self):
                length = int(self.headers.get('Content-Length', '0'))
                body = self.rfile.read(length)
                digest = hashlib.sha256(body).hexdigest()
                if self.headers.get('x-amz-content-sha256') != digest:
                    self.send_response(400)
                    self.end_headers()
                    return
                if not str(self.headers.get('Authorization', '')).startswith('AWS4-HMAC-SHA256 '):
                    self.send_response(400)
                    self.end_headers()
                    return
                boxes[self.path] = body
                self.send_response(200)
                self.end_headers()

            def do_GET(self):
                if self.path not in boxes:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = boxes[self.path]
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_DELETE(self):
                boxes.pop(self.path, None)
                self.send_response(204)
                self.end_headers()

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        try:
            store = backup.R2Store(
                endpoint=f'http://{host}:{port}',
                bucket='relay-bucket',
                access_key='test-access-key',
                secret_key=secret,
                region='auto',
                clock=lambda: datetime(2026, 12, 9, 8, tzinfo=UTC),
            )
            store.put('offsite/hello.txt', b'hello', 'application/octet-stream')
            self.assertEqual(store.get('offsite/hello.txt'), b'hello')
            with __import__('socket').socket() as sock:
                sock.bind(('127.0.0.1', 0))
                closed = sock.getsockname()[1]
            refused = backup.R2Store(
                endpoint=f'http://127.0.0.1:{closed}',
                bucket='relay-bucket',
                access_key='test-access-key',
                secret_key=secret,
                region='auto',
                clock=lambda: datetime(2026, 12, 9, 8, tzinfo=UTC),
            )
            with self.assertRaises(RuntimeError) as caught:
                refused.put('offsite/again.txt', b'hello', 'application/octet-stream')
            self.assertNotIn(secret, str(caught.exception))
        finally:
            server.shutdown()
            thread.join(timeout=3)
            server.server_close()


class ServerWiringTests(unittest.TestCase):
    def test_running_server_uploads_when_backup_is_configured(self):
        uploaded = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_PUT(self):
                length = int(self.headers.get('Content-Length', '0'))
                uploaded[self.path] = self.rfile.read(length)
                self.send_response(200)
                self.end_headers()

            def do_GET(self):
                body = b'<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>'
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_DELETE(self):
                self.send_response(204)
                self.end_headers()

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        data = tempfile.TemporaryDirectory()
        try:
            env = dict(os.environ)
            for name in (
                'KINESTRAND_RELAY_BIND', 'KINESTRAND_RELAY_PUBLIC_HOSTS', 'KINESTRAND_RELAY_TOKEN',
                'KINESTRAND_RELAY_CLOUD', 'KINESTRAND_RELAY_BILLING_DB',
            ):
                env.pop(name, None)
            env.update({
                'KINESTRAND_RELAY_OWNER': 'Owner',
                'KINESTRAND_RELAY_CONFIG': str(Path(data.name) / 'missing.json'),
                'KINESTRAND_RELAY_DATA_DIR': data.name,
                'KINESTRAND_RELAY_BIND': '127.0.0.1',
                'KINESTRAND_RELAY_R2_BUCKET': 'relay-bucket',
                'KINESTRAND_RELAY_R2_ENDPOINT': f'http://{host}:{port}',
                'KINESTRAND_RELAY_R2_ACCESS_KEY_ID': 'test-access-key',
                'KINESTRAND_RELAY_R2_SECRET_ACCESS_KEY': 'test-secret-key',
                'KINESTRAND_RELAY_BACKUP_HOUR_UTC': '0',
                'KINESTRAND_RELAY_BACKUP_KEEP_DAYS': '14',
            })
            with __import__('socket').socket() as sock:
                sock.bind(('127.0.0.1', 0))
                listen = sock.getsockname()[1]
            proc = subprocess.Popen(
                [sys.executable, str(REPO / 'server.py'), '--port', str(listen)],
                cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline and not any(path.endswith('/manifest.json') for path in uploaded):
                    if proc.poll() is not None:
                        err = proc.stderr.read().decode('utf-8', 'replace')
                        self.fail(err)
                    time.sleep(0.05)
                self.assertTrue(any(path.endswith('/manifest.json') for path in uploaded))
                with urlopen(f'http://127.0.0.1:{listen}/healthz', timeout=2) as response:
                    self.assertEqual(response.status, 200)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.communicate(timeout=5)
        finally:
            data.cleanup()
            server.shutdown()
            thread.join(timeout=3)
            server.server_close()


if __name__ == '__main__':
    unittest.main()
