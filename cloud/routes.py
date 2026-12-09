# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""HTTP entry for billing pages and the webhook. Used only when Cloud mode is on."""
import json
import os
from urllib.parse import urlparse

from cloud.billing_db import connect
from cloud.pages import read_page, render_picker
from cloud.redact import redact
from cloud.webhooks import (
    LiveModeError, SignatureError, apply_event, assert_webhook_secret, verify_signature,
)

_HTML = {
    '/billing/settings': 'settings.html',
    '/billing/credits': 'credits.html',
}
_MAX_BODY = 1_000_000
_CSP = (
    "default-src 'self'; style-src 'self'; script-src 'unsafe-inline'; img-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


def dispatch(handler, method):
    path = urlparse(handler.path).path
    if not _owned(path, method):
        return False
    try:
        if method == 'GET':
            _get(handler, path)
        else:
            _webhook(handler)
    except Exception as exc:
        handler.reply({'error': redact(str(exc))}, 500)
    return True


def _owned(path, method):
    if method == 'GET' and path in ('/billing', '/billing/', '/billing/billing.css', *_HTML):
        return True
    return method == 'POST' and path == '/billing/webhook'


def _get(handler, path):
    if path in ('/billing', '/billing/'):
        _send(handler, 200, render_picker(), 'text/html; charset=utf-8')
        return
    if path in _HTML:
        _send(handler, 200, read_page(_HTML[path]), 'text/html; charset=utf-8')
        return
    _send(handler, 200, read_page('billing.css'), 'text/css; charset=utf-8')


def _webhook(handler):
    raw_secret = os.environ.get('KINESTRAND_RELAY_STRIPE_WEBHOOK_SECRET', '').strip()
    if not raw_secret:
        handler.reply({'error': 'Webhook secret is not configured'}, 503, close=True)
        return
    try:
        secret = assert_webhook_secret(raw_secret)
    except SignatureError as exc:
        handler.reply({'error': str(exc)}, 503, close=True)
        return
    try:
        size = int(handler.headers.get('Content-Length', '0'))
    except ValueError:
        handler.reply({'error': 'Bad content length'}, 400)
        return
    if size <= 0 or size > _MAX_BODY:
        handler.reply({'error': 'Body is empty or too large'}, 400)
        return
    payload = handler.rfile.read(size)
    header = handler.headers.get('Stripe-Signature', '')
    try:
        verify_signature(payload, header, secret)
    except SignatureError as exc:
        handler.reply({'error': str(exc)}, 400)
        return
    try:
        event = json.loads(payload.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        handler.reply({'error': 'Body is not JSON'}, 400)
        return
    if not isinstance(event, dict):
        handler.reply({'error': 'Event id and type are required'}, 400)
        return
    try:
        with connect() as db:
            result = apply_event(db, event)
    except LiveModeError as exc:
        handler.reply({'error': str(exc)}, 400)
        return
    except SignatureError as exc:
        handler.reply({'error': str(exc)}, 400)
        return
    handler.reply(result)


def _send(handler, status, body, content_type):
    data = body.encode('utf-8')
    handler.send_response(status)
    handler.send_header('Content-Type', content_type)
    handler.send_header('Content-Length', str(len(data)))
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('Referrer-Policy', 'no-referrer')
    handler.send_header('X-Frame-Options', 'DENY')
    if content_type.startswith('text/html'):
        handler.send_header('Content-Security-Policy', _CSP)
    handler.end_headers()
    handler.wfile.write(data)
