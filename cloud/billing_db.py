# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Control-plane SQLite file for billing. Separate from the chat database.

Money amounts in plan_catalog are integer cents, except monthly_credit_usd,
which is whole dollars as written in the plans file. Stripe price id columns
stay empty while prices are still proposed.

tenant_id is an opaque label supplied by a later phase. This module does not
create logins or separate chat rooms.
"""
import contextlib
import json
import os
import sqlite3
import time
from pathlib import Path

from cloud.plans import load_plans

MIGRATION_1 = """
CREATE TABLE IF NOT EXISTS plan_catalog (
    plan_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    tier TEXT NOT NULL,
    family TEXT NOT NULL,
    stripe_price_month TEXT NOT NULL DEFAULT '',
    stripe_price_year TEXT NOT NULL DEFAULT '',
    stripe_seat_price_month TEXT NOT NULL DEFAULT '',
    stripe_seat_price_year TEXT NOT NULL DEFAULT '',
    seat_price_month INTEGER NOT NULL DEFAULT 0,
    seat_price_year INTEGER NOT NULL DEFAULT 0,
    included_seats INTEGER NOT NULL,
    monthly_credit_usd INTEGER NOT NULL DEFAULT 0,
    trial_days INTEGER NOT NULL DEFAULT 0,
    has_trial INTEGER NOT NULL DEFAULT 0,
    monthly_cents INTEGER NOT NULL,
    yearly_cents INTEGER NOT NULL,
    proposed INTEGER NOT NULL DEFAULT 1,
    summary TEXT NOT NULL DEFAULT '',
    features TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS billing_customers (
    tenant_id TEXT PRIMARY KEY,
    stripe_customer_id TEXT NOT NULL UNIQUE,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriptions (
    stripe_subscription_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    plan_key TEXT NOT NULL,
    interval TEXT NOT NULL,
    status TEXT NOT NULL,
    trial_end INTEGER,
    current_period_end INTEGER,
    cancel_at_period_end INTEGER NOT NULL DEFAULT 0,
    seats_paid INTEGER NOT NULL DEFAULT 1,
    payment_failed_at INTEGER,
    canceled_at INTEGER,
    pilot_no_card INTEGER NOT NULL DEFAULT 0,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS subscriptions_by_tenant ON subscriptions(tenant_id);
CREATE TABLE IF NOT EXISTS credit_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('grant', 'debit', 'expire', 'adjust')),
    amount_micro_usd INTEGER NOT NULL,
    usage_micro_usd INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL CHECK (source IN ('plan', 'topup', 'promo', 'agent_run')),
    idempotency_key TEXT NOT NULL UNIQUE,
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS credit_ledger_by_tenant ON credit_ledger(tenant_id, id);
CREATE TABLE IF NOT EXISTS stripe_events (
    event_id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    received REAL NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT ''
);
"""


def billing_db_path():
    override = os.environ.get('KINESTRAND_RELAY_BILLING_DB', '').strip()
    if override:
        return override
    data = os.environ.get('KINESTRAND_RELAY_DATA_DIR', '').strip()
    if data:
        path = Path(data)
        if not path.is_absolute():
            raise ValueError('KINESTRAND_RELAY_DATA_DIR must be an absolute path')
        return str(path / 'cloud-billing.sqlite3')
    return str(Path(__file__).resolve().parent.parent / 'cloud-billing.sqlite3')


@contextlib.contextmanager
def connect(path=None):
    target = Path(path or billing_db_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=5000')
    conn.execute('PRAGMA foreign_keys=ON')
    try:
        migrate(conn)
        conn.commit()
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def migrate(conn):
    conn.execute(
        'CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied REAL NOT NULL)'
    )
    row = conn.execute('SELECT MAX(version) AS version FROM schema_migrations').fetchone()
    current = row['version'] or 0
    if current < 1:
        conn.executescript(MIGRATION_1)
        conn.execute(
            'INSERT OR IGNORE INTO schema_migrations(version, applied) VALUES (1, ?)',
            (time.time(),),
        )
    sync_plans(conn)


def sync_plans(conn):
    for plan in load_plans()['plans']:
        conn.execute(
            """
            INSERT INTO plan_catalog (
                plan_key, name, tier, family, stripe_price_month, stripe_price_year,
                stripe_seat_price_month, stripe_seat_price_year, seat_price_month, seat_price_year,
                included_seats, monthly_credit_usd, trial_days, has_trial, monthly_cents, yearly_cents,
                proposed, summary, features
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(plan_key) DO UPDATE SET
                name=excluded.name, tier=excluded.tier, family=excluded.family,
                stripe_price_month=excluded.stripe_price_month, stripe_price_year=excluded.stripe_price_year,
                stripe_seat_price_month=excluded.stripe_seat_price_month,
                stripe_seat_price_year=excluded.stripe_seat_price_year,
                seat_price_month=excluded.seat_price_month, seat_price_year=excluded.seat_price_year,
                included_seats=excluded.included_seats, monthly_credit_usd=excluded.monthly_credit_usd,
                trial_days=excluded.trial_days, has_trial=excluded.has_trial,
                monthly_cents=excluded.monthly_cents, yearly_cents=excluded.yearly_cents,
                proposed=excluded.proposed, summary=excluded.summary, features=excluded.features
            """,
            (
                plan['plan_key'], plan['name'], plan['tier'], plan['family'],
                plan['stripe_price_month'], plan['stripe_price_year'],
                plan['stripe_seat_price_month'], plan['stripe_seat_price_year'],
                plan['seat_price_month_cents'], plan['seat_price_year_cents'],
                plan['included_seats'], plan['monthly_credit_usd'], plan['trial_days'],
                1 if plan['has_trial'] else 0, plan['monthly_cents'], plan['yearly_cents'],
                1 if plan['proposed'] else 0, plan['summary'], json.dumps(plan['features']),
            ),
        )


def schema_version(conn):
    row = conn.execute('SELECT MAX(version) AS version FROM schema_migrations').fetchone()
    return row['version'] or 0


def upsert_customer(conn, tenant_id, stripe_customer_id, created=None):
    if not tenant_id or not stripe_customer_id:
        raise ValueError('Tenant and Stripe customer are required')
    conn.execute(
        """
        INSERT INTO billing_customers(tenant_id, stripe_customer_id, created) VALUES (?, ?, ?)
        ON CONFLICT(tenant_id) DO UPDATE SET stripe_customer_id=excluded.stripe_customer_id
        """,
        (tenant_id, stripe_customer_id, time.time() if created is None else created),
    )


def customer_by_stripe(conn, stripe_customer_id):
    return conn.execute(
        'SELECT * FROM billing_customers WHERE stripe_customer_id=?',
        (stripe_customer_id,),
    ).fetchone()


def save_subscription(conn, fields):
    conn.execute(
        """
        INSERT INTO subscriptions (
            stripe_subscription_id, tenant_id, plan_key, interval, status, trial_end,
            current_period_end, cancel_at_period_end, seats_paid, payment_failed_at,
            canceled_at, pilot_no_card, updated
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(stripe_subscription_id) DO UPDATE SET
            tenant_id=excluded.tenant_id,
            plan_key=excluded.plan_key,
            interval=excluded.interval,
            status=excluded.status,
            trial_end=excluded.trial_end,
            current_period_end=excluded.current_period_end,
            cancel_at_period_end=excluded.cancel_at_period_end,
            seats_paid=excluded.seats_paid,
            payment_failed_at=excluded.payment_failed_at,
            canceled_at=excluded.canceled_at,
            pilot_no_card=excluded.pilot_no_card,
            updated=excluded.updated
        """,
        (
            fields['stripe_subscription_id'], fields['tenant_id'], fields['plan_key'], fields['interval'],
            fields['status'], fields.get('trial_end'), fields.get('current_period_end'),
            1 if fields.get('cancel_at_period_end') else 0, int(fields.get('seats_paid') or 1),
            fields.get('payment_failed_at'), fields.get('canceled_at'),
            1 if fields.get('pilot_no_card') else 0, fields.get('updated', time.time()),
        ),
    )


def get_subscription(conn, stripe_subscription_id):
    return conn.execute(
        'SELECT * FROM subscriptions WHERE stripe_subscription_id=?',
        (stripe_subscription_id,),
    ).fetchone()
