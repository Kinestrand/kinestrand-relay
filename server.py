# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Local multi-agent chat hub. Optional pypdf for reading attached documents."""
import argparse
import base64
import binascii
import contextlib
import hmac
import importlib.util
import json
import os
import queue
import re
import secrets
import socket
import socketserver
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import chain
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent


def load_config():
    """Load optional JSON configuration from KINESTRAND_RELAY_CONFIG, AGENT_CHAT_CONFIG, or local-config.json."""
    cfg_path = (
        os.environ.get('KINESTRAND_RELAY_CONFIG', '').strip()
        or os.environ.get('AGENT_CHAT_CONFIG', '').strip()
    )
    cfg = Path(cfg_path) if cfg_path else (ROOT / 'local-config.json')
    try:
        data = json.loads(cfg.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(**changes):
    """Merge changes into the config file (a None value removes the key)."""
    cfg_path = (os.environ.get('KINESTRAND_RELAY_CONFIG', '').strip() or os.environ.get('AGENT_CHAT_CONFIG', '').strip())
    cfg = Path(cfg_path) if cfg_path else (ROOT / 'local-config.json')
    data = load_config()
    for k, v in changes.items():
        if v is None:
            data.pop(k, None)
        else:
            data[k] = v
    cfg.write_text(json.dumps(data, indent=2), encoding='utf-8')


def load_owner():
    """Who the hub answers to: env override, else "owner" in config, else Owner."""
    name = (
        os.environ.get('KINESTRAND_RELAY_OWNER', '').strip()
        or os.environ.get('AGENT_CHAT_OWNER', '').strip()
    )
    if not name:
        raw = load_config().get('owner', '')
        name = raw.strip() if isinstance(raw, str) else ''
    return name[:80] or 'Owner'


def load_aliases():
    """Optional mapping of canonical agent name (lowercase) -> tuple of lowercase aliases."""
    raw = os.environ.get('KINESTRAND_RELAY_ALIASES', '').strip()
    data = None
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
    if data is None:
        data = load_config().get('aliases')
    if not isinstance(data, dict):
        return {}
    aliases = {}
    for key, values in data.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if isinstance(values, str):
            values = [values]
        if isinstance(values, (list, tuple)):
            cleaned = tuple(v.strip().lower() for v in values if isinstance(v, str) and v.strip())
            if cleaned:
                aliases[key.strip().lower()] = cleaned
    return aliases


def load_token():
    """Optional bearer token protecting API, SSE, and upload endpoints."""
    token = os.environ.get('KINESTRAND_RELAY_TOKEN', '').strip()
    if not token:
        raw = load_config().get('token', '')
        token = raw.strip() if isinstance(raw, str) else ''
    return token


OWNER_LABEL = load_owner()
OWNER_NAME = OWNER_LABEL.lower()
API_TOKEN = load_token()
PAGE_COOKIE = 'kinestrand_relay'
ALIASES = load_aliases()


def telegram_settings():
    """Optional Telegram alert settings: env vars first, then local-config.json (git-ignored)."""
    cfg = load_config()
    token = os.environ.get('KINESTRAND_RELAY_TELEGRAM_TOKEN', '').strip() or str(cfg.get('telegram_bot_token', '')).strip()
    chat = os.environ.get('KINESTRAND_RELAY_TELEGRAM_CHAT', '').strip() or str(cfg.get('telegram_chat_id', '')).strip()
    return (token, chat) if token and chat else None


# In assets/. A browser asks for these without a token: the tab icons, and what it needs to install Relay as an app.
PUBLIC_FILES = {
    '/favicon.svg': ('kinestrand-relay-icon.svg', 'image/svg+xml; charset=utf-8'),
    '/favicon.png': ('kinestrand-relay-icon.png', 'image/png'),
    '/favicon.ico': ('kinestrand-relay.ico', 'image/x-icon'),
    '/manifest.json': ('manifest.json', 'application/manifest+json'),
    '/icons/icon-192.png': ('icons/icon-192.png', 'image/png'),
    '/icons/icon-512.png': ('icons/icon-512.png', 'image/png'),
    '/icons/maskable-512.png': ('icons/maskable-512.png', 'image/png'),
}

TELEGRAM_AGENT = 'Telegram'
_pairing = {}  # {'code': ...} while waiting for the owner to message their new bot


def telegram_api(token, method, **params):
    data = urllib.parse.urlencode(params).encode() if params else None
    with urllib.request.urlopen(urllib.request.Request(f'https://api.telegram.org/bot{token}/{method}', data=data), timeout=35) as r:
        return json.load(r).get('result')


def ensure_pairing():
    """A saved token with no linked chat needs a code to pair with. The code lives in memory, so a hub restart
    mid-pairing used to lose it and leave Telegram stuck: make a fresh one whenever it is missing."""
    cfg = load_config()
    if cfg.get('telegram_bot_token') and not telegram_settings() and not _pairing:
        _pairing['code'] = f'{secrets.randbelow(10**6):06d}'


def telegram_status():
    ensure_pairing()
    cfg = load_config()
    return {'connected': telegram_settings() is not None, 'bot': cfg.get('telegram_bot_name', ''),
            'pairing_code': _pairing.get('code', ''), 'waiting': bool(_pairing and cfg.get('telegram_bot_token')),
            'alert': _telegram['alert']}


def telegram_connect(token):
    """Validate a BotFather token, save it, and start pairing: the owner sends the code to the bot to link their chat."""
    token = (token or '').strip()
    if not re.match(r'^\d{5,}:[A-Za-z0-9_-]{30,}$', token):
        raise ValueError('That does not look like a BotFather token (digits, a colon, then letters)')
    try:
        me = telegram_api(token, 'getMe')
    except Exception:
        raise ValueError('Telegram rejected that token. Copy it again from @BotFather.')
    _pairing['code'] = f'{secrets.randbelow(10**6):06d}'
    save_config(telegram_bot_token=token, telegram_bot_name=me.get('username', ''), telegram_chat_id=None)
    return telegram_status()


def telegram_disconnect():
    _pairing.clear()
    with connect() as db:
        db.execute('DELETE FROM agents WHERE name=?', (TELEGRAM_AGENT,))
    save_config(telegram_bot_token=None, telegram_bot_name=None, telegram_chat_id=None)
    return telegram_status()


def telegram_pair(update, token):
    """If this update carries the pairing code, link its chat as the owner's and confirm."""
    msg = update.get('message') or {}
    if _pairing.get('code') and _pairing['code'] in (msg.get('text') or '') and (msg.get('chat') or {}).get('type') == 'private':
        chat = str(msg['chat']['id'])
        save_config(telegram_chat_id=chat)
        _pairing.clear()
        telegram_api(token, 'sendMessage', chat_id=chat, text='Connected to Kinestrand Relay. Alerts will arrive here; '
                     'use Reply on one to answer it. Start a message with @AgentName to reach one agent.')


# Which project the phone conversation is in, and how the last alert went.
# ponytail: memory only, so after a restart a message that answers nothing goes to the page's project until the next alert.
_telegram = {'project': '', 'alert': ''}
# ponytail: memory only, so a restart while Telegram is unreachable loses the alerts still waiting. The posts stay on the page.
_alerts = queue.Queue()
# First line of an alert. Telegram hands it back with a reply. Alerts sent before Dec 28 2026 have no message number.
ALERT_RE = re.compile(r'Kinestrand Relay(?: #(\d+))?: .+ -> you \((.*)\)$', re.M)


def notify_owner(ident, sender, recipient, text, project, kind=None):
    """Queue a Telegram alert for every post that names the owner or is on their "Needs you" list. None is dropped."""
    if not telegram_settings() or is_owner_name(sender):
        return
    names = {OWNER_NAME, 'owner'}
    if (names & {n.strip().lower() for n in recipient.split(',')} or any(f'@{n}' in text.lower() for n in names)
            or needs_viewer({'agent': sender, 'recipient': recipient, 'text': text, 'kind': kind}, OWNER_LABEL)):
        _alerts.put((ident, project, f'Kinestrand Relay #{ident}: {sender} -> you ({project})\n{text[:500]}'))


def telegram_send_alert():
    """Send the oldest waiting alert. A busy or unreachable Telegram only delays it; an outright refusal ends it.

    Never raises: a failure shows in the status, as type and code only, since the URL holds the token.
    """
    ident, project, body = _alerts.get()
    pause = 2
    while settings := telegram_settings():  # disconnected meanwhile: there is no phone to send it to
        try:
            # force_reply opens the phone's answer box as a reply to this alert, so the answer says what it answers.
            telegram_api(settings[0], 'sendMessage', chat_id=settings[1], text=body, reply_markup='{"force_reply":true}')
            _telegram.update(project=project, alert=f'#{ident} sent')
            return
        except Exception as e:
            code = getattr(e, 'code', 0)
            refused = 400 <= code < 500 and code != 429
            _telegram['alert'] = f'#{ident} {"not sent" if refused else "waiting"}: {type(e).__name__} {code or ""}'.strip()
            if refused:
                return
            wait, pause = pause, min(pause * 2, 60)
            if code == 429:
                with contextlib.suppress(Exception):  # Telegram says how many seconds to wait
                    wait = max(1, int(json.load(e)['parameters']['retry_after']))
            time.sleep(wait)


def telegram_alert_loop():
    while True:
        telegram_send_alert()


def telegram_inbound(update, chat_id):
    """Post one Telegram update as the owner. Only the configured chat is accepted.

    A reply to an alert is posted as the page's Reply does it: in that message's project, to the agent who asked, with
    its number. Returns False if ignored, True for such a reply, else a line telling the phone where the message went.
    """
    msg = update.get('message') or {}
    text = (msg.get('text') or '').strip()
    if str((msg.get('chat') or {}).get('id', '')) != chat_id or not text or (msg.get('from') or {}).get('is_bot'):
        return False
    alert = ALERT_RE.match((msg.get('reply_to_message') or {}).get('text') or '')
    with connect() as db:
        asked = alert and db.execute('SELECT id, room, agent FROM messages WHERE id=?', (alert[1],)).fetchone()
        room = asked['room'] if asked else 'general'
        recipient = resolve_recipient(db, '*', text)
        if asked and not EVERYONE_RE.search(text):  # the agent who asked always gets the answer
            recipient = resolve_recipient(db, asked['agent'] + ('' if recipient == '*' else ',' + recipient), text)
        try:  # same order as an agent's post: message answered, number typed, then the project this conversation is in
            project = message_project(db, room, TELEGRAM_AGENT, text, '', asked['id'] if asked else None,
                                      alert[2] if alert else _telegram['project'])
        except ValueError:
            project = active_project_for_room(db, room)['slug']
        if asked:
            text = f'Re #{asked["id"]}: {text}'
        db.execute('INSERT INTO messages(room, agent, text, created, recipient, project, attachments) VALUES(?, ?, ?, ?, ?, ?, ?)',
                   (room, OWNER_LABEL, text[:16000], time.time(), recipient, project, '[]'))
        name = active_project_for_room(db, room, project=project)['name']
    _telegram['project'] = project
    bump_state()
    return True if asked else (f'Sent to {"everyone" if recipient == "*" else recipient} in {name}. '
                               'To answer an alert, use Reply on it.')


def telegram_poll_loop():
    """Long-poll Telegram so the owner can message every agent from a phone. Idle if Telegram isn't configured."""
    offset, last_token = 0, ''
    while True:
        cfg = load_config()
        token = os.environ.get('KINESTRAND_RELAY_TELEGRAM_TOKEN', '').strip() or str(cfg.get('telegram_bot_token', '')).strip()
        if not token:
            time.sleep(3)
            continue
        if token != last_token:  # update ids are per bot
            offset, last_token = 0, token
        ensure_pairing()
        try:
            updates = telegram_api(token, 'getUpdates', timeout=25, offset=offset) or []
            with connect() as db:  # list the bot among the agents; this poll is its heartbeat
                db.execute('INSERT INTO agents(name, seen) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET seen=excluded.seen',
                           (TELEGRAM_AGENT, time.time()))
            for u in updates:
                offset = max(offset, u['update_id'] + 1)
                settings = telegram_settings()
                if settings:
                    note = telegram_inbound(u, settings[1])
                    if isinstance(note, str):
                        telegram_api(token, 'sendMessage', chat_id=settings[1], text=note, disable_notification='true')
                else:
                    telegram_pair(u, token)
        except Exception:  # network blips must never kill the poller
            time.sleep(5)


MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_UPLOAD_BODY = 12 * 1024 * 1024
UPLOAD_ID = re.compile(r'^[0-9a-f]{32}\.(?:png|jpg|gif|webp|pdf)$')
IMAGE_EXTENSIONS = {'application/pdf': '.pdf', 'image/png': '.png', 'image/jpeg': '.jpg', 'image/gif': '.gif', 'image/webp': '.webp'}
MENTION_RE = re.compile(r'(?<![A-Za-z0-9_.-])@([A-Za-z0-9_.-]{1,80})(?![A-Za-z0-9_.-/(])')
condition = threading.Condition()
state_version = 0
_registry_mtime = None
_registry_lock = threading.Lock()
SSE_SEM = threading.BoundedSemaphore(64)
WAIT_SEM = threading.BoundedSemaphore(128)

# Same visibility rule as messages(): broadcasts, messages to the viewer, and the viewer's own.
VISIBLE = """(recipient='*' OR lower(recipient)=lower(?)
    OR instr(',' || lower(recipient) || ',', ',' || lower(?) || ',') > 0 OR lower(agent)=lower(?))"""
NEEDS_STATE = f'needs {OWNER_LABEL}'
WORK_STATES = ('open', 'working', 'blocked', NEEDS_STATE, 'shipped')
# Lines an agent can put in an ordinary message to add or update a work row.
WORK_NEW_RE = re.compile(r'^WORK:[ \t]*(\S[^\r\n]{0,199}?)[ \t]*\r?$', re.M)
WORK_SET_RE = re.compile(r'^W-(\d{1,9})[ \t]+(state|eta)[ \t]*:[ \t]*([^\r\n]{0,80}?)[ \t]*\r?$', re.M | re.I)
WORK_TAG_RE = re.compile(r'(?<![A-Za-z0-9_-])W-(\d{1,9})(?![A-Za-z0-9_])', re.I)
# Parts of a title that change between repeats of one assignment: clock times, dates, @names and (1/2).
WORK_VARIES_RE = re.compile(
    r'\b\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z\b|[+-]\d{2}:?\d{2}\b)?)?\b'
    r'|\b\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?m\b\.?)?(?:\s+[ecmp][ds]?t\b)?'
    r'|(?<![\w.])@[a-z][\w.-]*|\(\d+\s*/\s*\d+\)', re.I)


class FastThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        """Bind the port without a reverse DNS lookup.

        The stock HTTP server looks up a hostname after bind and before listen.
        That lookup can stall for about half a minute. Until it finishes, the
        port is taken but not open, so clients time out. Relay does not use
        the looked-up name.
        """
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


def data_dir():
    """Folder for SQLite and uploads. Unset means the folder that holds server.py."""
    raw = os.environ.get('KINESTRAND_RELAY_DATA_DIR', '').strip()
    if not raw:
        return ROOT
    path = Path(raw)
    if not path.is_absolute():
        raise SystemExit('KINESTRAND_RELAY_DATA_DIR must be an absolute path')
    return path


def uploads_dir():
    return data_dir() / 'uploads'


@contextlib.contextmanager
def connect():
    db = sqlite3.connect(data_dir() / 'chat.sqlite3', timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA busy_timeout=5000')
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def init_db(*, keep_registry=False):
    if (data_dir() / 'chat.sqlite3').is_file():
        import relay_import
        relay_import.before_upgrade(data_dir())
    with connect() as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=NORMAL')
        db.executescript(
            """
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room TEXT,
                agent TEXT,
                text TEXT,
                created REAL,
                recipient TEXT DEFAULT '*',
                project TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS room_cursor ON messages(room, id);
            CREATE TABLE IF NOT EXISTS agents(name TEXT PRIMARY KEY, seen REAL);
            CREATE TABLE IF NOT EXISTS projects(
                slug TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                paths TEXT DEFAULT '',
                updated REAL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS projects_by_slug_nocase ON projects(slug COLLATE NOCASE);
            CREATE TABLE IF NOT EXISTS memory_policy(project TEXT PRIMARY KEY, access TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS project_notes(
                id INTEGER PRIMARY KEY, project TEXT NOT NULL, agent TEXT NOT NULL,
                title TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS notes_by_project ON project_notes(project, id);
            CREATE TABLE IF NOT EXISTS project_merges(old TEXT PRIMARY KEY COLLATE NOCASE, target TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS agent_project(
                room TEXT NOT NULL, agent TEXT NOT NULL COLLATE NOCASE,
                project TEXT NOT NULL, updated REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(room, agent)
            );
            CREATE TABLE IF NOT EXISTS room_state(
                room TEXT PRIMARY KEY,
                project TEXT DEFAULT 'shared',
                updated_by TEXT DEFAULT '',
                updated REAL DEFAULT 0
            );
            """
        )
        cols = {r['name'] for r in db.execute('PRAGMA table_info(messages)')}
        if 'recipient' not in cols:
            db.execute("ALTER TABLE messages ADD COLUMN recipient TEXT DEFAULT '*'")
        # Count visible rows and find assignments without reading message bodies.
        db.execute('CREATE INDEX IF NOT EXISTS message_routing ON messages(room, id, recipient, agent)')
        if 'project' not in cols:
            db.execute("ALTER TABLE messages ADD COLUMN project TEXT DEFAULT ''")
        if 'attachments' not in cols:
            db.execute("ALTER TABLE messages ADD COLUMN attachments TEXT NOT NULL DEFAULT '[]'")
        db.execute('CREATE TABLE IF NOT EXISTS uploads(id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL, size INTEGER NOT NULL, created REAL NOT NULL)')
        db.execute("""CREATE TABLE IF NOT EXISTS work(id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL,
            title TEXT NOT NULL, owner TEXT NOT NULL DEFAULT '', due TEXT NOT NULL DEFAULT '',
            eta TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'open', source_id INTEGER,
            updated REAL NOT NULL, updated_by TEXT NOT NULL DEFAULT '', project TEXT NOT NULL DEFAULT '')""")
        if 'project' not in {r['name'] for r in db.execute('PRAGMA table_info(work)')}:
            db.execute("ALTER TABLE work ADD COLUMN project TEXT NOT NULL DEFAULT ''")
            db.execute("""UPDATE work SET project=COALESCE((SELECT project FROM messages
                          WHERE messages.id=work.source_id AND messages.room=work.room), '')""")
        db.execute('CREATE TABLE IF NOT EXISTS needs_done(message_id INTEGER PRIMARY KEY, created REAL NOT NULL)')
        # Repeat WORK: messages, so they show in the row they updated.
        db.execute('CREATE TABLE IF NOT EXISTS work_posts(work_id INTEGER NOT NULL, message_id INTEGER NOT NULL, '
                   'PRIMARY KEY(work_id, message_id))')
        if 'kind' not in cols:
            db.execute('ALTER TABLE messages ADD COLUMN kind TEXT')
        if db.execute('PRAGMA user_version').fetchone()[0] < 1:
            # Requests used to drop off the list after 72 hours. They now stay until answered, so close the ones already gone.
            db.execute('INSERT OR IGNORE INTO needs_done(message_id, created) SELECT id, ? FROM messages WHERE created<?',
                       (time.time(), time.time() - 72 * 3600))
            db.execute('PRAGMA user_version=1')
        # Self-reported agent states (working, blocked, idle, done), one row per agent, session and project.
        db.execute('CREATE TABLE IF NOT EXISTS agent_state('
                   'agent TEXT NOT NULL, session TEXT NOT NULL DEFAULT \'\', project TEXT NOT NULL DEFAULT \'\', '
                   'state TEXT NOT NULL, message_id INTEGER, updated REAL NOT NULL, read_at REAL, '
                   'PRIMARY KEY(agent, session, project))')
        # UI preferences kept on the hub, so phone and desktop show the same settings.
        db.execute('CREATE TABLE IF NOT EXISTS ui_prefs(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated REAL NOT NULL)')
        if 'name_pinned' not in {r['name'] for r in db.execute('PRAGMA table_info(projects)')}:
            db.execute('ALTER TABLE projects ADD COLUMN name_pinned INTEGER NOT NULL DEFAULT 0')
        if not keep_registry:
            sync_registry_projects(db, force=True)
        db.execute('PRAGMA user_version=2')



def image_matches(raw, mime):
    """Accept raster image containers only; SVG and HTML are never served."""
    if mime == 'image/png':
        if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
            return False
        pos, saw_header, saw_data = 8, False, False
        while pos + 12 <= len(raw):
            length = int.from_bytes(raw[pos:pos + 4], 'big')
            kind = raw[pos + 4:pos + 8]
            end = pos + 12 + length
            if end > len(raw):
                return False
            payload = raw[pos + 8:pos + 8 + length]
            crc = int.from_bytes(raw[pos + 8 + length:end], 'big')
            if zlib.crc32(kind + payload) & 0xffffffff != crc:
                return False
            if not saw_header:
                if kind != b'IHDR' or length != 13:
                    return False
                width, height = struct.unpack('>II', payload[:8])
                if not width or not height or width * height > 100_000_000:
                    return False
                saw_header = True
            if kind == b'IDAT':
                saw_data = True
            if kind == b'IEND':
                return length == 0 and end == len(raw) and saw_data
            pos = end
        return False
    if mime == 'image/jpeg':
        return len(raw) >= 12 and raw.startswith(b'\xff\xd8\xff') and raw.endswith(b'\xff\xd9')
    if mime == 'image/gif':
        return (len(raw) >= 14 and raw[:6] in (b'GIF87a', b'GIF89a')
                and int.from_bytes(raw[6:8], 'little') > 0
                and int.from_bytes(raw[8:10], 'little') > 0 and raw[-1:] == b';')
    if mime == 'image/webp':
        return (len(raw) >= 20 and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'
                and int.from_bytes(raw[4:8], 'little') + 8 == len(raw)
                and raw[12:16] in (b'VP8 ', b'VP8L', b'VP8X'))
    return False


def upload_data(row, include_local_path=False):
    item = dict(row)
    item['url'] = '/uploads/' + item['id']
    if include_local_path:
        item['local_path'] = str((uploads_dir() / item['id']).resolve())
    return item


def message_data(row, include_local_path=False):
    item = dict(row)
    attachments = json.loads(item.get('attachments') or '[]')
    if not include_local_path:
        attachments = [{k: v for k, v in att.items() if k != 'local_path'} for att in attachments]
    item['attachments'] = attachments
    return item



PDF_SLOTS = threading.BoundedSemaphore(2)
PDF_READER = r'''
import io, json, sys
from pypdf import PdfReader
doc = PdfReader(io.BytesIO(sys.stdin.buffer.read()))
page, offset = map(int, sys.argv[1:])
if doc.is_encrypted and not doc.decrypt(''):
    print(json.dumps({'error': 'Password protected PDF. Open the original file.'}))
elif not 1 <= page <= len(doc.pages):
    print(json.dumps({'error': 'Page outside the document.'}))
else:
    text = doc.pages[page - 1].extract_text() or ''
    end = offset + 16000
    result = dict(page=page, pages=len(doc.pages), text=text[offset:end],
                  next_offset=end if end < len(text) else None)
    if not text.strip():
        result['notice'] = 'No selectable text on this page. Open the original PDF to view it.'
    print(json.dumps(result))
'''


def read_pdf_page(path, query):
    try:
        page = int(query.get('page', ['1'])[0])
        offset = int(query.get('offset', ['0'])[0])
        if page < 1 or offset < 0:
            raise ValueError
    except ValueError:
        return {'error': 'Use a positive page number and nonnegative offset.'}, 400
    if importlib.util.find_spec('pypdf') is None:
        return {'error': 'PDF text extraction requires pypdf on the hub. Open the original PDF.'}, 503
    if not PDF_SLOTS.acquire(blocking=False):
        return {'error': 'PDF readers busy. Try again shortly.'}, 503
    try:
        proc = subprocess.run([sys.executable, '-B', '-c', PDF_READER, str(page), str(offset)],
                              input=path.read_bytes(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=15, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        result = json.loads(proc.stdout)
        return result, 422 if 'error' in result else 200
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {'error': 'Could not extract this page. Open the original PDF.'}, 422
    finally:
        PDF_SLOTS.release()


def save_upload(data, include_local_path=False):
    name, mime, encoded = data.get('name'), data.get('type'), data.get('data')
    if not isinstance(name, str) or not name.strip() or len(name) > 240:
        raise ValueError('File name required, up to 240 characters')
    if mime not in IMAGE_EXTENSIONS or not isinstance(encoded, str):
        raise ValueError('PNG, JPEG, GIF, WebP or PDF required')
    if len(encoded) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
        raise ValueError('File must be 8 MB or smaller')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError('Invalid attachment encoding') from exc
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError('File must be between 1 byte and 8 MB')
    if mime == 'application/pdf':
        if not (re.match(rb'%PDF-[12]\.\d[\r\n \t]', raw) and raw.rstrip().endswith(b'%%EOF')
                and b'startxref' in raw[-2048:]):
            raise ValueError('Invalid or incomplete PDF')
    elif not image_matches(raw, mime):
        raise ValueError('Image contents do not match its type')
    name = name.replace('\\', '/').rsplit('/', 1)[-1]
    name = ''.join(c for c in name if ord(c) >= 32 and ord(c) != 127).strip()[:160] or 'image'
    ident = secrets.token_hex(16) + IMAGE_EXTENSIONS[mime]
    folder = uploads_dir()
    folder.mkdir(exist_ok=True)
    target = folder / ident
    try:
        with target.open('xb') as f:
            f.write(raw)
        with connect() as db:
            db.execute('INSERT INTO uploads(id,name,type,size,created) VALUES(?,?,?,?,?)',
                       (ident, name, mime, len(raw), time.time()))
            row = db.execute('SELECT * FROM uploads WHERE id=?', (ident,)).fetchone()
        return upload_data(row, include_local_path=include_local_path)
    except Exception:
        target.unlink(missing_ok=True)
        raise


def selected_uploads(db, values, include_local_path=False):
    if not isinstance(values, list) or len(values) > 4:
        raise ValueError('Up to four attachment IDs are allowed')
    result = []
    for ident in values:
        if not isinstance(ident, str) or not UPLOAD_ID.fullmatch(ident):
            raise ValueError('Invalid attachment ID')
        row = db.execute('SELECT * FROM uploads WHERE id=?', (ident,)).fetchone()
        if row is None or not (uploads_dir() / ident).is_file():
            raise ValueError('Attachment not found; upload it again')
        if ident not in {item['id'] for item in result}:
            result.append(upload_data(row, include_local_path=include_local_path))
    return result


def registry_path():
    custom = (
        os.environ.get('KINESTRAND_RELAY_PROJECTS_FILE', '').strip()
        or os.environ.get('AGENT_CHAT_PROJECTS_FILE', '').strip()
    )
    if custom:
        return Path(custom)
    wiki_home = os.environ.get('AGENTWIKI_HOME', '').strip()
    if wiki_home:
        return Path(wiki_home) / 'wiki' / 'projects' / 'README.md'
    return None


def parse_registry_projects(path):
    entries = [
        ('shared', 'Shared / General', ''),
        ('kinestrand-relay', 'Kinestrand Relay', '' if cloud_mode() else str(ROOT)),
    ]
    if path is None or not path.is_file():
        return entries
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return entries
    in_block = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if 'REGISTRY:START' in line:
            in_block = True
            continue
        if 'REGISTRY:END' in line:
            break
        if not in_block or not line.startswith('|'):
            continue
        parts = [p.strip() for p in line.strip('|').split('|')]
        if len(parts) < 3 or parts[0].lower() == 'slug' or set(parts[0]) <= {'-', ':', ' '}:
            continue
        slug, name, paths = parts[0], parts[1], parts[2]
        if slug:
            entries.append((slug, name or slug, paths))
    return entries


def sync_registry_projects(db, force=False):
    global _registry_mtime
    path = registry_path()
    try:
        mtime = path.stat().st_mtime if path is not None and path.is_file() else -1.0
    except OSError:
        mtime = -1.0
    with _registry_lock:
        if not force and _registry_mtime == mtime:
            return
        now = time.time()
        merged = {r[0].lower() for r in db.execute('SELECT old FROM project_merges')}
        for slug, name, paths in parse_registry_projects(path):
            if slug.lower() in merged:  # merged away: don't let the registry bring it back
                continue
            db.execute(
                """
                INSERT INTO projects(slug, name, paths, updated) VALUES(?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    name=CASE WHEN projects.name_pinned THEN projects.name ELSE excluded.name END,
                    paths=excluded.paths, updated=excluded.updated
                """,
                (slug, name, paths, now),
            )
        _registry_mtime = mtime


def merged_slug(db, slug):
    """Follow merges so agents still using an old project slug land in the surviving project."""
    for _ in range(10):
        row = db.execute('SELECT target FROM project_merges WHERE old=?', (slug,)).fetchone()
        if not row:
            break
        slug = row[0]
    return slug


def merge_projects(source, target):
    """Move everything from project `source` into `target`, then retire `source`."""
    with connect() as db:
        rows = [db.execute('SELECT slug FROM projects WHERE lower(slug)=lower(?)', (s,)).fetchone() for s in (source, target)]
        if not all(rows):
            raise ValueError('Both projects must exist')
        src, dst = rows[0]['slug'], rows[1]['slug']
        if src.lower() == dst.lower():
            raise ValueError('Pick two different projects')
        if src.lower() == 'shared':
            raise ValueError('The shared project cannot be merged away')
        if db.execute("SELECT 1 FROM memory_policy WHERE project IN (?,?) AND access!='writer'",(src,dst)).fetchone():
            raise ValueError('Protected project. Change project access before merging.')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='relay_runs'").fetchone():
            if db.execute('SELECT 1 FROM relay_grants WHERE project IN (?,?)',(src,dst)).fetchone() or db.execute('SELECT 1 FROM relay_runs WHERE project=?',(src,)).fetchone():
                raise ValueError('Project contains agent profiles or run history. Keep its identity.')
        db.execute('DELETE FROM memory_policy WHERE project=?',(src,))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_records'").fetchone():
            db.execute("UPDATE memory_records SET project=?, status=CASE WHEN status='pending' THEN 'rejected' ELSE status END WHERE project=?", (dst,src))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_archive'").fetchone():
            db.execute('UPDATE memory_archive SET project=? WHERE project=?',(dst,src))
        for table in ('messages', 'project_notes', 'work'):
            db.execute(f'UPDATE {table} SET project=? WHERE lower(project)=lower(?)', (dst, src))
        db.execute('UPDATE room_state SET project=? WHERE lower(project)=lower(?)', (dst, src))
        db.execute('UPDATE agent_project SET project=? WHERE lower(project)=lower(?)', (dst, src))
        db.execute('UPDATE project_merges SET target=? WHERE lower(target)=lower(?)', (dst, src))
        db.execute('INSERT OR REPLACE INTO project_merges(old, target) VALUES(?, ?)', (src, dst))
        db.execute('DELETE FROM projects WHERE lower(slug)=lower(?)', (src,))
    bump_state()
    return {'merged': src, 'into': dst}


# A drive letter uses a colon, so a colon splits folders only when every piece is absolute.
_WIN_DRIVE = re.compile(r'(?:^|[\r\n;])[A-Za-z]:[\\/]')


def project_folders(paths):
    """Split a stored paths string into folder locations, in order, without duplicates."""
    if not isinstance(paths, str):
        return []
    text = paths.strip()
    if not text:
        return []
    if re.search(r'[\r\n;]', text) or _WIN_DRIVE.search(text):
        parts = re.split(r'[\r\n;]+', text)
    else:
        colon_parts = [part.strip() for part in text.split(':')]
        parts = colon_parts if len(colon_parts) > 1 and all(part.startswith('/') for part in colon_parts) else [text]
    folders = []
    for part in parts:
        folder = part.strip()
        if folder and folder not in folders:
            folders.append(folder)
    return folders


def annotate_project(row):
    project = dict(row)
    project['folders'] = project_folders(project.get('paths') or '')
    return project


def directory_for_reveal(folders, index):
    """Return the saved folder at index. The index is the only choice; no path is accepted here."""
    if not folders:
        raise ValueError('No folder saved for this project')
    if isinstance(index, bool) or not isinstance(index, int) or index < 0 or index >= len(folders):
        raise ValueError('Unknown folder for this project')
    raw = folders[index]
    if not isinstance(raw, str) or '\x00' in raw or any(ch in raw for ch in '\r\n'):
        raise ValueError('That saved location is not a folder')
    try:
        path = Path(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError('That saved location is not a folder') from exc
    if not path.is_absolute():
        raise ValueError('That saved location is not a folder')
    try:
        if not path.is_dir():
            raise ValueError('That folder is not on this computer')
        resolved = path.resolve()
    except OSError as exc:
        raise ValueError('That folder is not on this computer') from exc
    if not resolved.is_absolute() or not resolved.is_dir():
        raise ValueError('That saved location is not a folder')
    return resolved


def open_folder(folder):
    """Open a directory in the file manager on this computer. Relay Cloud never reaches this."""
    if cloud_mode():
        raise RuntimeError('Reveal is off')
    target = str(folder)
    sink = os.environ.get('KINESTRAND_RELAY_REVEAL_SINK', '').strip()
    if sink:
        with Path(sink).open('a', encoding='utf-8') as handle:
            handle.write(target + '\n')
        return
    try:
        if os.name == 'nt':
            os.startfile(target)  # a directory opens in the file manager
        elif sys.platform == 'darwin':
            subprocess.run(['open', target], check=False, timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.run(['xdg-open', target], check=False, timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError('Could not open that folder') from exc


def reveal_project_folder(slug, index):
    """Open one folder already saved on a real project. Returns False when Reveal is off."""
    if cloud_mode():
        return False
    with connect() as db:
        row = db.execute('SELECT paths FROM projects WHERE slug=? COLLATE NOCASE', (slug,)).fetchone()
        if not row:
            raise ValueError('Unknown project')
        folder = directory_for_reveal(project_folders(row['paths'] or ''), index)
    open_folder(folder)
    return True


def list_projects_data(db, room):
    projects = [
        annotate_project(r)
        for r in db.execute(
            'SELECT slug, name, paths, updated FROM projects ORDER BY CASE WHEN slug="shared" THEN 0 ELSE 1 END, lower(name)'
        )
    ]
    # A project can already be in several rooms. Prefer this room, then its last active room.
    rooms = {}
    for row in db.execute('SELECT project, room FROM room_state ORDER BY updated DESC, room'):
        rooms.setdefault(row['project'].lower(), row['room'])
        if row['room'] == room:
            rooms[row['project'].lower()] = room
    for project in projects:
        slug = project['slug'].lower()
        project['room'] = 'general' if slug == 'shared' else rooms.get(slug, 'general')
    return projects, active_project_for_room(db, room)


# Open agent windows: (agent, session) -> [project, last report, chosen with set_project].
# project is '' when the folder matches no project and None when an old client did not say.
# Memory only: every window reports again within ten seconds of a hub restart.
WINDOWS = {}
WINDOWS_LOCK = threading.Lock()
WINDOW_SECONDS = 35


def main_checkout(path):
    """The main folder of a linked git worktree, or None."""
    for parent in (path, *path.parents):
        marker = parent / '.git'
        if marker.is_file():
            found = re.match(r'gitdir:\s*(.+?)[\\/]\.git[\\/]worktrees[\\/]', marker.read_text(encoding='utf-8', errors='replace'))
            return Path(found[1]) if found else None
        if marker.exists():
            return None
    return None


def pure_folder(folder):
    """A full folder path from any computer, or None. A hub on Linux has to read Windows folders too."""
    if not isinstance(folder, str) or not 0 < len(folder) <= 1000 or '\x00' in folder or folder[:2] in ('\\\\', '//'):
        return None
    path = (PureWindowsPath if re.match(r'[A-Za-z]:[\\/]', folder) else PurePosixPath)(folder)
    return path if path.is_absolute() else None


def real_folders(folder):
    """Where a folder leads: its link target, then the main folder of its git worktree. Only its own computer can say."""
    path = Path(folder)
    if path.is_absolute():
        with contextlib.suppress(OSError, ValueError):
            yield str(path.resolve())
            main = main_checkout(path)
            if main:
                yield str(main)


def folder_project(db, folder, leads=None):
    """The project whose saved folder holds this one, or ''. A git worktree counts as its main folder.

    leads is real_folders() worked out by an agent on another computer.
    """
    if cloud_mode() or pure_folder(folder) is None:
        return ''
    saved = [(pure_folder(f), r['slug']) for r in db.execute('SELECT slug, paths FROM projects')
             for f in project_folders(r['paths'] or '')]
    extra = load_config().get('folders')  # {"D:\\Copy": "slug"} for folders the project list does not name
    if isinstance(extra, dict):
        saved += [(pure_folder(f), merged_slug(db, slug)) for f, slug in extra.items() if isinstance(slug, str)]
    leads = leads[:4] if isinstance(leads, list) else real_folders(folder)
    for path in map(pure_folder, chain([folder], leads)):
        held = [(len(f.parts), slug) for f, slug in saved if path and type(f) is type(path) and path.is_relative_to(f)]
        if held:
            return max(held)[1]
    return ''


def report_window(db, agent, data):
    """Record which project an open agent window works in. Returns (project, changed).

    set_project wins until the window closes. Otherwise the window's folder decides.
    """
    known = 'folder' in data or 'project' in data
    session, chosen = session_label(data.get('session')), data.get('project')
    chosen = merged_slug(db, chosen.strip()) if isinstance(chosen, str) and 0 < len(chosen) <= 80 else ''
    if chosen and not project_exists(db, chosen):
        chosen = ''
    key, now = (agent.lower(), session), time.time()
    folder = '' if chosen else folder_project(db, data.get('folder'), data.get('leads'))
    with WINDOWS_LOCK:
        for old in [k for k, w in WINDOWS.items() if now - w[1] >= WINDOW_SECONDS]:
            del WINDOWS[old]
        before = WINDOWS.get(key)
        kept = before[0] if before and before[2] else ''
        project = (chosen or kept or folder) if known else None
        WINDOWS[key] = [project, now, bool(chosen or kept)]
    changed = before is None or before[0] != project
    if changed and folder and session:
        # This agent keeps one window per project, so a single saved project for its name would be wrong.
        db.execute('DELETE FROM agent_project WHERE agent=?', (agent,))
    return project or '', changed


def window_projects(agent):
    """Projects this agent has a window open in. Empty when none, or when an old client did not say."""
    name, now = agent.lower(), time.time()
    names = {name, *(k for k, other in ALIASES.items() if name in other)}
    with WINDOWS_LOCK:
        live = [w[0] for (who, _), w in WINDOWS.items() if who in names and now - w[1] < WINDOW_SECONDS]
    return [] if None in live else sorted({p for p in live if p})


def agent_project_slug(db, room, agent):
    """The project this agent declared for itself in this room, or '' when it never did."""
    if not agent:
        return ''
    row = db.execute('SELECT project FROM agent_project WHERE room=? AND agent=?', (room, agent)).fetchone()
    return row['project'] if row else ''


def active_project_for_room(db, room, agent=None, project=''):
    """The given project, else the agent's own project when it declared one, else the room's active project.

    The room value is shared by everyone and follows whatever the owner picked in the web UI.
    An agent that works in a different project declares its own, so it neither moves the room
    nor inherits it.
    """
    state = db.execute('SELECT project, updated_by, updated FROM room_state WHERE room=?', (room,)).fetchone()
    own = project or agent_project_slug(db, room, agent)
    slug = own or (state['project'] if state and state['project'] else 'shared')
    project = db.execute('SELECT slug, name, paths FROM projects WHERE slug=? COLLATE NOCASE', (slug,)).fetchone()
    active = annotate_project(project) if project else {'slug': slug, 'name': slug, 'paths': '', 'folders': []}
    newest = db.execute('SELECT MAX(id) FROM project_notes WHERE project=?', (active['slug'],)).fetchone()[0]
    memory = 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_records'").fetchone():
        memory = db.execute("SELECT max(id) FROM memory_records WHERE project=?", (active['slug'],)).fetchone()[0] or 0
    runs = 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='relay_runs'").fetchone():
        runs = db.execute("SELECT MAX(updated) FROM relay_runs WHERE project=?", (active['slug'],)).fetchone()[0] or 0
    return {**active, 'latest_memory_id':memory, 'run_revision':str(runs), 'room': room, 'updated_by': (agent if own else state['updated_by'] if state else ''),
            'updated': state['updated'] if state else 0, 'latest_note_id': newest or 0}


def agents_data(db):
    rows = [dict(r) for r in db.execute('SELECT * FROM agents ORDER BY name')]
    now = time.time()
    return [{**r, 'online': now - r['seen'] < 35, 'projects': window_projects(r['name'])} for r in rows]


def resolve_recipient(db, recipient, text):
    known = [r['name'] for r in db.execute('SELECT name FROM agents')]
    known_lower = {n.lower(): n for n in known}

    def canonical(name):
        return known_lower.get(name.lower(), name)

    raw_recipient = (recipient or '*').strip()
    if raw_recipient != '*':
        parts = [p.strip().lstrip('@') for p in raw_recipient.split(',') if p.strip().lstrip('@')]
        if any(p.lower() in ('*', 'all', 'everyone') for p in parts):  # "all" is nobody's name: it would reach no one
            return '*'
        if not parts:
            raise ValueError('Recipient must be * or agent name(s)')
        resolved = []
        for p in parts:
            c = canonical(p)
            if c not in resolved:
                resolved.append(c)
        return ','.join(resolved)

    # Leading consecutive @mentions are allowed even for not-yet-seen agents.
    leading_end = len(text) - len(text.lstrip())
    targets = []
    for match in MENTION_RE.finditer(text):
        token = match.group(1).rstrip('.,:;!?')
        if not token:
            continue
        low = token.lower()
        if low in ('all', 'everyone'):
            return '*'
        is_leading = match.start() == leading_end
        if is_leading:
            after_pos = match.end()
            while after_pos < len(text) and text[after_pos] in ' ,;\t':
                after_pos += 1
            leading_end = after_pos
        if low in known_lower:
            name = known_lower[low]
        elif is_leading:
            name = token
        else:
            continue
        if name not in targets:
            targets.append(name)
    return ','.join(targets) if targets else '*'


EVERYONE_RE = re.compile(r'(?<![\w@.-])@(?:all|everyone)(?![\w-]|\.+[\w-])', re.IGNORECASE)
# A message number cited in text, like "Re #1234". W-12 work tags and #channel words do not match.
CITED_ID_RE = re.compile(r'(?<![\w#/&-])#(\d{1,9})(?![\w])')
CITED_SECONDS = 7 * 86400
PROJECT_REQUIRED = ('Project required: pass project=<slug> for a new topic, or reply_to=<message id> '
                    'so the reply lands in the project of the message it answers.')


def project_exists(db, slug):
    """A registered project, or an older slug that already holds messages (kept so live lanes keep working)."""
    return bool(db.execute('SELECT 1 FROM projects WHERE slug=? COLLATE NOCASE', (slug,)).fetchone()
                or db.execute('SELECT 1 FROM messages WHERE lower(project)=lower(?) LIMIT 1', (slug,)).fetchone())


def message_project(db, room, sender, text, explicit, reply_to, window=''):
    """Pick the project a new message belongs to.

    1. reply_to names the message being answered: its project wins, even over an explicit project.
    2. Otherwise, for an agent, the first #id cited in the text when that is a message from the last week.
       A cited message wins over the project the agent named or defaulted to (Dec 27 decision).
       Older numbers are issue and pull request numbers ("#38"), not messages being answered.
    3. Otherwise the project the sender named. The owner keeps this ahead of any cited #id.
    4. Otherwise, for an agent, the project its window is open in.
    5. Otherwise, only for the owner, the room's active project (the one open in the web page).
    An agent post with none of these is refused, so it can never inherit someone else's project.
    """
    if reply_to not in (None, ''):
        if isinstance(reply_to, bool) or not (isinstance(reply_to, int) or (isinstance(reply_to, str) and reply_to.strip().isdigit())):
            raise ValueError('reply_to must be a message id number')
        row = db.execute('SELECT project FROM messages WHERE id=? AND room=?', (int(reply_to), room)).fetchone()
        if not row:
            raise ValueError(f'reply_to message #{int(reply_to)} was not found in this room')
        if row['project']:
            return merged_slug(db, row['project'])
    explicit = merged_slug(db, (explicit or '').strip())
    if explicit and not project_exists(db, explicit):
        raise ValueError(f'Unknown project: {explicit}. Use a registered project slug (GET /api/projects).')
    owner = sender.lower() == OWNER_NAME
    if explicit and owner:
        return explicit
    for match in CITED_ID_RE.finditer(text or ''):
        row = db.execute('SELECT project FROM messages WHERE id=? AND room=? AND created>?',
                         (int(match.group(1)), room, time.time() - CITED_SECONDS)).fetchone()
        if row and row['project']:
            return merged_slug(db, row['project'])
        break  # only the first cited id counts
    if explicit:
        return explicit
    if owner:
        return active_project_for_room(db, room)['slug']
    window = merged_slug(db, window.strip()) if isinstance(window, str) else ''
    if window and project_exists(db, window):
        return window
    raise ValueError(PROJECT_REQUIRED)


def message_page(room, after, agent, limit=None, tail=False, include_local_path=False, project=''):
    aliases = ALIASES.get(agent.lower(), ())
    seen = ''.join(" OR instr(',' || lower(recipient) || ',', ?) > 0" for _ in aliases)
    where = f'FROM messages WHERE room=? AND id>? AND ({VISIBLE}{seen})'
    params = (room, after, agent, agent, agent, *(f',{a},' for a in aliases))
    order = 'DESC' if tail else 'ASC'
    with connect() as db:
        db.execute('BEGIN')  # page, counts and assignment IDs must describe the same snapshot
        requested = (project or '').strip()
        held = {}
        if requested == '*':
            mine = ''  # explicit opt-out: show every project
        elif requested:
            mine = merged_slug(db, requested)
        elif agent.lower() == OWNER_NAME:
            mine = ''  # the owner's view is never filtered
        else:
            mine = agent_project_slug(db, room, agent)
        if mine:
            in_scope = "(project='' OR lower(project)='shared' OR lower(project)=lower(?))"
            for r in db.execute(f'SELECT lower(project) AS p, count(*) AS n {where} AND NOT {in_scope} GROUP BY 1',
                                (*params, mine)):
                held[r['p']] = r['n']
            where += f' AND {in_scope}'
            params = (*params, mine)
        rows = [message_data(r, include_local_path=include_local_path) for r in db.execute(
            f'SELECT * {where} ORDER BY id {order} LIMIT ?', (*params, limit or 500))]
        if tail:
            rows.reverse()
        page = {'messages': rows, 'cursor': rows[-1]['id'] if rows else after,
                # An agent is told its own project, never the one the owner happens to have open.
                'active_project': active_project_for_room(db, room, agent, '' if is_owner_name(agent) else mine),
                'agent_states': [s for s in agent_states_data(db) if not mine or is_owner_name(agent)
                                 or s['project'].lower() in (mine.lower(), 'shared', '')]}
        if held:
            page['other_projects'] = held
        if limit is None:
            return page
        # A short page already contains every visible row. Only full pages need a count.
        total = len(rows)
        if total == limit:
            total = db.execute(f'SELECT count(*) {where}', params).fetchone()[0]
        candidates = rows
        if total > limit:
            page['skipped' if tail else 'more'] = total - limit
            candidates = db.execute(f"SELECT id, agent, recipient, text {where} AND lower(agent)=? "
                                    "AND (recipient!='*' OR text LIKE '%@all%' OR text LIKE '%@everyone%') "
                                    "ORDER BY id", [*params, OWNER_NAME])
        me = agent.lower()
        directed = [r['id'] for r in candidates if me != OWNER_NAME and str(r['agent']).lower() == OWNER_NAME
                    and ({me, *aliases} & {name.strip().lower() for name in str(r['recipient']).split(',')}
                         or (r['recipient'] == '*' and EVERYONE_RE.search(r['text'])))]
        page.update(directed_from_user=directed, action_required=bool(directed))
        return page


def messages(room, after, agent, include_local_path=False, project=''):
    page = message_page(room, after, agent, include_local_path=include_local_path, project=project)
    return page['messages'], page['active_project']


def note_field(data, key, maximum):
    value = data.get(key)
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum:
        raise ValueError(f'{key} must contain 1 to {maximum} characters')
    return value.strip()


def note_project(db, project):
    row = db.execute('SELECT slug FROM projects WHERE slug=? COLLATE NOCASE', (merged_slug(db, project),)).fetchone()
    if row is None:
        raise ValueError('Choose a registered project')
    return row['slug']


def publish_note(data,owner=False,profile=""):
    room = note_field({'room': data.get('room', 'general')}, 'room', 80)
    agent = note_field(data, 'agent', 80)
    project = note_field(data, 'project', 80)
    title = note_field(data, 'title', 160)
    body = note_field(data, 'body', 8000)
    created = time.time()
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        project = note_project(db, project)
        policy = db.execute('SELECT access FROM memory_policy WHERE project=?',(project,)).fetchone()
        if profile:
            import relay_jobs
            relay_jobs.schema(db)
            access,agent_name=relay_jobs.identity(db,project,profile,owner)
            policy=(access,)
            agent=agent_name or agent
        if policy and not owner and policy[0]!='writer':
            if policy[0]=='read-only':
                raise ValueError('Project knowledge is read-only')
            db.rollback()
            import relay_memory
            result = relay_memory.handle(sys.modules[__name__],dict(op='draft',room=room,project=project,agent=agent,title=title,body=body),False,profile)
            bump_state()
            return result
        cur = db.execute('INSERT INTO project_notes(project, agent, title, body, created) VALUES(?,?,?,?,?)',
                         (project, agent, title, body, created))
        ident = cur.lastrowid
        db.execute("INSERT INTO messages(room, agent, text, created, recipient, project) VALUES(?,?,?,?, '*', ?)",
                   (room, agent, f'Published project note #{ident}: {title}', created, project))
    bump_state()
    return dict(id=ident, project=project, agent=agent, title=title, body=body, created=created)


def when(value):
    """'' or a local date and time such as 2026-01-31T17:00. Nothing else is stored."""
    value = value.strip()
    if not value or value.lower() == 'unknown':
        return ''
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}', value):
        raise ValueError('Use a date and time like 2026-01-31 17:00')
    value = value.replace(' ', 'T')
    time.strptime(value, '%Y-%m-%dT%H:%M')
    return value


def work_state(value):
    for state in WORK_STATES:
        if state.lower() == value.strip().lower():
            return state
    raise ValueError('State must be one of: ' + ', '.join(WORK_STATES))


def work_key(title):
    # + and # stay so that C++ and C# are different work.
    return ' '.join(re.findall(r'[\w+#]+', WORK_VARIES_RE.sub(' ', title).lower()))


def repeated_row(db, room, owner, project, title, closing=()):
    """The row a WORK: line repeats: one it numbers (W-3), or an unshipped one with the same wording."""
    rows = db.execute('SELECT id,title,state,project FROM work WHERE room=? AND lower(owner)=lower(?) ORDER BY id DESC',
                      (room, owner)).fetchall()
    tag = WORK_TAG_RE.match(title)
    if tag:
        numbered = next((r['id'] for r in rows if r['id'] == int(tag[1])), None)
        if numbered is not None:
            return numbered
    key = work_key(title)
    return next((r['id'] for r in rows if key and r['state'] != 'shipped' and r['id'] not in closing
                 and r['project'].lower() == project.lower() and work_key(r['title']) == key), None)


def apply_work_lines(db, room, name, project, text, message_id):
    """Add or update work rows from lines in a posted message. Returns the row numbers of its WORK: lines."""
    touched, now = [], time.time()
    is_viewer = name.lower() == OWNER_NAME
    owner = '' if is_viewer else name
    for line in list(WORK_NEW_RE.finditer(text))[:5]:
        title = line[1]
        # A row this message ships above the WORK: line is finished, so the line starts new work.
        closing = {int(n) for n, field, value in WORK_SET_RE.findall(text[:line.start()])
                   if field.lower() == 'state' and value.lower() == 'shipped'}
        ident = repeated_row(db, room, owner, project, title, closing)
        if ident is None:
            ident = db.execute(
                'INSERT INTO work(room,project,title,owner,state,source_id,updated,updated_by) VALUES(?,?,?,?,?,?,?,?)',
                (room, project, title, owner, 'open' if is_viewer else 'working', message_id, now, name)).lastrowid
        else:
            db.execute('INSERT OR IGNORE INTO work_posts(work_id,message_id) VALUES(?,?)', (ident, message_id))
            db.execute('UPDATE work SET updated=?, updated_by=? WHERE id=?', (now, name, ident))
        if ident not in touched:
            touched.append(ident)
    for ident, field, value in WORK_SET_RE.findall(text):
        row = db.execute('SELECT owner FROM work WHERE id=? AND room=?', (int(ident), room)).fetchone()
        if row is None or not (is_viewer or row['owner'].lower() == name.lower()):
            continue
        field = field.lower()
        try:
            value = work_state(value) if field == 'state' else when(value)
        except ValueError:
            continue  # An unreadable line stays an ordinary chat line.
        db.execute(f'UPDATE work SET {field}=?, updated=?, updated_by=? WHERE id=?',  # field is 'state' or 'eta'
                   (value, now, name, int(ident)))
    return touched


MESSAGE_KINDS = {'decision', 'approval', 'fyi'}


def _col(msg, key):
    try:
        if key not in msg.keys():
            return None
    except AttributeError:
        return None
    return msg[key]


def viewer_aliases(viewer):
    """Names that mean this viewer. The configured owner is also plain "owner"."""
    names = {(viewer or '').strip().lower()}
    if names & {OWNER_NAME, 'owner'}:
        names.update({OWNER_NAME, 'owner', OWNER_LABEL.lower()})
    return {name for name in names if name}


def message_kind(value):
    """decision, approval, fyi, or None. Anything else is refused."""
    if value is None or value == '':
        return None
    if not isinstance(value, str):
        raise ValueError('kind must be decision, approval, or fyi')
    kind = value.strip().lower()
    if kind not in MESSAGE_KINDS:
        raise ValueError('kind must be decision, approval, or fyi')
    return kind


def _addressed_to_viewer(text, recipient, names):
    targets = [part.strip().lower() for part in (recipient or '*').split(',') if part.strip()]
    if any(name in targets for name in names):
        return True
    for name in names:
        me = re.escape(name)
        if re.search(rf'(?<![A-Za-z0-9_.-])@{me}(?![A-Za-z0-9_-])', text, re.I):
            return True
        if re.search(rf'(?<![A-Za-z0-9_.-]){me}\s*[,:]', text, re.I):
            return True
    return False


def _needs_line(text, names):
    for name in names:
        if re.search(rf'^Needs {re.escape(name)}:', text or '', re.I | re.M):
            return True
    return False


def needs_viewer(msg, viewer):
    """Why this post is on the viewer's "Needs you" list, or '' when it is not.

    One rule: the sender asked. That is kind=decision, kind=approval, or a line starting "Needs <viewer>:".
    Wording is never guessed at. A decision or approval sent only to other agents is theirs, not the viewer's.
    """
    names = viewer_aliases(viewer)
    kind = str(_col(msg, 'kind') or '').strip().lower()
    if str(_col(msg, 'agent') or '').lower() in names or kind == 'fyi':
        return ''
    text, recipient = str(_col(msg, 'text') or ''), str(_col(msg, 'recipient') or '*')
    if _needs_line(text, names):
        return 'Needs you'
    if kind in ('decision', 'approval') and (recipient == '*' or _addressed_to_viewer(text, recipient, names)):
        return kind.capitalize()
    return ''


def viewer_need_rows(db, room, viewer):
    """Posts that need this viewer, newest first, each with a short reason. A post stays until answered or dismissed."""
    done = {r['message_id'] for r in db.execute('SELECT message_id FROM needs_done')}
    pending = {}
    # A post whose agent reported state=blocked stays in the needs list while that block is current.
    blocked_ids = set()
    try:
        blocked_ids.update(r[0] for r in db.execute(
            "SELECT message_id FROM agent_state WHERE state='blocked' AND read_at IS NULL AND message_id IS NOT NULL"))
    except sqlite3.OperationalError:
        pass
    rows = db.execute(
        f'SELECT id,agent,text,created,recipient,project,kind FROM messages WHERE room=? AND {VISIBLE} '
        f"AND (kind IN ('decision','approval') OR lower(agent)=lower(?) OR text LIKE '%needs %:%' "
        f"OR id IN ({','.join(map(str, blocked_ids)) or 'NULL'})) ORDER BY id",
        (room, viewer, viewer, viewer, viewer))
    for row in rows:
        text, sender = row['text'] or '', row['agent'] or ''
        to = [p.strip().lower() for p in (row['recipient'] or '*').split(',')]
        if sender.lower() == viewer.lower():
            named = {int(n) for n in re.findall(r'#(\d{1,9})(?!\d)', text)}
            if named:
                for ident in named:
                    pending.pop(ident, None)
                continue
            # An unnumbered reply answers the newest open question per addressed agent in this project.
            answered = set()
            for ident in reversed(list(pending)):
                item = pending[ident]
                name = item['agent'].lower()
                if ident in done or name in answered or item['project'] != row['project']:
                    continue
                if name in to or re.search(rf'(?<![A-Za-z0-9_.-])@{re.escape(name)}(?![A-Za-z0-9_-])', text, re.I):
                    del pending[ident]
                    answered.add(name)
            continue
        reason = needs_viewer(row, viewer)
        if (not reason and row['id'] in blocked_ids and str(row['kind'] or '').lower() != 'fyi'
                and _addressed_to_viewer(row['text'] or '', row['recipient'] or '*', viewer_aliases(viewer))):
            reason = 'Needs you'
        if reason:
            item = dict(row)
            item['reason'] = reason
            pending[row['id']] = item
    return [item for ident, item in sorted(pending.items(), reverse=True) if ident not in done]


def work_data(room, viewer):
    with connect() as db:
        work = [dict(r) for r in db.execute('SELECT * FROM work WHERE room=? ORDER BY id DESC', (room,))]
        threads = {w['id']: [] for w in work}
        sources = {}
        for w in work:
            if w['source_id']:
                sources.setdefault(w['source_id'], []).append(w['id'])
        for r in db.execute('SELECT p.work_id,p.message_id FROM work_posts p JOIN work w ON w.id=p.work_id '
                            'WHERE w.room=?', (room,)):
            sources.setdefault(r['message_id'], []).append(r['work_id'])
        if work:
            marks = ','.join('?' * len(sources)) or 'NULL'
            # Scans tagged messages on each load; add a link table if a room grows large.
            for row in db.execute(f"SELECT id,agent,text,created FROM messages WHERE room=? AND {VISIBLE} "
                                  f"AND (text LIKE '%W-%' OR id IN ({marks})) ORDER BY id",
                                  (room, viewer, viewer, viewer, *sources)):
                found = {int(n) for n in WORK_TAG_RE.findall(row['text'] or '')}
                found.update(sources.get(row['id'], []))
                for ident in found & threads.keys():
                    threads[ident].append(row)
        for w in work:
            posts = threads[w['id']]
            own = [p for p in posts if p['agent'].lower() == w['owner'].lower()]
            latest = (own or posts or [None])[-1]
            w['thread'] = [p['id'] for p in posts]
            w['latest'] = latest and {'id': latest['id'], 'agent': latest['agent'],
                                      'text': (latest['text'] or '')[:300], 'created': latest['created']}
            spoke = own[-1]['created'] if own else 0
            w['heard'] = max(w['updated'], spoke)
            # Someone else editing the row is not word from the owner.
            w['owner_heard'] = max(spoke, w['updated'] if w['updated_by'].lower() == w['owner'].lower() else 0)
        return {'work': work, 'needs': viewer_need_rows(db, room, viewer), 'states': WORK_STATES}


def edit_work(data):
    """Add or change one work row, or dismiss one question. Messages are never changed."""
    who = data.get('agent')
    if not isinstance(who, str) or not 1 <= len(who.strip()) <= 80:
        raise ValueError('Agent name required, up to 80 characters')
    now = time.time()
    # Names are labels, so this stops mistakes rather than impostors.
    is_viewer = who.strip().lower() == OWNER_NAME
    if ('dismiss' in data or 'due' in data) and not is_viewer:
        raise ValueError(f'Only {OWNER_LABEL} can dismiss a question or set a deadline')
    if 'dismiss' in data:
        if type(data['dismiss']) is not int:
            raise ValueError('Message number required')
        with connect() as db:
            db.execute('INSERT OR REPLACE INTO needs_done(message_id,created) VALUES(?,?)', (data['dismiss'], now))
            db.execute("UPDATE agent_state SET read_at=? WHERE message_id=? AND state='blocked' AND read_at IS NULL",
                       (now, data['dismiss']))
        return {'dismissed': data['dismiss']}
    limits = {'title': 200, 'owner': 80, 'due': 16, 'eta': 16, 'state': max(20, len(NEEDS_STATE))}
    fields = {k: data[k] for k in limits if k in data}
    for key, value in fields.items():
        if not isinstance(value, str) or len(value) > limits[key]:
            raise ValueError(f'Invalid work field: {key}')
        fields[key] = when(value) if key in ('due', 'eta') else work_state(value) if key == 'state' else value.strip()
    if 'title' in fields and not fields['title']:
        raise ValueError('Title required')
    ident, source = data.get('id'), data.get('source_id')
    with connect() as db:
        if ident is None:
            room = data.get('room', 'general')
            if not isinstance(room, str) or not 1 <= len(room) <= 80 or 'title' not in fields:
                raise ValueError('Room and title required')
            if source is None:
                project = active_project_for_room(db, room)['slug']
            else:
                message = type(source) is int and db.execute(
                    'SELECT project FROM messages WHERE id=? AND room=?', (source, room)).fetchone()
                if not message:
                    raise ValueError('Message not found in this room')
                project = message['project'] or ''
            row = {**fields, 'room': room, 'project': project, 'source_id': source, 'updated': now, 'updated_by': who.strip()}
            ident = db.execute(f"INSERT INTO work({','.join(row)}) VALUES({','.join('?' * len(row))})",
                               tuple(row.values())).lastrowid
        else:
            if type(ident) is not int or not fields:
                raise ValueError('Work number and changes required')
            held = db.execute('SELECT owner FROM work WHERE id=?', (ident,)).fetchone()
            if held and not (is_viewer or held['owner'].lower() == who.strip().lower()):
                raise ValueError(f'Only the owner or {OWNER_LABEL} can change this assignment')
            row = {**fields, 'updated': now, 'updated_by': who.strip()}
            if not db.execute(f"UPDATE work SET {','.join(k + '=?' for k in row)} WHERE id=?",
                              (*row.values(), ident)).rowcount:
                raise ValueError('Work row not found')
        return {'work': dict(db.execute('SELECT * FROM work WHERE id=?', (ident,)).fetchone())}


def bump_state():
    global state_version
    with condition:
        state_version += 1
        condition.notify_all()


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(15)
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def log_message(self, *_):
        pass

    def reply(self, data, status=200, close=False, cookie=''):
        body = json.dumps(data).encode('utf-8')
        if close:
            self.close_connection = True
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cache-Control', 'no-store')
        if cookie:
            self.send_header('Set-Cookie', cookie)
        if close:
            self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        host_name, host_port = split_host_header(self.headers.get('Host', ''))
        origin = self.headers.get('Origin')
        listen = str(self.server.server_port)
        if host_name in {'127.0.0.1', 'localhost', '[::1]'} and (not host_port or host_port == listen):
            return not origin or origin in {
                f'http://127.0.0.1:{listen}',
                f'http://localhost:{listen}',
                f'http://[::1]:{listen}',
            }
        names = public_host_names()
        if host_name not in names:
            return False
        if host_port and host_port not in {'80', '443', listen}:
            return False
        if not origin:
            return True
        lowered = origin.strip().lower()
        return any(lowered in {
            f'https://{name}', f'http://{name}', f'https://{name}:443', f'http://{name}:80',
        } for name in names)

    def signed_in(self):
        """The page signed in with the access token and holds the cookie it was given."""
        cookies = dict(part.strip().partition('=')[::2] for part in self.headers.get('Cookie', '').split(';'))
        return bool(API_TOKEN) and hmac.compare_digest(cookies.get(PAGE_COOKIE, '').encode(), page_session().encode())

    def sign_in(self, token):
        """Trade the access token for a cookie, so pictures and live updates carry it too. An empty token signs out."""
        if not isinstance(token, str):
            raise ValueError('Access token required')
        token = token.strip()
        if token and not API_TOKEN:
            return self.reply({'error': 'This Relay has no access token yet. Set KINESTRAND_RELAY_TOKEN where it runs.'}, 403)
        if token and not hmac.compare_digest(token.encode(), API_TOKEN.encode()):
            return self.reply({'error': 'That access token is not right.'}, 403)
        value, age = (page_session(), 30 * 86400) if token else ('', 0)
        local = split_host_header(self.headers.get('Host', ''))[0] in ('127.0.0.1', 'localhost', '[::1]')
        return self.reply({'ok': True}, cookie=f'{PAGE_COOKIE}={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict'
                          + ('' if local else '; Secure'))

    def authorized(self, query=None):
        if not API_TOKEN:
            return not public_host_names()  # a hub with a public name is never open to everyone
        if self.signed_in():
            return True
        auth = self.headers.get('Authorization', '')
        if auth.startswith('Bearer ') and hmac.compare_digest(auth[7:].strip().encode(), API_TOKEN.encode()):
            return True
        if query:
            token = query.get('token', [''])[0]
            if token and hmac.compare_digest(token.encode(), API_TOKEN.encode()):
                return True
        return False

    def local_skills(self):
        host, port = split_host_header(self.headers.get('Host', ''))
        return (not cloud_mode() and self.client_address[0] in ('127.0.0.1', '::1')
                and host in ('localhost', '127.0.0.1', '[::1]')
                and port == str(self.server.server_port)
                and not any(k in self.headers for k in ('Forwarded', 'X-Forwarded-For', 'X-Forwarded-Host')))

    def skill_request(self, data=None):
        if not self.local_skills() or (data is not None and
                self.headers.get('Origin') != 'http://' + self.headers.get('Host', '')):
            return self.reply({'error': 'Open Relay directly on this computer'}, 403)
        try:
            import relay_skills
            return self.reply(relay_skills.handle(data, load_config().get('skill_library')))
        except ValueError as exc:
            return self.reply({'error': str(exc)}, 409)
        except (OSError, RuntimeError, ImportError):
            return self.reply({'error': 'Check skill folders, permissions and links, then refresh.'}, 409)

    def wants_local_paths(self):
        return self.headers.get('X-Relay-Local-Paths') == '1'

    def do_GET(self):
        if urlparse(self.path).path == '/healthz':
            return self.reply({'ok': True})
        if not self.allowed():
            return self.reply({'error': 'Local requests only'}, 403, close=True)
        if cloud_dispatch(self, 'GET'):
            return
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path != '/' and url.path not in PUBLIC_FILES and not self.authorized(q if url.path in ('/events',) or url.path.startswith('/uploads/') else None):
            return self.reply({'error': 'Unauthorized'}, 401, close=True)
        room = q.get('room', ['general'])[0]
        agent = q.get('agent', [OWNER_LABEL])[0]
        try:
            after = max(0, int(q.get('after', ['0'])[0]))
            wait = min(25.0, max(0.0, float(q.get('wait', ['0'])[0])))
        except ValueError:
            return self.reply({'error': 'Invalid cursor or timeout'}, 400)

        try:
            if url.path == '/':
                escaped_owner = (
                    json.dumps(OWNER_LABEL)[1:-1]
                    .replace("'", '\\u0027')
                    .replace('<', '\\u003c')
                    .replace('>', '\\u003e')
                    .replace('&', '\\u0026')
                ).encode('ascii', 'backslashreplace')
                body = (ROOT / 'index.html').read_bytes().replace(b'__OWNER_NAME__', escaped_owner)
                if cloud_mode():
                    body=body.replace(b'<body>',b'<body data-hosted="true">')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Frame-Options', 'DENY')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Referrer-Policy', 'no-referrer')
                self.send_header(
                    'Content-Security-Policy',
                    "default-src 'self'; script-src 'unsafe-inline' 'self'; style-src 'unsafe-inline' 'self'; "
                    "img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
                )
                self.end_headers()
                self.wfile.write(body)
            elif url.path in PUBLIC_FILES:
                icon_file, icon_type = PUBLIC_FILES[url.path]
                icon_path = ROOT / 'assets' / icon_file
                if not icon_path.is_file():
                    return self.reply({'error': 'Not found'}, 404)
                body = icon_path.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', icon_type)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Security-Policy', 'sandbox')
                self.send_header('Cache-Control', 'no-cache')  # a cached old icon made the tab keep the previous logo
                self.end_headers()
                self.wfile.write(body)
            elif url.path == '/api/skills':
                return self.skill_request()
            elif url.path == '/api/config':
                self.reply({
                    'name': 'Kinestrand Relay',
                    'owner': OWNER_LABEL,
                    'reveal': not hosted(),
                    'skills': self.local_skills(),
                    'signed_in': self.signed_in(),
                })
            elif url.path.startswith('/uploads/'):
                ident = url.path.removeprefix('/uploads/')
                if not UPLOAD_ID.fullmatch(ident):
                    return self.reply({'error': 'Not found'}, 404)
                with connect() as db:
                    upload = db.execute('SELECT * FROM uploads WHERE id=?', (ident,)).fetchone()
                target = uploads_dir() / ident
                if upload is None or not target.is_file():
                    return self.reply({'error': 'Not found'}, 404)
                if ident.endswith('.pdf') and 'page' in q:
                    result, status = read_pdf_page(target, q)
                    return self.reply(result, status)
                body = target.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', upload['type'])
                self.send_header('Content-Length', str(len(body)))
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Disposition', 'inline')
                self.send_header('Cache-Control', 'private, max-age=86400')
                self.end_headers()
                self.wfile.write(body)
            elif url.path == '/api/knowledge':
                try:
                    before = int(q.get('before', [2**63 - 1])[0])
                    if not 1 <= before < 2**63:
                        raise ValueError('Invalid before cursor')
                    with connect() as db:
                        project = note_project(db, q.get('project', [''])[0])
                        if self.headers.get('X-Relay-Profile'):
                            import relay_jobs
                            relay_jobs.schema(db)
                            relay_jobs.identity(db,project,self.headers['X-Relay-Profile'],False)
                        rows = db.execute('SELECT * FROM project_notes WHERE project=? AND id<? ORDER BY id DESC LIMIT 21',
                                          (project, before)).fetchall()
                except ValueError as exc:
                    return self.reply({'error': str(exc)}, 400)
                entries = [dict(row) for row in rows[:20]]
                with connect() as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_records'").fetchone():
                        revisions = {json.loads(r['payload']).get('replace'):r['result'] for r in db.execute(
                            'SELECT payload,result FROM memory_records WHERE project=? AND result IS NOT NULL',(project,))}
                        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_archive'").fetchone():
                            revisions.update({r[0]:'archive' for r in db.execute("SELECT note FROM memory_archive WHERE project=?",(project,))})
                        for entry in entries:
                            if entry['id'] in revisions: entry['replaced_by']=revisions[entry['id']]
                self.reply({'entries': entries, 'more': len(rows) > 20})
            elif url.path == '/api/work':
                self.reply(work_data(room, agent))
            elif url.path == '/api/messages':
                try:
                    limit = int(q['limit'][0]) if 'limit' in q else None
                    tail = q.get('tail', ['0'])[0]
                    if tail not in ('0', '1') or (limit is not None and not 1 <= limit <= 500):
                        raise ValueError
                    if tail == '1' and limit is None:
                        raise ValueError
                except ValueError:
                    return self.reply({'error': 'Invalid limit or tail'}, 400)
                project = q.get('project', [''])[0].strip()
                if len(project) > 80:
                    return self.reply({'error': 'Project must be a string up to 80 characters'}, 400)
                include_local = self.wants_local_paths()
                acquired = False
                if wait > 0:
                    acquired = WAIT_SEM.acquire(blocking=False)
                    if not acquired:
                        return self.reply({'error': 'Too many active waiters'}, 503, close=True)
                try:
                    if wait > 0:
                        with contextlib.suppress(OSError):
                            self.connection.settimeout(max(15.0, wait + 10.0))
                    filter_project = ''
                    if project and wait > 0:
                        with connect() as db:
                            filter_project = merged_slug(db, project)
                    deadline = time.monotonic() + wait
                    seen = (q['seen_project'][0], q['seen_note'][0]) if 'seen_project' in q and 'seen_note' in q else None
                    initial_project = None
                    initial_note = None
                    last_activity = (q['seen_memory'][0],q['seen_runs'][0]) if 'seen_memory' in q and 'seen_runs' in q else None
                    while True:
                        with condition:
                            ver = state_version
                        page = message_page(room, after, agent, limit, tail == '1',
                                            include_local_path=include_local, project=project)
                        remaining = deadline - time.monotonic()
                        active = page['active_project']
                        if page['messages'] or remaining <= 0:
                            break
                        if not project or active['slug'].lower()==filter_project.lower():
                            activity = (str(active['latest_memory_id']),active['run_revision'])
                            if last_activity is not None and activity != last_activity:
                                break
                            last_activity = activity
                        if not project:
                            if seen is not None and seen != (active['slug'], str(active['latest_note_id'])):
                                break
                            if initial_project is not None and active != initial_project:
                                break
                            initial_project = active
                        else:
                            if active['slug'].lower() == filter_project.lower():
                                if (seen is not None and seen[0].lower() == active['slug'].lower()
                                        and seen[1] != str(active['latest_note_id'])):
                                    break
                                if initial_note is not None and active['latest_note_id'] != initial_note:
                                    break
                                if initial_note is None:
                                    initial_note = active['latest_note_id']
                        with condition:
                            if state_version == ver:
                                condition.wait(remaining)
                finally:
                    if acquired:
                        WAIT_SEM.release()
                        with contextlib.suppress(OSError):
                            self.connection.settimeout(15.0)
                self.reply(page)
            elif url.path == '/api/telegram':
                self.reply(telegram_status())
            elif url.path == '/api/agents':
                with connect() as db:
                    agents = agents_data(db)
                    states = agent_states_data(db)
                self.reply({'agents': agents, 'agent_states': states})
            elif url.path == '/api/prefs':
                with connect() as db:
                    self.reply(prefs_data(db))
            elif url.path == '/api/agent_state':
                with connect() as db:
                    states = agent_states_data(db)
                want_agent = q.get('agent', [''])[0].strip().lower()
                want_project = q.get('project', [''])[0].strip().lower()
                if want_agent:
                    states = [s for s in states if s['agent'].lower() == want_agent]
                if want_project:
                    states = [s for s in states if s['project'].lower() == want_project]
                self.reply({'agent_states': states})
            elif url.path == '/api/projects':
                with connect() as db:
                    sync_registry_projects(db, force=False)
                    projects, active = list_projects_data(db, room)
                self.reply({'projects': projects, 'active': active})
            elif url.path == '/events':
                if not SSE_SEM.acquire(blocking=False):
                    return self.reply({'error': 'Too many active event streams'}, 503, close=True)
                include_local = self.wants_local_paths()
                try:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('X-Content-Type-Options', 'nosniff')
                    self.send_header('X-Accel-Buffering', 'no')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    self.close_connection = True
                    with contextlib.suppress(OSError):
                        self.connection.settimeout(10)
                    last_ver = -1
                    try:
                        while True:
                            with condition:
                                ver = state_version
                            rows, active = messages(room, after, agent, include_local_path=include_local)
                            if not rows and ver == last_ver:
                                with condition:
                                    if state_version == ver:
                                        condition.wait(15)
                                    ver = state_version
                                rows, active = messages(room, after, agent, include_local_path=include_local)
                            if rows or ver != last_ver:
                                if rows:
                                    after = rows[-1]['id']
                                last_ver = ver
                                with connect() as db:
                                    agents = agents_data(db)
                                    states = agent_states_data(db)
                                payload = {
                                    'messages': rows,
                                    'cursor': after,
                                    'active_project': active,
                                    'agents': agents,
                                    'agent_states': states,
                                }
                                self.wfile.write(('data: ' + json.dumps(payload) + '\n\n').encode('utf-8'))
                                self.wfile.flush()
                            else:
                                self.wfile.write(b': keepalive\n\n')
                                self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
                        pass
                finally:
                    SSE_SEM.release()
            else:
                self.reply({'error': 'Not found'}, 404)
        except sqlite3.OperationalError:
            self.reply({'error': 'Database busy, retry shortly'}, 503)
        except OSError:
            self.reply({'error': 'Service unavailable'}, 503)

    def do_POST(self):
        if not self.allowed():
            return self.reply({'error': 'Local requests only'}, 403, close=True)
        if cloud_dispatch(self, 'POST'):
            return
        path = urlparse(self.path).path
        if path != '/api/login' and not self.authorized():
            return self.reply({'error': 'Unauthorized'}, 401, close=True)
        valid_paths = {
            '/api/login',
            '/api/uploads', '/api/knowledge', '/api/work', '/api/memory',
            '/api/projects', '/api/room/project', '/api/messages', '/api/heartbeat', '/api/telegram',
            '/api/projects/merge', '/api/projects/rename', '/api/projects/reveal',
            '/api/skills', '/api/prefs', '/api/agent_state', '/api/agent_state/seen',
        }
        if path not in valid_paths:
            return self.reply({'error': 'Not found'}, 404)
        ctype = self.headers.get('Content-Type', '').split(';')[0].strip().lower()
        if ctype != 'application/json':
            return self.reply({'error': 'JSON content type required'}, 415, close=True)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            # Escaped Unicode can use 12 bytes per note character on the wire.
            maximum = {'/api/uploads': MAX_UPLOAD_BODY, '/api/memory': 16*1024*1024 if self.headers.get('X-Relay-Window') else 128*1024, '/api/knowledge': 128 * 1024}.get(path, 65536)
            if not 0 < size <= maximum:
                return self.reply({'error': 'Request too large or empty'},
                                  413 if path == '/api/uploads' else 400, close=True)
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError('JSON object required')

            include_local = self.wants_local_paths()
            if path == '/api/login':
                return self.sign_in(data.get('token'))
            if path == '/api/skills':
                return self.skill_request(data)
            if path == '/api/uploads':
                return self.reply({'attachment': save_upload(data, include_local_path=include_local)}, 201)

            profile=self.headers.get('X-Relay-Profile','')
            key=getattr(self.server,'owner_window','')
            owner=bool(key and self.local_skills() and hmac.compare_digest(key.encode(),self.headers.get('X-Relay-Window','').encode()))
            if path == '/api/memory':
                if cloud_mode():
                    return self.reply({'error':'Local Relay only'},403)
                import relay_memory
                result=relay_memory.handle(sys.modules[__name__],data,owner,profile)
                if data.get('op') not in ('read','resume','evidence','runs','claim','renew','health','snapshot','compare','rso-status','rso-review','rso-resume','rso-changes','refresh-index'):
                    bump_state()
                return self.reply(result)
            if path == '/api/knowledge':
                return self.reply(publish_note(data,owner,profile), 201)

            if path == '/api/projects/reveal':
                # A hosted hub must never open a folder, even for a local-looking request.
                if hosted():
                    return self.reply({'error': 'Not found'}, 404)
                if any(key in data for key in ('path', 'paths', 'folder')):
                    raise ValueError('Reveal opens a saved project folder')
                slug = data.get('slug')
                if not isinstance(slug, str) or not slug.strip():
                    raise ValueError('Project slug required')
                if not reveal_project_folder(slug.strip(), data.get('index', 0)):
                    return self.reply({'error': 'Not found'}, 404)
                return self.reply({'ok': True})

            if path == '/api/projects/rename':
                slug, name = data.get('slug'), data.get('name')
                if not isinstance(slug, str) or not slug.strip():
                    raise ValueError('Project slug required')
                if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
                    raise ValueError('Project name required (1-120 characters)')
                with connect() as db:
                    result = db.execute('UPDATE projects SET name=?, name_pinned=1, updated=? WHERE slug=? COLLATE NOCASE',
                                        (name.strip(), time.time(), slug.strip()))
                    if not result.rowcount:
                        raise ValueError('Unknown project')
                bump_state()
                return self.reply({'slug': slug.strip().lower(), 'name': name.strip()})

            if path == '/api/projects/merge':
                if not isinstance(data.get('source'), str) or not isinstance(data.get('target'), str):
                    raise ValueError('source and target project slugs required')
                return self.reply(merge_projects(data['source'].strip(), data['target'].strip()))

            if path == '/api/telegram':
                return self.reply(telegram_disconnect() if data.get('disconnect') else telegram_connect(data.get('token')))

            if path == '/api/prefs':
                return self.reply(merge_prefs(data))

            if path == '/api/agent_state/seen':
                result = mark_state_seen(data)
                if result['cleared']:
                    bump_state()
                return self.reply(result)

            if path == '/api/agent_state':
                result = set_agent_state(data)
                bump_state()
                return self.reply(result)

            if path == '/api/work':
                result = edit_work(data)
                bump_state()
                return self.reply(result)

            if path == '/api/projects':
                raw_slug = data.get('slug', '')
                raw_name = data.get('name', '')
                raw_paths = data.get('paths', '')
                if not isinstance(raw_slug, str) or not isinstance(raw_name, str) or not isinstance(raw_paths, str):
                    raise ValueError('Project slug, name, and paths must be strings')
                slug = raw_slug.strip().lower()
                name = raw_name.strip()
                paths = raw_paths.strip()
                if not re.match(r'^[a-z0-9][a-z0-9_.-]{0,79}$', slug):
                    raise ValueError('Project slug must be 1-80 lowercase letters, digits, -, _, or .')
                if not name or len(name) > 120:
                    raise ValueError('Project name required (1-120 characters)')
                if len(paths) > 1000:
                    raise ValueError('Project paths too long')
                now = time.time()
                with connect() as db:
                    db.execute(
                        """
                        INSERT INTO projects(slug, name, paths, updated) VALUES(?, ?, ?, ?)
                        ON CONFLICT(slug) DO UPDATE SET name=excluded.name, paths=excluded.paths, updated=excluded.updated
                        """,
                        (slug, name, paths, now),
                    )
                bump_state()
                return self.reply({'slug': slug, 'name': name, 'paths': paths, 'updated': now})

            if path == '/api/room/project':
                room = data.get('room', 'general')
                raw_proj = data.get('project', '')
                raw_who = data.get('agent', OWNER_LABEL)
                if not isinstance(room, str) or not 1 <= len(room) <= 80:
                    raise ValueError('Room (1-80 characters) required')
                if not isinstance(raw_proj, str) or not raw_proj.strip() or len(raw_proj.strip()) > 80:
                    raise ValueError('Project slug required')
                if not isinstance(raw_who, str):
                    raise ValueError('Agent name must be a string')
                proj = raw_proj.strip()
                who = raw_who.strip() or OWNER_LABEL
                agent_scope = data.get('scope') == 'agent'
                if agent_scope and who.lower() == OWNER_NAME:
                    raise ValueError('The owner sets the room project, not an agent project')
                now = time.time()
                with connect() as db:
                    row = db.execute('SELECT slug, name, paths FROM projects WHERE lower(slug)=lower(?)', (proj,)).fetchone()
                    if not row:
                        raise ValueError(f'Unknown project: {proj}')
                    if agent_scope and data.get('session'):
                        # One window of an agent that has several. The others keep their own projects.
                        report_window(db, who, {'session': data['session'], 'project': row['slug']})
                    elif agent_scope:
                        # An agent moving between projects must not move the room or the owner's page.
                        db.execute(
                            """
                            INSERT INTO agent_project(room, agent, project, updated) VALUES(?, ?, ?, ?)
                            ON CONFLICT(room, agent) DO UPDATE SET project=excluded.project, updated=excluded.updated
                            """,
                            (room, who, row['slug'], now),
                        )
                    else:
                        db.execute(
                            """
                            INSERT INTO room_state(room, project, updated_by, updated) VALUES(?, ?, ?, ?)
                            ON CONFLICT(room) DO UPDATE SET project=excluded.project, updated_by=excluded.updated_by, updated=excluded.updated
                            """,
                            (room, row['slug'], who, now),
                        )
                    active = active_project_for_room(db, room, who if agent_scope else None, row['slug'] if agent_scope else '')
                bump_state()
                return self.reply({'active': active})

            name = data.get('agent', '')
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
                raise ValueError('Agent name required, up to 80 characters')
            name = name.strip()

            if path == '/api/heartbeat' and 'loaded_skills' in data:
                if not self.local_skills():
                    return self.reply({'error': 'Local reports only'}, 403)
                import relay_skills
                relay_skills.report(name, session_label(data.get('session')), data['loaded_skills'])

            should_bump = False
            with connect() as db:
                if path == '/api/messages':
                    room, text = data.get('room', 'general'), data.get('text', '')
                    attachments = selected_uploads(db, data.get('attachments', []), include_local_path=include_local)
                    if (not isinstance(room, str) or not 1 <= len(room) <= 80
                            or not isinstance(text, str) or len(text) > 16000
                            or (not text.strip() and not attachments)):
                        raise ValueError('Room (1-80 characters) and text or images required')
                    raw_recipient = data.get('recipient', '*')
                    if not isinstance(raw_recipient, str) or not 1 <= len(raw_recipient) <= 240:
                        raise ValueError('Recipient must be * or agent name(s)')
                    recipient = resolve_recipient(db, raw_recipient, text)
                    explicit_project = data.get('project', '')
                    if explicit_project is None:
                        explicit_project = ''
                    if not isinstance(explicit_project, str) or len(explicit_project) > 80:
                        raise ValueError('Project must be a string up to 80 characters')
                    project = message_project(db, room, name, text, explicit_project, data.get('reply_to'), data.get('window_project'))
                    kind = message_kind(data.get('kind'))
                    state = agent_state_value(data.get('state'))
                    session = session_label(data.get('session'))
                    paul_first = False
                    if not is_owner_name(name) and owner_waiting_on(db, room, name, project):
                        to = _targets(recipient, text)
                        cited = {int(n) for n in CITED_ID_RE.findall(text)}
                        answers_owner = bool(cited) and bool(db.execute(
                            'SELECT 1 FROM messages WHERE room=? AND id IN (%s) AND (lower(agent)=? OR lower(agent)=?) LIMIT 1'
                            % ','.join('?' * len(cited)), (room, *cited, OWNER_NAME, 'owner')).fetchone())
                        if not ({OWNER_NAME, 'owner'} & to) and not answers_owner:
                            # Paul-first: while the owner waits on this agent here, its posts to other agents are FYI.
                            kind, paul_first = 'fyi', True
                    cur = db.execute(
                        'INSERT INTO messages(room, agent, text, created, recipient, project, attachments, kind) VALUES(?, ?, ?, ?, ?, ?, ?, ?)',
                        (room, name, text, time.time(), recipient, project, json.dumps(attachments), kind),
                    )
                    result = message_data(
                        db.execute('SELECT * FROM messages WHERE id=?', (cur.lastrowid,)).fetchone(),
                        include_local_path=include_local,
                    )
                    rows = apply_work_lines(db, room, name, project, text, cur.lastrowid)
                    if rows:
                        # Tells the poster which number to tag follow-ups with.
                        result['work'] = [f'W-{n}' for n in rows]
                    if paul_first:
                        result['paul_first'] = True
                    if not kind and not is_owner_name(name) and '?' in text and {OWNER_NAME, 'owner'} & _targets(recipient, text):
                        result['hint'] = (f'{OWNER_LABEL} only sees a request under "Needs you" when kind is decision or approval. '
                                          'If this needs an answer, post it again with kind set.')
                    if state and not is_owner_name(name):
                        save_agent_state(db, name, session, project, state, cur.lastrowid)
                        result['state'] = state
                    db.execute(
                        'INSERT INTO agents(name, seen) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET seen=excluded.seen',
                        (name, time.time()),
                    )
                    should_bump = True
                    notify_owner(cur.lastrowid, name, recipient, text, project, kind)
                else:
                    prev = db.execute('SELECT seen FROM agents WHERE name=?', (name,)).fetchone()
                    was_offline = (prev is None) or (time.time() - prev['seen'] >= 35)
                    db.execute(
                        'INSERT INTO agents(name, seen) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET seen=excluded.seen',
                        (name, time.time()),
                    )
                    project, moved = report_window(db, name, data)
                    result = {'ok': True, 'project': project}
                    should_bump = was_offline or moved
            if should_bump:
                bump_state()
            self.reply(result)
        except (ValueError, json.JSONDecodeError) as exc:
            self.reply({'error': str(exc)}, 400)
        except sqlite3.OperationalError:
            self.reply({'error': 'Database busy, retry shortly'}, 503)
        except TimeoutError:
            self.reply({'error': 'Request timed out'}, 408, close=True)



AGENT_STATES = ('working', 'blocked', 'idle', 'done')


def agent_state_value(value):
    """working, blocked, idle, done, or None when omitted. Anything else is refused."""
    if value is None or value == '':
        return None
    if not isinstance(value, str) or value.strip().lower() not in AGENT_STATES:
        raise ValueError('state must be working, blocked, idle, or done')
    return value.strip().lower()


def session_label(value):
    if value is None:
        return ''
    if not isinstance(value, str) or len(value.strip()) > 80:
        raise ValueError('session must be a string up to 80 characters')
    return value.strip()


def is_owner_name(name):
    return str(name or '').strip().lower() in {OWNER_NAME, 'owner'}


def _targets(recipient, text):
    """Lower-case names a post is addressed to by recipient or @mention. Empty for a plain broadcast."""
    names = {p.strip().lower() for p in str(recipient or '*').split(',') if p.strip() and p.strip() != '*'}
    for match in MENTION_RE.finditer(str(text or '')):
        token = match.group(1).rstrip('.,:;!?').lower()
        if token and token not in ('all', 'everyone'):
            names.add(token)
    return names


def owner_waiting_on(db, room, agent, project):
    """True when the owner sent this agent a message in this project that the agent has not answered yet.

    An answer is a later post by the agent in the same project that cites the owner message number,
    or that is addressed to the owner.
    """
    if is_owner_name(agent):
        return False
    me = str(agent).strip().lower()
    owners = {OWNER_NAME, 'owner'}
    rows = db.execute(
        'SELECT id, agent, text, recipient FROM messages WHERE room=? AND lower(project)=lower(?) ORDER BY id',
        (room, project or '')).fetchall()
    open_ids = set()
    for row in rows:
        sender = str(row['agent'] or '').lower()
        if sender in owners:
            if me in _targets(row['recipient'], row['text']):
                open_ids.add(row['id'])
        elif sender == me and open_ids:
            cited = {int(n) for n in CITED_ID_RE.findall(row['text'] or '')}
            if cited & open_ids:
                open_ids -= cited
            elif owners & _targets(row['recipient'], row['text']):
                open_ids.clear()
    return bool(open_ids)


def save_agent_state(db, agent, session, project, state, message_id):
    now = time.time()
    db.execute(
        'INSERT INTO agent_state(agent, session, project, state, message_id, updated, read_at) VALUES(?, ?, ?, ?, ?, ?, NULL) '
        'ON CONFLICT(agent, session, project) DO UPDATE SET state=excluded.state, message_id=excluded.message_id, '
        'updated=excluded.updated, read_at=NULL',
        (agent, session, project or '', state, message_id, now),
    )
    return now


def agent_states_data(db):
    """Every reported state, newest first: {agent, session, project, state, message_id, updated, read}."""
    try:
        rows = db.execute('SELECT agent, session, project, state, message_id, updated, read_at FROM agent_state '
                          'ORDER BY updated DESC LIMIT 1000').fetchall()
    except sqlite3.OperationalError:
        return []
    return [{'agent': r['agent'], 'session': r['session'], 'project': r['project'], 'state': r['state'],
             'message_id': r['message_id'], 'updated': r['updated'],
             'read': r['read_at'] is not None} for r in rows]


def mark_state_seen(data):
    agent = data.get('agent')
    if not isinstance(agent, str) or not agent.strip():
        raise ValueError('agent required')
    project = data.get('project', '')
    if project is None:
        project = ''
    if not isinstance(project, str) or len(project) > 80:
        raise ValueError('Project must be a string up to 80 characters')
    message_id = data.get('message_id')
    if isinstance(message_id, str) and message_id.strip().isdigit():
        message_id = int(message_id)
    if message_id is not None and (isinstance(message_id, bool) or not isinstance(message_id, int)):
        raise ValueError('message_id must be a message id number')
    session = session_label(data.get('session')) if 'session' in data else None
    sql = "UPDATE agent_state SET read_at=? WHERE lower(agent)=lower(?) AND lower(project)=lower(?) AND state IN ('done','blocked') AND read_at IS NULL"
    params = [time.time(), agent.strip(), project.strip()]
    if message_id is not None:
        sql += ' AND message_id=?'
        params.append(message_id)
    if session is not None:
        sql += ' AND session=?'
        params.append(session)
    with connect() as db:
        changed = db.execute(sql, params).rowcount
        states = agent_states_data(db)
    return {'ok': True, 'cleared': changed, 'agent_states': states}


def set_agent_state(data):
    """Record a state without posting a message."""
    agent = data.get('agent')
    if not isinstance(agent, str) or not 1 <= len(agent.strip()) <= 80:
        raise ValueError('Agent name required, up to 80 characters')
    state = agent_state_value(data.get('state'))
    if state is None:
        raise ValueError('state must be working, blocked, idle, or done')
    session = session_label(data.get('session'))
    project = data.get('project', '')
    if project is None:
        project = ''
    if not isinstance(project, str) or len(project) > 80:
        raise ValueError('Project must be a string up to 80 characters')
    room = data.get('room', 'general')
    if not isinstance(room, str) or not 1 <= len(room) <= 80:
        raise ValueError('Room (1-80 characters) required')
    with connect() as db:
        project = merged_slug(db, project.strip())
        if not project:
            if is_owner_name(agent):
                project = active_project_for_room(db, room)['slug']
            else:
                raise ValueError(PROJECT_REQUIRED)
        elif not project_exists(db, project):
            raise ValueError(f'Unknown project: {project}. Use a registered project slug (GET /api/projects).')
        message_id = data.get('message_id')
        if message_id is not None and (isinstance(message_id, bool) or not isinstance(message_id, int)):
            raise ValueError('message_id must be a message id number')
        if message_id is None:
            prev = db.execute('SELECT message_id FROM agent_state WHERE agent=? AND session=? AND project=?',
                              (agent.strip(), session, project)).fetchone()
            message_id = prev['message_id'] if prev and state == 'done' else None
        updated = save_agent_state(db, agent.strip(), session, project, state, message_id)
        db.execute('INSERT INTO agents(name, seen) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET seen=excluded.seen',
                   (agent.strip(), updated))
        states = agent_states_data(db)
    return {'ok': True, 'agent': agent.strip(), 'session': session, 'project': project, 'state': state,
            'message_id': message_id, 'updated': updated, 'agent_states': states}


PREF_KEY_RE = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')


def prefs_data(db):
    prefs, updated = {}, 0
    for row in db.execute('SELECT key, value, updated FROM ui_prefs'):
        try:
            prefs[row['key']] = json.loads(row['value'])
        except ValueError:
            continue
        updated = max(updated, row['updated'])
    return {'prefs': prefs, 'updated': updated}


def merge_prefs(data):
    prefs = data.get('prefs')
    if not isinstance(prefs, dict):
        raise ValueError('prefs object required')
    if len(prefs) > 100:
        raise ValueError('Too many preference keys')
    now = time.time()
    with connect() as db:
        for key, value in prefs.items():
            if not isinstance(key, str) or not PREF_KEY_RE.match(key):
                raise ValueError('Preference keys must be 1-64 letters, digits, _, . or -')
            if value is None:
                db.execute('DELETE FROM ui_prefs WHERE key=?', (key,))
                continue
            encoded = json.dumps(value)
            if len(encoded) > 32000:
                raise ValueError('Preference value too large')
            db.execute('INSERT INTO ui_prefs(key, value, updated) VALUES(?, ?, ?) '
                       'ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated',
                       (key, encoded, now))
        return prefs_data(db)


def cloud_mode():
    """Relay Cloud is off unless this variable is exactly 1. Self-hosted Relay never imports it."""
    return os.environ.get('KINESTRAND_RELAY_CLOUD', '').strip() == '1'


def cloud_dispatch(handler, method):
    """Serve billing routes when Cloud is on. Returns before any cloud import when it is off."""
    if not cloud_mode():
        return False
    from cloud.routes import dispatch
    return dispatch(handler, method)


def guard_cloud_stripe_key():
    """Refuse a non-test Stripe key before the hub listens. No key is fine."""
    if not cloud_mode():
        return
    from cloud.stripe_client import StripeKeyError, assert_test_key, configured_secret_key
    key = configured_secret_key()
    if not key:
        return
    try:
        assert_test_key(key)
    except StripeKeyError as exc:
        print(str(exc), flush=True)
        raise SystemExit(1) from None


def public_host_names():
    """Hostnames that may call the hub when it is on a network. Empty keeps loopback only."""
    names = []
    for part in os.environ.get('KINESTRAND_RELAY_PUBLIC_HOSTS', '').split(','):
        name = part.strip().lower().rstrip('.')
        if not name or any(mark in name for mark in '/\\ \t'):
            continue
        if name.startswith('[') and ']' in name:
            name = name[:name.index(']') + 1]
        elif ':' in name:
            name = name.split(':', 1)[0]
        if name and name not in names:
            names.append(name)
    return tuple(names)


def hosted():
    """This hub answers on a public name, so it is not on the owner's own computer."""
    return cloud_mode() or bool(public_host_names())


def page_session():
    """What the page's cookie holds. It is made from the access token, so a new token signs every page out."""
    return hmac.new(API_TOKEN.encode(), b'kinestrand-relay-page', 'sha256').hexdigest()


def split_host_header(value):
    value = (value or '').strip().lower()
    if value.startswith('['):
        end = value.find(']')
        if end == -1:
            return value, ''
        rest = value[end + 1:]
        return value[:end + 1], rest[1:] if rest.startswith(':') else ''
    if value.count(':') == 1:
        host, port = value.rsplit(':', 1)
        if port.isdigit():
            return host, port
    return value, ''


def bind_host():
    """Address to listen on. Loopback unless KINESTRAND_RELAY_BIND is set."""
    return os.environ.get('KINESTRAND_RELAY_BIND', '').strip() or '127.0.0.1'


def listen_port(cli_port):
    """--port wins. Otherwise KINESTRAND_RELAY_PORT, otherwise 8765."""
    if cli_port is not None:
        return cli_port
    raw = os.environ.get('KINESTRAND_RELAY_PORT', '').strip()
    if not raw:
        return 8765
    try:
        port = int(raw)
    except ValueError:
        raise SystemExit('KINESTRAND_RELAY_PORT must be an integer') from None
    if not 1 <= port <= 65535:
        raise SystemExit('KINESTRAND_RELAY_PORT must be from 1 to 65535')
    return port


def start_offsite_backup():
    """Nightly R2 copy. Off unless every backup setting is present. Never stops the hub."""
    names = (
        'KINESTRAND_RELAY_R2_BUCKET',
        'KINESTRAND_RELAY_R2_ENDPOINT',
        'KINESTRAND_RELAY_R2_ACCESS_KEY_ID',
        'KINESTRAND_RELAY_R2_SECRET_ACCESS_KEY',
    )
    values = [os.environ.get(name, '').strip() for name in names]
    if not any(values):
        return
    tool = ROOT / 'tools' / 'offsite_backup.py'
    if not tool.is_file():
        print('Offsite backup is off because the backup tool is not next to the server.', flush=True)
        return
    spec = importlib.util.spec_from_file_location('kinestrand_offsite_backup', tool)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not all(values):
        print('Offsite backup is off because its settings are incomplete.', flush=True)
        return
    module.start_nightly()


def main():
    if public_host_names() and 0 < len(API_TOKEN) < 16:
        raise SystemExit('KINESTRAND_RELAY_TOKEN is too short to guard a Relay with a public name. Use at least 16 characters.')
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=None)
    parser.add_argument('--owner-window', action='store_true')
    parser.add_argument('--import-from', type=Path, help='Copy work from a trusted Relay data folder into an empty installation once')
    args = parser.parse_args()
    guard_cloud_stripe_key()
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    previous = args.import_from or os.environ.get('KINESTRAND_RELAY_IMPORT_FROM')
    if previous:
        import relay_import
        relay_import.transfer(previous, folder, UPLOAD_ID)
    if os.environ.get('KINESTRAND_RELAY_DATA_DIR', '').strip():
        uploads_dir().mkdir(parents=True, exist_ok=True)
    init_db()
    if not hosted() and (ROOT / 'setup_rso.py').is_file():
        import setup_rso
        setup_rso.check_optional()
    threading.Thread(target=telegram_poll_loop, daemon=True).start()
    threading.Thread(target=telegram_alert_loop, daemon=True).start()
    start_offsite_backup()
    host = bind_host()
    port = listen_port(args.port)
    server = FastThreadingHTTPServer((host, port), Handler)
    print(f'Kinestrand Relay: http://{host}:{port}', flush=True)
    if args.owner_window and host == '127.0.0.1' and not cloud_mode():
        import webbrowser
        server.owner_window=os.urandom(32).hex()
        if (ROOT / 'relay_maintenance.py').is_file():
            import relay_maintenance
            relay_maintenance.start(sys.modules[__name__])
        webbrowser.open(f'http://127.0.0.1:{server.server_port}/#window='+server.owner_window)
    server.serve_forever()


if __name__ == '__main__':
    main()
