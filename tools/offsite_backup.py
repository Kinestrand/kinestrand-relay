# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Copy Relay databases to an S3-compatible store. Off unless the settings are complete.

The copy uses SQLite's online backup API, so Relay can keep running while it
is taken. A manifest is uploaded last. A restore checks every file against
that manifest before it writes anything into place.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlparse
from xml.etree import ElementTree

UTC = timezone.utc
PREFIX = 'offsite'
STAMP_RE = re.compile(r'^offsite/(\d{8}T\d{6}Z)/')
SETTINGS = (
    'KINESTRAND_RELAY_R2_BUCKET',
    'KINESTRAND_RELAY_R2_ENDPOINT',
    'KINESTRAND_RELAY_R2_ACCESS_KEY_ID',
    'KINESTRAND_RELAY_R2_SECRET_ACCESS_KEY',
)


def backup_mode(env):
    values = [str(env.get(name, '') or '').strip() for name in SETTINGS]
    if not any(values):
        return 'off'
    if not all(values):
        return 'incomplete'
    return 'ready'


def backup_hour(env):
    raw = str(env.get('KINESTRAND_RELAY_BACKUP_HOUR_UTC', '') or '').strip()
    if not raw:
        return 8
    try:
        hour = int(raw)
    except ValueError:
        raise ValueError('KINESTRAND_RELAY_BACKUP_HOUR_UTC must be an integer') from None
    if not 0 <= hour <= 23:
        raise ValueError('KINESTRAND_RELAY_BACKUP_HOUR_UTC must be 0 through 23')
    return hour


def keep_days(env):
    raw = str(env.get('KINESTRAND_RELAY_BACKUP_KEEP_DAYS', '') or '').strip()
    if not raw:
        return 14
    try:
        days = int(raw)
    except ValueError:
        raise ValueError('KINESTRAND_RELAY_BACKUP_KEEP_DAYS must be an integer') from None
    if days < 1:
        raise ValueError('KINESTRAND_RELAY_BACKUP_KEEP_DAYS must be at least 1')
    return days


def data_root_from_env(env=None):
    env = os.environ if env is None else env
    raw = str(env.get('KINESTRAND_RELAY_DATA_DIR', '') or '').strip()
    if not raw:
        return Path(__file__).resolve().parent.parent
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError('KINESTRAND_RELAY_DATA_DIR must be an absolute path')
    return path


def should_run(now, hour, last_date):
    if now.tzinfo is None:
        raise ValueError('now must be timezone-aware')
    if not 0 <= int(hour) <= 23:
        raise ValueError('backup hour must be 0 through 23')
    if last_date == now.date():
        return False
    scheduled = now.replace(hour=int(hour), minute=0, second=0, microsecond=0)
    return now >= scheduled


