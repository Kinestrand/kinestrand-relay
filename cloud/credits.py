# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Append-only credit ledger. The balance is the sum of the rows.

Plan credits expire at the end of the billing period (no rollover).
Top-up credits last topup_ttl_days from the plans file (365 days here).
The same idempotency key never moves the balance twice.
"""
import time

from cloud.plans import load_plans

MICRO = 1_000_000
_KINDS = ('grant', 'debit', 'expire', 'adjust')
_SOURCES = ('plan', 'topup', 'promo', 'agent_run')


class CreditError(ValueError):
    pass


def credit_micro_for_usage(usage_micro, handling_percent=None):
    """Credits needed to cover provider usage, including the handling charge.

    A 20% handling charge means $1.00 of usage draws $1.20 of credits,
    so $1 of credits buys about $0.83 of usage.
    """
    usage = _positive_int(usage_micro, allow_zero=True)
    if handling_percent is None:
        handling_percent = load_plans()['credit_handling_percent']
    if isinstance(handling_percent, bool) or not isinstance(handling_percent, int) or handling_percent < 0:
        raise CreditError('Handling percent cannot be negative')
    return usage * (100 + handling_percent) // 100


def grant(conn, tenant_id, amount_micro, *, source, idempotency_key, usage_micro=0, now=None):
    if source not in ('plan', 'topup', 'promo'):
        raise CreditError('Unknown grant source')
    amount = _positive_int(amount_micro, allow_zero=False)
    return _add(
        conn, tenant_id, 'grant', amount, _positive_int(usage_micro, allow_zero=True),
        source, idempotency_key, now,
    )


def debit(conn, tenant_id, amount_micro, *, idempotency_key, usage_micro=0, source='agent_run', now=None):
    if source not in _SOURCES:
        raise CreditError('Unknown debit source')
    existing = _by_key(conn, idempotency_key)
    if existing:
        if existing['kind'] != 'debit' or existing['tenant_id'] != tenant_id:
            raise CreditError('Idempotency key already used')
        return existing
    amount = _positive_int(amount_micro, allow_zero=False)
    if balance(conn, tenant_id) < amount:
        raise CreditError('Not enough credits')
    return _add(
        conn, tenant_id, 'debit', -amount, _positive_int(usage_micro, allow_zero=True),
        source, idempotency_key, now,
    )


def balance(conn, tenant_id):
    row = conn.execute(
        'SELECT COALESCE(SUM(amount_micro_usd), 0) AS total FROM credit_ledger WHERE tenant_id=?',
        (tenant_id,),
    ).fetchone()
    return int(row['total'])


def summary(conn, tenant_id):
    return {'balance_micro_usd': balance(conn, tenant_id)}


def expire_plan_credits(conn, tenant_id, period_key, now=None):
    """Drop unused plan credits for one billing period. Top-ups stay. Safe to call twice."""
    if not period_key:
        raise CreditError('Period key required')
    key = f'expire:plan:{tenant_id}:{period_key}'
    existing = _by_key(conn, key)
    if existing:
        return existing
    remaining = sum(lot['remaining'] for lot in _lots(conn, tenant_id) if lot['source'] == 'plan')
    if remaining <= 0:
        return None
    return _add(conn, tenant_id, 'expire', -remaining, 0, 'plan', key, now)


def expire_old_topups(conn, tenant_id, now=None):
    """Expire top-up credits older than the plans file TTL. Already-spent credits stay spent."""
    moment = time.time() if now is None else float(now)
    ttl = int(load_plans()['topup_ttl_days']) * 86400
    written = []
    for lot in _lots(conn, tenant_id):
        if lot['source'] != 'topup' or lot['remaining'] <= 0:
            continue
        if moment < lot['created'] + ttl:
            continue
        key = f'expire:topup:{lot["key"]}'
        existing = _by_key(conn, key)
        if existing:
            written.append(existing)
            continue
        written.append(_add(conn, tenant_id, 'expire', -lot['remaining'], 0, 'topup', key, moment))
    return written


def threshold_flags(granted_micro, used_micro):
    """at_80 is true at 80% and still true at 100%. at_100 is true when the grant is used up."""
    granted = int(granted_micro)
    used = int(used_micro)
    if granted <= 0:
        at_80 = False
        at_100 = False
    else:
        at_80 = used * 5 >= granted * 4
        at_100 = used >= granted
    return {
        'granted_micro_usd': granted,
        'used_micro_usd': used,
        'at_80': at_80,
        'at_100': at_100,
    }


def period_thresholds(conn, tenant_id):
    """Usage against the newest plan grant. Expiring leftover credits is not usage."""
    rows = _rows(conn, tenant_id)
    grants = [row for row in rows if row['kind'] == 'grant' and row['source'] == 'plan']
    if not grants:
        return threshold_flags(0, 0)
    latest = grants[-1]
    granted = int(latest['amount_micro_usd'])
    left = 0
    for lot in _lots_from(rows, ignore_expire=True):
        if lot['key'] == latest['idempotency_key']:
            left = lot['remaining']
    return threshold_flags(granted, granted - left)


def _add(conn, tenant_id, kind, amount, usage, source, idempotency_key, now):
    if kind not in _KINDS:
        raise CreditError('Unknown ledger kind')
    if source not in _SOURCES:
        raise CreditError('Unknown ledger source')
    key = _key(idempotency_key)
    _label(tenant_id)
    existing = _by_key(conn, key)
    if existing:
        if existing['kind'] != kind or existing['tenant_id'] != tenant_id or int(existing['amount_micro_usd']) != int(amount):
            raise CreditError('Idempotency key already used')
        return existing
    moment = time.time() if now is None else float(now)
    conn.execute(
        """
        INSERT INTO credit_ledger (
            tenant_id, kind, amount_micro_usd, usage_micro_usd, source, idempotency_key, created
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (tenant_id, kind, int(amount), int(usage), source, key, moment),
    )
    return _by_key(conn, key)


