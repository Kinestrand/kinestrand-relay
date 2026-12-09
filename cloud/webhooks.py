# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Stripe webhook signature check and event handlers.

The signature is HMAC-SHA256 of "{timestamp}.{raw body}" using the webhook
secret as UTF-8. The header looks like t=...,v1=... and may list more than
one v1 while a secret is rotating. Event ids are applied once. Handlers do
not assume an event order: a paid invoice can arrive before the subscription
row, and it is applied when the missing piece shows up.
"""
import hashlib
import hmac
import json
import sqlite3
import time

from cloud import credits
from cloud.billing_db import customer_by_stripe, get_subscription, save_subscription, upsert_customer
from cloud.plans import plan_by_key

TOLERANCE_SECONDS = 300
_TRUTHY = {'1', 'true', 'True', 'yes'}
_STATUSES = {
    'trialing', 'active', 'past_due', 'canceled', 'unpaid', 'paused', 'incomplete', 'incomplete_expired',
}


class SignatureError(ValueError):
    pass


class LiveModeError(ValueError):
    pass


def assert_webhook_secret(secret):
    if not isinstance(secret, str):
        raise SignatureError('Webhook secret must start with whsec_.')
    secret = secret.strip()
    if secret.startswith(('sk_', 'rk_')):
        raise SignatureError('The webhook secret is not a Stripe API key.')
    if not secret.startswith('whsec_') or len(secret) < len('whsec_') + 8:
        raise SignatureError('Webhook secret must start with whsec_.')
    return secret


def verify_signature(payload, header, secret, tolerance=TOLERANCE_SECONDS, now=None):
    secret = assert_webhook_secret(secret)
    if not isinstance(payload, (bytes, bytearray)):
        raise SignatureError('Payload must be the raw request body')
    if not header or not isinstance(header, str):
        raise SignatureError('Missing signature')
    timestamps, signatures = _header_parts(header)
    if len(timestamps) != 1 or not signatures:
        raise SignatureError('Bad signature header')
    try:
        stamp = int(timestamps[0])
    except ValueError:
        raise SignatureError('Bad signature header') from None
    if tolerance is not None:
        moment = int(time.time() if now is None else now)
        if abs(moment - stamp) > int(tolerance):
            raise SignatureError('Signature timestamp is outside the allowed window')
    signed = str(stamp).encode('utf-8') + b'.' + bytes(payload)
    expected = hmac.new(secret.encode('utf-8'), signed, hashlib.sha256).hexdigest()
    for candidate in signatures:
        try:
            matches = hmac.compare_digest(expected, candidate)
        except ValueError:
            matches = False
        if matches:
            return True
    raise SignatureError('Signature does not match')


def apply_event(conn, event, now=None):
    if not isinstance(event, dict) or not isinstance(event.get('id'), str) or not event.get('type'):
        raise SignatureError('Event id and type are required')
    _reject_live(event)
    event_id = event['id'].strip()
    event_type = event['type']
    if not event_id:
        raise SignatureError('Event id and type are required')
    moment = time.time() if now is None else float(now)
    existing = conn.execute('SELECT * FROM stripe_events WHERE event_id=?', (event_id,)).fetchone()
    if existing and existing['processed']:
        return _done(event_id, event_type, 'duplicate', duplicate=True)
    if not existing:
        try:
            conn.execute(
                """
                INSERT INTO stripe_events(event_id, type, received, processed, status, error, payload)
                VALUES (?, ?, ?, 0, 'received', '', ?)
                """,
                (event_id, event_type, moment, json.dumps(event, separators=(',', ':'))),
            )
        except sqlite3.IntegrityError:
            conn.rollback()
            existing = conn.execute('SELECT * FROM stripe_events WHERE event_id=?', (event_id,)).fetchone()
            if existing and existing['processed']:
                return _done(event_id, event_type, 'duplicate', duplicate=True)
    status = _dispatch(conn, event, moment)
    if status == 'waiting':
        conn.execute(
            "UPDATE stripe_events SET processed=0, status='waiting', error='' WHERE event_id=?",
            (event_id,),
        )
    else:
        conn.execute(
            'UPDATE stripe_events SET processed=1, status=?, error=? WHERE event_id=?',
            (status, '', event_id),
        )
    return _done(event_id, event_type, status, duplicate=False)


def _dispatch(conn, event, now):
    event_type = event['type']
    obj = _object(event)
    if event_type == 'checkout.session.completed':
        return _checkout(conn, obj, now)
    if event_type in ('customer.subscription.created', 'customer.subscription.updated'):
        return _subscription(conn, obj, event_type, now)
    if event_type == 'customer.subscription.deleted':
        return _subscription(conn, obj, event_type, now)
    if event_type == 'customer.subscription.paused':
        return _subscription(conn, obj, event_type, now)
    if event_type == 'customer.subscription.resumed':
        return _subscription(conn, obj, event_type, now)
    if event_type == 'customer.subscription.trial_will_end':
        return 'noted'
    if event_type == 'invoice.paid':
        return _invoice_paid(conn, obj, now)
    if event_type == 'invoice.payment_failed':
        return _payment_failed(conn, obj, now)
    if event_type == 'invoice.finalization_failed':
        return 'noted'
    return 'ignored'


def _checkout(conn, obj, now):
    meta = obj.get('metadata') or {}
    tenant = obj.get('client_reference_id') or meta.get('tenant_id') or ''
    customer = _stripe_id(obj.get('customer'))
    if not tenant or not customer:
        return 'waiting'
    upsert_customer(conn, str(tenant), customer, created=now)
    return 'processed'


def _subscription(conn, obj, event_type, now):
    subscription_id = _stripe_id(obj.get('id'))
    if not subscription_id:
        return 'waiting'
    existing = get_subscription(conn, subscription_id)
    meta = obj.get('metadata') or {}
    tenant = (meta.get('tenant_id') or '').strip()
    if not tenant and obj.get('customer'):
        linked = customer_by_stripe(conn, _stripe_id(obj.get('customer')))
        if linked:
            tenant = linked['tenant_id']
    if not tenant and existing:
        tenant = existing['tenant_id']
    plan_key = (meta.get('plan_key') or '').strip()
    if not plan_key and existing:
        plan_key = existing['plan_key']
    if not tenant or not plan_key:
        return 'waiting'
    interval = (meta.get('interval') or '').strip() or _interval_from_items(obj)
    if interval not in ('month', 'year'):
        interval = existing['interval'] if existing else 'month'
    status = _status_for(obj, event_type)
    fields = {
        'stripe_subscription_id': subscription_id,
        'tenant_id': tenant,
        'plan_key': plan_key,
        'interval': interval,
        'status': status,
        'trial_end': _optional_int(obj.get('trial_end')),
        'current_period_end': _period_end(obj),
        'cancel_at_period_end': bool(obj.get('cancel_at_period_end')),
        'seats_paid': _seats(obj, plan_key, existing),
        'payment_failed_at': _failed_at(existing, status, now),
        'canceled_at': _canceled_at(obj, existing, status, now),
        'pilot_no_card': _pilot(meta, existing),
        'updated': now,
    }
    if fields['trial_end'] is None and existing and existing['trial_end'] is not None:
        fields['trial_end'] = existing['trial_end']
    if fields['current_period_end'] is None and existing and existing['current_period_end'] is not None:
        fields['current_period_end'] = existing['current_period_end']
    save_subscription(conn, fields)
    _replay_waiting(conn, now)
    return 'processed'


def _invoice_paid(conn, obj, now):
    if obj.get('amount_paid') == 0:
        return 'processed'
    plan_key, tenant, interval, subscription_id = _invoice_context(conn, obj)
    if not plan_key or not tenant:
        return 'waiting'
    plan = plan_by_key(plan_key)
    if not plan or int(plan['monthly_credit_usd']) <= 0:
        return 'processed'
    months = 12 if interval == 'year' else 1
    amount = int(plan['monthly_credit_usd']) * months * credits.MICRO
    invoice_id = _stripe_id(obj.get('id')) or subscription_id or 'unknown'
    credits.grant(
        conn, tenant, amount, source='plan', idempotency_key=f'invoice:{invoice_id}', now=now,
    )
    return 'processed'


def _payment_failed(conn, obj, now):
    subscription_id = _invoice_subscription_id(obj)
    if not subscription_id:
        return 'waiting'
    existing = get_subscription(conn, subscription_id)
    if not existing:
        return 'waiting'
    if existing['status'] not in ('active', 'trialing', 'past_due', 'paused'):
        return 'noted'
    fields = _fields_from_row(existing, now)
    fields['status'] = 'past_due'
    if not existing['payment_failed_at']:
        fields['payment_failed_at'] = int(now)
    save_subscription(conn, fields)
    return 'processed'


def _replay_waiting(conn, now):
    rows = conn.execute(
        "SELECT event_id, payload FROM stripe_events WHERE processed=0 AND status='waiting'"
    ).fetchall()
    for row in rows:
        try:
            event = json.loads(row['payload'])
        except json.JSONDecodeError:
            continue
        if event.get('type') not in ('invoice.paid', 'invoice.payment_failed', 'checkout.session.completed'):
            continue
        status = _dispatch(conn, event, now)
        if status == 'waiting':
            continue
        conn.execute(
            'UPDATE stripe_events SET processed=1, status=?, error=? WHERE event_id=?',
            (status, '', row['event_id']),
        )


def _invoice_context(conn, obj):
    meta = obj.get('metadata') or {}
    parent_meta = ((obj.get('parent') or {}).get('subscription_details') or {}).get('metadata') or {}
    plan_key = (meta.get('plan_key') or parent_meta.get('plan_key') or '').strip()
    tenant = (meta.get('tenant_id') or parent_meta.get('tenant_id') or '').strip()
    interval = (meta.get('interval') or parent_meta.get('interval') or '').strip()
    subscription_id = _invoice_subscription_id(obj)
    if subscription_id:
        row = get_subscription(conn, subscription_id)
        if row:
            plan_key = plan_key or row['plan_key']
            tenant = tenant or row['tenant_id']
            interval = interval or row['interval']
    if not tenant:
        customer = _stripe_id(obj.get('customer'))
        if customer:
            linked = customer_by_stripe(conn, customer)
            if linked:
                tenant = linked['tenant_id']
    return plan_key, tenant, interval, subscription_id


def _invoice_subscription_id(obj):
    direct = _stripe_id(obj.get('subscription'))
    if direct:
        return direct
    parent = (obj.get('parent') or {}).get('subscription_details') or {}
    return _stripe_id(parent.get('subscription'))


def _status_for(obj, event_type):
    if event_type == 'customer.subscription.deleted':
        return 'canceled'
    if event_type == 'customer.subscription.paused':
        return 'paused'
    status = obj.get('status') or ''
    if event_type == 'customer.subscription.resumed' and status not in _STATUSES:
        return 'active'
    if status not in _STATUSES:
        return status or 'incomplete'
    return status


def _failed_at(existing, status, now):
    if status in ('active', 'trialing'):
        return None
    if status == 'past_due':
        if existing and existing['payment_failed_at']:
            return existing['payment_failed_at']
        return int(now)
    if existing and existing['payment_failed_at']:
        return existing['payment_failed_at']
    return None


def _canceled_at(obj, existing, status, now):
    if status not in ('canceled', 'unpaid'):
        return existing['canceled_at'] if existing else None
    if obj.get('canceled_at'):
        return int(obj['canceled_at'])
    if existing and existing['canceled_at']:
        return existing['canceled_at']
    return int(now)


def _pilot(meta, existing):
    if 'pilot_no_card' in meta:
        return str(meta.get('pilot_no_card')) in _TRUTHY
    if existing:
        return bool(existing['pilot_no_card'])
    return False


def _seats(obj, plan_key, existing):
    meta = obj.get('metadata') or {}
    if meta.get('seats_paid'):
        try:
            return max(1, int(meta['seats_paid']))
        except (TypeError, ValueError):
            pass
    plan = plan_by_key(plan_key)
    included = plan['included_seats'] if plan else 1
    items = ((obj.get('items') or {}).get('data') or [])
    if len(items) >= 2:
        try:
            return included + int(items[1].get('quantity') or 0)
        except (TypeError, ValueError):
            return included
    if existing and existing['seats_paid']:
        return int(existing['seats_paid'])
    return included


def _interval_from_items(obj):
    items = ((obj.get('items') or {}).get('data') or [])
    if not items:
        return ''
    price = items[0].get('price') or {}
    recurring = price.get('recurring') or {}
    return recurring.get('interval') or ''


def _period_end(obj):
    direct = _optional_int(obj.get('current_period_end'))
    if direct is not None:
        return direct
    items = ((obj.get('items') or {}).get('data') or [])
    if items:
        return _optional_int(items[0].get('current_period_end'))
    return None


def _fields_from_row(row, now):
    return {
        'stripe_subscription_id': row['stripe_subscription_id'],
        'tenant_id': row['tenant_id'],
        'plan_key': row['plan_key'],
        'interval': row['interval'],
        'status': row['status'],
        'trial_end': row['trial_end'],
        'current_period_end': row['current_period_end'],
        'cancel_at_period_end': bool(row['cancel_at_period_end']),
        'seats_paid': row['seats_paid'],
        'payment_failed_at': row['payment_failed_at'],
        'canceled_at': row['canceled_at'],
        'pilot_no_card': bool(row['pilot_no_card']),
        'updated': now,
    }


def _object(event):
    data = event.get('data') or {}
    obj = data.get('object') or {}
    return obj if isinstance(obj, dict) else {}


def _stripe_id(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        ident = value.get('id')
        return ident.strip() if isinstance(ident, str) else ''
    return ''


def _optional_int(value):
    if value is None or value == '':
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _reject_live(event):
    if event.get('livemode') is True:
        raise LiveModeError('Live mode events are refused')
    obj = _object(event)
    if obj.get('livemode') is True:
        raise LiveModeError('Live mode events are refused')


def _header_parts(header):
    timestamps = []
    signatures = []
    for part in header.split(','):
        if '=' not in part:
            continue
        key, value = part.split('=', 1)
        key, value = key.strip(), value.strip()
        if key == 't':
            timestamps.append(value)
        elif key == 'v1':
            signatures.append(value)
    return timestamps, signatures


def _done(event_id, event_type, status, duplicate):
    return {
        'ok': True,
        'duplicate': duplicate,
        'event_id': event_id,
        'type': event_type,
        'status': status,
    }