def seconds_until(now, hour):
    if now.tzinfo is None:
        raise ValueError('now must be timezone-aware')
    target = now.replace(hour=int(hour), minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def quick_check(path):
    """True when SQLite reports the file is intact. The connection is closed before return.

    On Windows a database file stays locked until its connection is closed, so a
    later rename or delete would fail if this stayed open.
    """
    db = sqlite3.connect(path)
    try:
        return db.execute('PRAGMA quick_check').fetchall() == [('ok',)]
    finally:
        db.close()


def snapshot_sqlite(source, dest):
    """Consistent copy via the SQLite backup API, then a quick check."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    src = sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True, timeout=10)
    out = sqlite3.connect(dest)
    try:
        src.backup(out)
        checked = out.execute('PRAGMA quick_check').fetchall()
        if checked != [('ok',)]:
            raise RuntimeError('Database check failed')
    except Exception:
        out.close()
        src.close()
        dest.unlink(missing_ok=True)
        raise
    out.close()
    src.close()


def iter_backup_files(root):
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [name for name in dirnames if name != 'backups' and not name.startswith('.')]
        current = Path(dirpath)
        for name in filenames:
            if name.startswith('.'):
                continue
            path = current / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
            except OSError:
                continue
            rel = path.relative_to(root).as_posix()
            if name.endswith('.sqlite3'):
                yield rel, path
            elif 'uploads' in PurePosixPath(rel).parts[:-1]:
                yield rel, path


def _stamp(now):
    return now.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')


def _parse_stamp(stamp):
    if not re.fullmatch(r'\d{8}T\d{6}Z', stamp or ''):
        raise ValueError('Invalid backup stamp')
    return datetime.strptime(stamp, '%Y%m%dT%H%M%SZ').replace(tzinfo=UTC)


def backup_data(root, store, now=None, keep_days=14):
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError('now must be timezone-aware')
    if keep_days < 1:
        raise ValueError('keep days must be at least 1')
    root = Path(root)
    files = list(iter_backup_files(root))
    if not any(rel.endswith('.sqlite3') for rel, _path in files):
        raise RuntimeError('No database to back up')
    stamp = _stamp(now)
    manifest_files = {}
    with tempfile.TemporaryDirectory(prefix='offsite-') as temp:
        staging = Path(temp)
        for rel, path in files:
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if rel.endswith('.sqlite3'):
                snapshot_sqlite(path, dest)
            else:
                shutil.copyfile(path, dest)
            body = dest.read_bytes()
            manifest_files[rel] = {'sha256': hashlib.sha256(body).hexdigest(), 'bytes': len(body)}
        manifest = {'stamp': stamp, 'files': manifest_files}
        raw_manifest = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode('utf-8')
        prefix = f'{PREFIX}/{stamp}'
        for rel in sorted(manifest_files):
            store.put(f'{prefix}/{rel}', (staging / rel).read_bytes(), 'application/octet-stream')
        store.put(f'{prefix}/manifest.json', raw_manifest, 'application/json')
    _prune(store, keep_days, now, keep_stamp=stamp)
    return stamp


def _prune(store, days, now, keep_stamp):
    cutoff = now - timedelta(days=days)
    keys = store.list_keys(f'{PREFIX}/')
    expired = set()
    for key in keys:
        match = STAMP_RE.match(key)
        if not match:
            continue
        stamp = match.group(1)
        if stamp == keep_stamp:
            continue
        if _parse_stamp(stamp) < cutoff:
            expired.add(stamp)
    for key in keys:
        match = STAMP_RE.match(key)
        if match and match.group(1) in expired:
            store.delete(key)


def safe_relative(rel):
    if not isinstance(rel, str) or not rel or '\\' in rel or rel.startswith('/'):
        raise ValueError('Invalid backup path')
    parts = PurePosixPath(rel).parts
    if not parts or any(part in ('', '.', '..') for part in parts):
        raise ValueError('Invalid backup path')
    return rel


def safe_child(root, rel):
    rel = safe_relative(rel)
    base = Path(root).resolve()
    dest = (base / rel).resolve()
    if not dest.is_relative_to(base):
        raise ValueError('Invalid backup path')
    return dest


def restore_data(store, stamp, into, replace=False):
    _parse_stamp(stamp)
    into = Path(into)
    if not into.is_absolute():
        raise ValueError('Restore folder must be an absolute path')
    manifest = json.loads(store.get(f'{PREFIX}/{stamp}/manifest.json').decode('utf-8'))
    files = manifest.get('files')
    if not isinstance(files, dict) or manifest.get('stamp') != stamp:
        raise ValueError('Backup manifest is not usable')
    for rel in files:
        safe_relative(rel)
    into.mkdir(parents=True, exist_ok=True)
    conflicts = [rel for rel in files if safe_child(into, rel).exists()]
    if conflicts and not replace:
        raise FileExistsError('Restore folder already has data. Stop Relay and pass --replace.')
    with tempfile.TemporaryDirectory(prefix='restore-') as temp:
        staging = Path(temp)
        for rel, meta in files.items():
            if not isinstance(meta, dict) or 'sha256' not in meta or 'bytes' not in meta:
                raise ValueError('Backup manifest is not usable')
            body = store.get(f'{PREFIX}/{stamp}/{rel}')
            if hashlib.sha256(body).hexdigest() != meta['sha256'] or len(body) != meta['bytes']:
                raise RuntimeError('Backup file does not match its manifest')
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
            if rel.endswith('.sqlite3') and not quick_check(dest):
                raise RuntimeError('Database check failed')
        if replace and conflicts:
            previous = into / '.previous' / datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')
            for rel in conflicts:
                src = safe_child(into, rel)
                dest = previous / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(src, dest)
        for rel in files:
            dest = safe_child(into, rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(staging / rel, dest)


def list_stamps(store):
    found = set()
    for key in store.list_keys(f'{PREFIX}/'):
        match = STAMP_RE.match(key)
        if match and key.endswith('/manifest.json'):
            found.add(match.group(1))
    return sorted(found)


def read_marker(root):
    path = Path(root) / '.offsite-last-backup'
    try:
        text = path.read_text(encoding='utf-8').strip()
    except OSError:
        return None
    try:
        return datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        return None


def write_marker(root, day):
    path = Path(root) / '.offsite-last-backup'
    path.write_text(day.isoformat() + '\n', encoding='utf-8')


def scheduler_tick(root, store, now, hour, keep_days=14):
    if not should_run(now, hour, read_marker(root)):
        return None
    stamp = backup_data(root, store, now=now, keep_days=keep_days)
    write_marker(root, now.astimezone(UTC).date())
    return stamp


def canonical_query(query):
    parts = []
    for key, value in query:
        parts.append((quote(str(key), safe='-_.~'), quote(str(value), safe='-_.~')))
    parts.sort()
    return '&'.join(f'{key}={value}' for key, value in parts)


def authorization_header(*, method, uri, query, host, payload, content_type, access_key, secret_key, region, amz_date):
    payload = payload or b''
    payload_hash = hashlib.sha256(payload).hexdigest()
    headers = {
        'host': host,
        'x-amz-content-sha256': payload_hash,
        'x-amz-date': amz_date,
    }
    if content_type:
        headers['content-type'] = content_type
    names = sorted(headers)
    canonical_headers = ''.join(f'{name}:{headers[name]}\n' for name in names)
    signed_headers = ';'.join(names)
    canonical_request = '\n'.join([
        method,
        uri,
        canonical_query(query),
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    datestamp = amz_date[:8]
    scope = f'{datestamp}/{region}/s3/aws4_request'
    string_to_sign = '\n'.join([
        'AWS4-HMAC-SHA256',
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode('utf-8')).hexdigest(),
    ])
    key = ('AWS4' + secret_key).encode('utf-8')
    for part in (datestamp, region, 's3', 'aws4_request'):
        key = hmac.new(key, part.encode('utf-8'), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode('utf-8'), hashlib.sha256).hexdigest()
    return (
        f'AWS4-HMAC-SHA256 Credential={access_key}/{scope}, '
        f'SignedHeaders={signed_headers}, Signature={signature}'
    )


class R2Store:
    def __init__(self, endpoint, bucket, access_key, secret_key, region='auto', clock=None):
        parsed = urlparse(endpoint.rstrip('/'))
        if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError('Backup endpoint must be an http(s) URL without a password')
        if not bucket or '/' in bucket or '..' in bucket:
            raise ValueError('Backup bucket name is not valid')
        self.endpoint = endpoint.rstrip('/')
        self.host = parsed.netloc
        self.bucket = bucket
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region or 'auto'
        self.clock = clock or (lambda: datetime.now(UTC))

    def _uri(self, key):
        bucket = quote(self.bucket, safe='')
        if not key:
            return f'/{bucket}'
        return f'/{bucket}/{quote(key, safe="/")}'

    def _request(self, method, key, body=b'', content_type=None, query=()):
        payload = body or b''
        amz_date = self.clock().astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')
        uri = self._uri(key)
        header = authorization_header(
            method=method,
            uri=uri,
            query=query,
            host=self.host,
            payload=payload,
            content_type=content_type,
            access_key=self.access_key,
            secret_key=self.secret_key,
            region=self.region,
            amz_date=amz_date,
        )
        url = self.endpoint + uri
        encoded = canonical_query(query)
        if encoded:
            url += '?' + encoded
        request = urllib.request.Request(
            url,
            data=payload if method in ('PUT', 'POST') else None,
            method=method,
        )
        request.add_header('x-amz-date', amz_date)
        request.add_header('x-amz-content-sha256', hashlib.sha256(payload).hexdigest())
        if content_type:
            request.add_header('Content-Type', content_type)
        request.add_header('Authorization', header)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f'Backup store returned HTTP {exc.code} for {method}') from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise RuntimeError(f'Backup store could not be reached for {method}') from None

    def put(self, key, body, content_type):
        self._request('PUT', key, body, content_type)

    def get(self, key):
        return self._request('GET', key)

    def delete(self, key):
        self._request('DELETE', key)

    def list_keys(self, prefix):
        keys = []
        token = None
        while True:
            query = [('encoding-type', 'url'), ('list-type', '2'), ('prefix', prefix)]
            if token:
                query.append(('continuation-token', token))
            body = self._request('GET', '', query=query)
            found, token = _parse_list(body)
            keys.extend(found)
            if not token:
                return keys


def _local(tag):
    return tag.rsplit('}', 1)[-1]


def _parse_list(body):
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as exc:
        raise RuntimeError('Backup store returned an unreadable list') from exc
    keys = []
    token = None
    truncated = False
    for child in root.iter():
        name = _local(child.tag)
        if name == 'Key' and child.text:
            keys.append(unquote(child.text))
        elif name == 'IsTruncated':
            truncated = (child.text or '').strip().lower() == 'true'
        elif name == 'NextContinuationToken' and child.text:
            token = child.text
    return keys, token if truncated else None


def store_from_env():
    return R2Store(
        endpoint=os.environ['KINESTRAND_RELAY_R2_ENDPOINT'].strip(),
        bucket=os.environ['KINESTRAND_RELAY_R2_BUCKET'].strip(),
        access_key=os.environ['KINESTRAND_RELAY_R2_ACCESS_KEY_ID'].strip(),
        secret_key=os.environ['KINESTRAND_RELAY_R2_SECRET_ACCESS_KEY'].strip(),
        region=os.environ.get('KINESTRAND_RELAY_R2_REGION', '').strip() or 'auto',
    )


def start_nightly():
    try:
        hour = backup_hour(os.environ)
        days = keep_days(os.environ)
        root = data_root_from_env()
    except ValueError as exc:
        print(f'Offsite backup is off: {exc}', flush=True)
        return

    def loop():
        while True:
            failed = False
            try:
                now = datetime.now(UTC)
                ran = scheduler_tick(root, store_from_env(), now=now, hour=hour, keep_days=days)
                if ran:
                    print(f'Offsite backup stored {ran}', flush=True)
            except Exception as exc:
                failed = True
                print(f'Offsite backup failed: {exc}', flush=True)
            if failed:
                time.sleep(60)
            else:
                time.sleep(max(1.0, seconds_until(datetime.now(UTC), hour)))

    threading.Thread(target=loop, name='offsite-backup', daemon=True).start()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Copy Relay SQLite data to an S3-compatible store.')
    parser.add_argument('--once', action='store_true', help='Take one backup now')
    parser.add_argument('--list', action='store_true', help='Print stored backup stamps')
    parser.add_argument('--restore', metavar='STAMP', help='Download one stamp, for example 20261209T080000Z')
    parser.add_argument('--into', type=Path, help='Folder to restore into')
    parser.add_argument('--replace', action='store_true', help='Move existing files aside, then restore')
    args = parser.parse_args(argv)
    mode = backup_mode(os.environ)
    if mode == 'off':
        print('Offsite backup is off.')
        return 0
    if mode == 'incomplete':
        print(
            'Offsite backup is incomplete. Set the bucket, endpoint, access key, and secret, or set none of them.',
            file=sys.stderr,
        )
        return 2
    store = store_from_env()
    if args.list:
        for stamp in list_stamps(store):
            print(stamp)
        return 0
    if args.restore:
        if args.into is None:
            print('Pass --into with the folder that should receive the files.', file=sys.stderr)
            return 2
        restore_data(store, args.restore, args.into.resolve(), replace=args.replace)
        print(f'Restored {args.restore} into {args.into}')
        return 0
    root = data_root_from_env()
    stamp = backup_data(root, store, keep_days=keep_days(os.environ))
    write_marker(root, datetime.now(UTC).date())
    print(stamp)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