def _lots(conn, tenant_id):
    return _lots_from(_rows(conn, tenant_id), ignore_expire=False)


def _rows(conn, tenant_id):
    return conn.execute(
        'SELECT * FROM credit_ledger WHERE tenant_id=? ORDER BY id',
        (tenant_id,),
    ).fetchall()


def _lots_from(rows, ignore_expire):
    lots = []
    for row in rows:
        if ignore_expire and row['kind'] == 'expire':
            continue
        amount = int(row['amount_micro_usd'])
        if row['kind'] == 'grant' or (row['kind'] == 'adjust' and amount > 0):
            lots.append({
                'key': row['idempotency_key'],
                'source': row['source'],
                'created': float(row['created']),
                'remaining': amount,
            })
            continue
        if amount >= 0:
            continue
        need = -amount
        source = None if row['kind'] == 'debit' else row['source']
        for lot in lots:
            if need <= 0:
                break
            if source and lot['source'] != source:
                continue
            if lot['remaining'] <= 0:
                continue
            take = min(lot['remaining'], need)
            lot['remaining'] -= take
            need -= take
    return lots


def _by_key(conn, key):
    if not key:
        return None
    return conn.execute(
        'SELECT * FROM credit_ledger WHERE idempotency_key=?',
        (key,),
    ).fetchone()


def _key(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 200:
        raise CreditError('Idempotency key required')
    return value.strip()


def _label(value):
    if not isinstance(value, str) or not value.strip():
        raise CreditError('Tenant is required')
    return value.strip()


def _positive_int(value, allow_zero):
    if isinstance(value, bool) or not isinstance(value, int):
        raise CreditError('Amount must be an integer number of micro-dollars')
    if value < 0 or (value == 0 and not allow_zero):
        raise CreditError('Amount must be a positive number of micro-dollars')
    return value
