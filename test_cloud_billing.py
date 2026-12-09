# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Relay Cloud billing. No network calls to Stripe. No live keys."""
import ast
import hashlib
import hmac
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
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from cloud.billing_db import connect, customer_by_stripe, get_subscription, schema_version
from cloud.credits import (
    MICRO, balance, credit_micro_for_usage, debit, expire_old_topups, expire_plan_credits,
    grant, period_thresholds, threshold_flags,
)
from cloud.entitlements import entitlement
from cloud.pages import render_picker
from cloud.plans import format_cents, load_plans, plan_by_key
from cloud.redact import redact
from cloud.stripe_client import (
    DEFAULT_API_BASE, StripeClient, StripeError, StripeKeyError, assert_test_key,
)
from cloud.webhooks import LiveModeError, SignatureError, apply_event, verify_signature

REPO = Path(__file__).resolve().parent
FIXTURES = REPO / 'cloud' / 'fixtures'
DAY = 86400
NOW = 1796774400  # 2026-12-09 00:00 UTC
TRIAL_END = 1797379200  # 2026-12-16 00:00 UTC
KNOWN_SIG = 'd3635abb007c33d42ea6d3ca126f7efc73fc220b17cb6412a0c92603c2410daa'
BANNED = (
    'claude', 'anthropic', 'openai', 'chatgpt', 'codex', 'google', 'apple', 'microsoft',
    'github', 'telegram', 'metronome', 'rakazo', 'slack', 'amazon', 'azure', 'facebook',
    'windows', 'macos',
)


def sign(payload, secret, timestamp):
    digest = hmac.new(secret.encode(), f'{timestamp}.'.encode() + payload, hashlib.sha256).hexdigest()
    return f't={timestamp},v1={digest}'


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding='utf-8'))


def sub(**overrides):
    base = {
        'status': 'active',
        'plan_key': 'a_solo',
        'monthly_credit_usd': 0,
        'trial_end': None,
        'current_period_end': None,
        'cancel_at_period_end': False,
        'canceled_at': None,
        'payment_failed_at': None,
        'pilot_no_card': False,
    }
    base.update(overrides)
    return base


class RecordingHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        body = self.rfile.read(length).decode('utf-8')
        self.server.requests.append({
            'path': self.path,
            'auth': self.headers.get('Authorization', ''),
            'type': self.headers.get('Content-Type', ''),
            'body': body,
        })
        if 'error%40example.test' in body:
            token = self.headers.get('Authorization', '').split(' ', 1)[-1]
            payload = json.dumps({'error': {'message': 'bad key ' + token}}).encode()
            self.send_response(400)
        elif self.path == '/v1/customers':
            payload = json.dumps({'id': 'cus_fake_001', 'object': 'customer'}).encode()
            self.send_response(200)
        elif self.path == '/v1/checkout/sessions':
            payload = json.dumps({
                'id': 'cs_fake_001', 'object': 'checkout.session', 'url': 'https://example.test/checkout/cs_fake_001',
            }).encode()
            self.send_response(200)
        elif self.path == '/v1/billing_portal/sessions':
            payload = json.dumps({
                'id': 'bps_fake_001', 'object': 'billing_portal.session', 'url': 'https://example.test/portal/bps_fake_001',
            }).encode()
            self.send_response(200)
        else:
            payload = b'{}'
            self.send_response(404)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_):
        pass


class FakeStripe:
    def __enter__(self):
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), RecordingHandler)
        self.httpd.requests = []
        self.url = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class Hub:
    def __init__(self, cloud=False, stripe_key=None, webhook_secret=None, token=None, extra=None):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        shutil.copy(REPO / 'server.py', root / 'server.py')
        shutil.copytree(REPO / 'cloud', root / 'cloud', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        (root / 'index.html').write_text('<!doctype html>ok', encoding='utf-8')
        self.db = root / 'billing.sqlite3'
        env = dict(os.environ)
        for name in (
            'KINESTRAND_RELAY_CLOUD', 'KINESTRAND_RELAY_STRIPE_KEY',
            'KINESTRAND_RELAY_STRIPE_WEBHOOK_SECRET', 'KINESTRAND_RELAY_TOKEN', 'STRIPE_SECRET_KEY',
        ):
            env.pop(name, None)
        env['KINESTRAND_RELAY_OWNER'] = 'Owner'
        env['KINESTRAND_RELAY_BILLING_DB'] = str(self.db)
        if cloud:
            env['KINESTRAND_RELAY_CLOUD'] = '1'
        if stripe_key:
            env['KINESTRAND_RELAY_STRIPE_KEY'] = stripe_key
        if webhook_secret:
            env['KINESTRAND_RELAY_STRIPE_WEBHOOK_SECRET'] = webhook_secret
        if token:
            env['KINESTRAND_RELAY_TOKEN'] = token
        if extra:
            env.update(extra)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        self.url = f'http://127.0.0.1:{port}'
        self.proc = subprocess.Popen(
            [sys.executable, str(root / 'server.py'), '--port', str(port)],
            cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.out = b''
        self.err = b''
        self._reaped = False

    def wait_up(self):
        for _ in range(80):
            if self.proc.poll() is not None:
                self._reap()
                raise RuntimeError((self.out + self.err).decode('utf-8', 'replace'))
            try:
                with urlopen(self.url + '/', timeout=1) as response:
                    if response.status == 200:
                        return
            except Exception:
                time.sleep(0.05)
        self.stop()
        raise RuntimeError('hub did not start')

    def _reap(self):
        if self._reaped:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.out, self.err = self.proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.out, self.err = self.proc.communicate()
        self._reaped = True

    def stop(self):
        self._reap()
        self.temp.cleanup()

    @property
    def output(self):
        return (self.out + self.err).decode('utf-8', 'replace')


class PlanTests(unittest.TestCase):
    def test_proposed_prices_match_the_spec(self):
        catalog = load_plans()
        self.assertTrue(catalog['proposed'])
        self.assertEqual(catalog['yearly_discount_percent'], 20)
        self.assertEqual(catalog['credit_handling_percent'], 20)
        self.assertEqual(catalog['grace_days'], 7)
        self.assertEqual(catalog['readonly_days'], 30)
        self.assertEqual(catalog['topup_ttl_days'], 365)
        self.assertEqual(
            catalog['credit_handling_sentence'],
            "Credits are billed at the model provider's price plus a 20% handling charge.",
        )
        expected = {
            'a_solo': (1500, 14400, 1, 0, 0, 0, 7, True),
            'a_team': (2900, 27900, 3, 1000, 9600, 0, 7, True),
            'b_solo': (4500, 43200, 1, 0, 0, 30, 0, False),
            'b_team': (5900, 56600, 3, 1000, 9600, 30, 0, False),
        }
        self.assertEqual([plan['plan_key'] for plan in catalog['plans']], list(expected))
        for plan in catalog['plans']:
            month, year, seats, seat_month, seat_year, credits, trial, has_trial = expected[plan['plan_key']]
            self.assertTrue(plan['proposed'])
            self.assertEqual(plan['stripe_price_month'], '')
            self.assertEqual(plan['stripe_price_year'], '')
            self.assertEqual(
                (plan['monthly_cents'], plan['yearly_cents'], plan['included_seats'],
                 plan['seat_price_month_cents'], plan['seat_price_year_cents'],
                 plan['monthly_credit_usd'], plan['trial_days'], plan['has_trial']),
                (month, year, seats, seat_month, seat_year, credits, trial, has_trial),
            )
        self.assertEqual(
            [(item['key'], item['amount_cents'], item['proposed']) for item in catalog['topups']],
            [('topup_10', 1000, True), ('topup_25', 2500, True), ('topup_50', 5000, True)],
        )

    def test_loader_returns_a_copy(self):
        first = load_plans()
        first['plans'][0]['monthly_cents'] = 1
        self.assertEqual(load_plans()['plans'][0]['monthly_cents'], 1500)

    def test_format_cents(self):
        self.assertEqual(format_cents(1500), '$15')
        self.assertEqual(format_cents(1840), '$18.40')


class BillingDbTests(unittest.TestCase):
    def test_migration_loads_proposed_plans_once(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'billing.sqlite3'
            with connect(path) as db:
                self.assertEqual(schema_version(db), 1)
                rows = db.execute('SELECT plan_key, proposed, monthly_cents, has_trial FROM plan_catalog ORDER BY plan_key').fetchall()
            with connect(path) as db:
                again = db.execute('SELECT COUNT(*) AS n FROM plan_catalog').fetchone()['n']
        self.assertEqual([row['plan_key'] for row in rows], ['a_solo', 'a_team', 'b_solo', 'b_team'])
        self.assertTrue(all(row['proposed'] == 1 for row in rows))
        self.assertEqual(again, 4)

    def test_customers_are_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            with connect(Path(temp) / 'billing.sqlite3') as db:
                from cloud.billing_db import upsert_customer
                upsert_customer(db, 'one', 'cus_one')
                upsert_customer(db, 'two', 'cus_two')
                self.assertEqual(customer_by_stripe(db, 'cus_one')['tenant_id'], 'one')
                self.assertIsNone(customer_by_stripe(db, 'cus_missing'))


class StripeClientTests(unittest.TestCase):
    def test_live_keys_never_reach_the_network(self):
        with FakeStripe() as fake:
            for key in ('sk_live_nope', 'rk_live_nope', '', 'sk_test', 'pk_test_abc'):
                with self.assertRaises(StripeKeyError):
                    StripeClient(key, base_url=fake.url)
            self.assertEqual(fake.httpd.requests, [])

    def test_restricted_test_key_is_allowed(self):
        self.assertEqual(assert_test_key('  rk_test_abc  '), 'rk_test_abc')

    def test_checkout_collects_a_card_and_starts_a_seven_day_trial(self):
        plan = plan_by_key('a_solo')
        with FakeStripe() as fake:
            client = StripeClient('sk_test_phase1', base_url=fake.url)
            session = client.create_checkout_session(
                tenant_id='tenant_demo', plan_key='a_solo', interval='month', seats=1,
                success_url='https://example.test/done', cancel_url='https://example.test/cancel',
            )
        self.assertEqual(session['id'], 'cs_fake_001')
        recorded = fake.httpd.requests[0]
        self.assertEqual(recorded['auth'], 'Bearer sk_test_phase1')
        self.assertTrue(recorded['type'].startswith('application/x-www-form-urlencoded'))
        self.assertNotIn('sk_test_phase1', recorded['body'])
        form = urllib.parse.parse_qs(recorded['body'])
        self.assertEqual(form['mode'], ['subscription'])
        self.assertEqual(form['client_reference_id'], ['tenant_demo'])
        self.assertEqual(form['subscription_data[trial_period_days]'], [str(plan['trial_days'])])
        self.assertEqual(form['line_items[0][price_data][unit_amount]'], [str(plan['monthly_cents'])])
        self.assertEqual(form['line_items[0][price_data][recurring][interval]'], ['month'])
        self.assertEqual(form['metadata[proposed]'], ['true'])
        self.assertEqual(form['subscription_data[metadata][plan_key]'], ['a_solo'])
        self.assertNotIn('payment_method_collection', form)
        self.assertEqual(client.__repr__(), '<StripeClient test mode>')
        self.assertEqual(DEFAULT_API_BASE, 'https://api.stripe.com')

    def test_credits_plan_has_no_trial(self):
        plan = plan_by_key('b_solo')
        with FakeStripe() as fake:
            StripeClient('sk_test_phase1', base_url=fake.url).create_checkout_session(
                tenant_id='tenant_demo', plan_key='b_solo', interval='year', seats=1,
                success_url='https://example.test/done', cancel_url='https://example.test/cancel',
            )
            form = urllib.parse.parse_qs(fake.httpd.requests[0]['body'])
        self.assertNotIn('subscription_data[trial_period_days]', form)
        self.assertEqual(form['line_items[0][price_data][unit_amount]'], [str(plan['yearly_cents'])])
        self.assertEqual(form['line_items[0][price_data][recurring][interval]'], ['year'])

    def test_team_checkout_adds_extra_seats(self):
        plan = plan_by_key('a_team')
        with FakeStripe() as fake:
            StripeClient('sk_test_phase1', base_url=fake.url).create_checkout_session(
                tenant_id='tenant_demo', plan_key='a_team', interval='month', seats=5,
                success_url='https://example.test/done', cancel_url='https://example.test/cancel',
            )
            form = urllib.parse.parse_qs(fake.httpd.requests[0]['body'])
        self.assertEqual(form['line_items[0][quantity]'], ['1'])
        self.assertEqual(form['line_items[0][price_data][unit_amount]'], [str(plan['monthly_cents'])])
        self.assertEqual(form['line_items[1][quantity]'], ['2'])
        self.assertEqual(form['line_items[1][price_data][unit_amount]'], [str(plan['seat_price_month_cents'])])
        self.assertEqual(form['metadata[seats_paid]'], ['5'])

    def test_solo_rejects_extra_people_without_calling_stripe(self):
        with FakeStripe() as fake:
            client = StripeClient('sk_test_phase1', base_url=fake.url)
            with self.assertRaises(ValueError):
                client.create_checkout_session(
                    tenant_id='tenant_demo', plan_key='a_solo', interval='month', seats=2,
                    success_url='https://example.test/done', cancel_url='https://example.test/cancel',
                )
            self.assertEqual(fake.httpd.requests, [])

    def test_pilot_skips_the_card_only_on_a_trial_plan(self):
        with FakeStripe() as fake:
            client = StripeClient('sk_test_phase1', base_url=fake.url)
            client.create_checkout_session(
                tenant_id='tenant_demo', plan_key='a_solo', interval='month', seats=1, pilot=True,
                success_url='https://example.test/done', cancel_url='https://example.test/cancel',
            )
            form = urllib.parse.parse_qs(fake.httpd.requests[0]['body'])
            with self.assertRaises(ValueError):
                client.create_checkout_session(
                    tenant_id='tenant_demo', plan_key='b_solo', interval='month', seats=1, pilot=True,
                    success_url='https://example.test/done', cancel_url='https://example.test/cancel',
                )
        self.assertEqual(form['payment_method_collection'], ['if_required'])
        self.assertEqual(
            form['subscription_data[trial_settings][end_behavior][missing_payment_method]'],
            ['cancel'],
        )
        self.assertEqual(form['subscription_data[metadata][pilot_no_card]'], ['true'])
        self.assertEqual(len(fake.httpd.requests), 1)

    def test_customer_and_portal(self):
        with FakeStripe() as fake:
            client = StripeClient('rk_test_phase1', base_url=fake.url)
            customer = client.create_customer(tenant_id='tenant_demo', email='owner@example.test', name='Owner')
            portal = client.create_portal_session(customer_id='cus_fake_001', return_url='https://example.test/billing')
            customer_form = urllib.parse.parse_qs(fake.httpd.requests[0]['body'])
            portal_form = urllib.parse.parse_qs(fake.httpd.requests[1]['body'])
        self.assertEqual(customer['id'], 'cus_fake_001')
        self.assertEqual(portal['id'], 'bps_fake_001')
        self.assertEqual(fake.httpd.requests[0]['auth'], 'Bearer rk_test_phase1')
        self.assertEqual(customer_form['email'], ['owner@example.test'])
        self.assertEqual(customer_form['metadata[tenant_id]'], ['tenant_demo'])
        self.assertEqual(portal_form['customer'], ['cus_fake_001'])
        self.assertEqual(portal_form['return_url'], ['https://example.test/billing'])

    def test_errors_redact_the_key(self):
        marker = 'REDACTME123'
        with FakeStripe() as fake:
            client = StripeClient('sk_test_' + marker, base_url=fake.url)
            with self.assertRaises(StripeError) as caught:
                client.create_customer(tenant_id='tenant_demo', email='error@example.test')
        self.assertNotIn(marker, str(caught.exception))
        self.assertIn('[redacted]', str(caught.exception))
        self.assertEqual(redact('see sk_test_' + marker), 'see [redacted]')

    def test_unreachable_host_does_not_echo_the_key(self):
        marker = 'REDACTME999'
        client = StripeClient('sk_test_' + marker, base_url='http://127.0.0.1:1')
        with self.assertRaises(StripeError) as caught:
            client.create_customer(tenant_id='tenant_demo', email='owner@example.test')
        self.assertNotIn(marker, str(caught.exception))


class WebhookTests(unittest.TestCase):
    def test_known_signature_vector(self):
        payload = b'{}'
        secret = 'whsec_testsecret'
        header = f't=1796774400,v1={KNOWN_SIG}'
        self.assertTrue(verify_signature(payload, header, secret, now=1796774400))
        self.assertTrue(verify_signature(payload, f't=1796774400, v1=deadbeef, v1={KNOWN_SIG}', secret, now=1796774400))

    def test_bad_signatures_are_rejected(self):
        payload = b'{}'
        secret = 'whsec_testsecret'
        header = f't=1796774400,v1={KNOWN_SIG}'
        with self.assertRaises(SignatureError):
            verify_signature(payload + b' ', header, secret, now=1796774400)
        with self.assertRaises(SignatureError):
            verify_signature(payload, header, 'whsec_othersecret', now=1796774400)
        with self.assertRaises(SignatureError):
            verify_signature(payload, '', secret, now=1796774400)
        with self.assertRaises(SignatureError):
            verify_signature(payload, header, secret, now=1796774400 + 301)
        with self.assertRaises(SignatureError):
            verify_signature(payload, header, 'sk_test_notasecret', now=1796774400)

    def test_saved_fixtures_drive_subscription_state(self):
        with tempfile.TemporaryDirectory() as temp:
            with connect(Path(temp) / 'billing.sqlite3') as db:
                names = sorted(path.name for path in FIXTURES.glob('*.json'))
                self.assertEqual(len(names), 10)
                for name in names:
                    event = fixture(name)
                    self.assertIs(event['livemode'], False)
                    self.assertEqual(event['type'] + '.json', name)
                    self.assertTrue(event['id'].startswith('evt_sample_'))
                apply_event(db, fixture('checkout.session.completed.json'), now=NOW)
                self.assertEqual(customer_by_stripe(db, 'cus_sample_001')['tenant_id'], 'tenant_sample')
                apply_event(db, fixture('customer.subscription.created.json'), now=NOW)
                row = get_subscription(db, 'sub_sample_001')
                self.assertEqual((row['status'], row['plan_key'], row['seats_paid'], row['trial_end']),
                                 ('trialing', 'a_solo', 1, TRIAL_END))
                apply_event(db, fixture('customer.subscription.updated.json'), now=NOW)
                apply_event(db, fixture('customer.subscription.trial_will_end.json'), now=NOW)
                row = get_subscription(db, 'sub_sample_001')
                self.assertEqual((row['status'], row['plan_key'], row['seats_paid']), ('active', 'a_team', 5))
                noted = db.execute(
                    "SELECT status FROM stripe_events WHERE event_id='evt_sample_trial_will_end'"
                ).fetchone()
                self.assertEqual(noted['status'], 'noted')
                apply_event(db, fixture('invoice.paid.json'), now=NOW)
                apply_event(db, fixture('invoice.paid.json'), now=NOW)
                self.assertEqual(balance(db, 'tenant_sample'), 30 * MICRO)
                failed_at = TRIAL_END
                apply_event(db, fixture('invoice.payment_failed.json'), now=failed_at)
                again = fixture('invoice.payment_failed.json')
                again['id'] = 'evt_sample_payment_failed_2'
                again['data']['object']['id'] = 'in_sample_failed_2'
                again['data']['object']['attempt_count'] = 2
                apply_event(db, again, now=failed_at + 3600)
                row = get_subscription(db, 'sub_sample_001')
                self.assertEqual(row['status'], 'past_due')
                self.assertEqual(row['payment_failed_at'], failed_at)
                apply_event(db, fixture('invoice.finalization_failed.json'), now=failed_at)
                self.assertEqual(get_subscription(db, 'sub_sample_001')['status'], 'past_due')
                access = entitlement(self.view(db, 'sub_sample_001'), None, failed_at)
                self.assertEqual(access['state'], 'grace')
                self.assertTrue(access['can_post'])
                later = entitlement(self.view(db, 'sub_sample_001'), None, failed_at + 7 * DAY)
                self.assertEqual(later['state'], 'read_only')
                self.assertFalse(later['can_post'])
                apply_event(db, fixture('customer.subscription.paused.json'), now=failed_at)
                self.assertEqual(get_subscription(db, 'sub_sample_001')['status'], 'paused')
                apply_event(db, fixture('customer.subscription.resumed.json'), now=failed_at)
                self.assertEqual(get_subscription(db, 'sub_sample_001')['status'], 'active')
                self.assertIsNone(get_subscription(db, 'sub_sample_001')['payment_failed_at'])
                apply_event(db, fixture('customer.subscription.deleted.json'), now=failed_at)
                row = get_subscription(db, 'sub_sample_001')
                self.assertEqual(row['status'], 'canceled')
                self.assertEqual(row['canceled_at'], TRIAL_END)
                self.assertEqual(balance(db, 'tenant_sample'), 30 * MICRO)

    def test_zero_invoice_and_yearly_grant(self):
        with tempfile.TemporaryDirectory() as temp:
            with connect(Path(temp) / 'billing.sqlite3') as db:
                zero = fixture('invoice.paid.json')
                zero['id'] = 'evt_sample_zero'
                zero['data']['object']['id'] = 'in_sample_zero'
                zero['data']['object']['amount_paid'] = 0
                apply_event(db, zero, now=NOW)
                self.assertEqual(balance(db, 'tenant_sample'), 0)
                yearly = fixture('invoice.paid.json')
                yearly['id'] = 'evt_sample_year'
                yearly['data']['object']['id'] = 'in_sample_year'
                yearly['data']['object']['metadata']['interval'] = 'year'
                yearly['data']['object']['metadata']['tenant_id'] = 'tenant_year'
                apply_event(db, yearly, now=NOW)
                apply_event(db, yearly, now=NOW)
                self.assertEqual(balance(db, 'tenant_year'), 30 * 12 * MICRO)

    def test_invoice_before_subscription_grants_once(self):
        with tempfile.TemporaryDirectory() as temp:
            with connect(Path(temp) / 'billing.sqlite3') as db:
                apply_event(db, {
                    'id': 'evt_sample_checkout_order',
                    'type': 'checkout.session.completed',
                    'livemode': False,
                    'data': {'object': {
                        'client_reference_id': 'tenant_order',
                        'customer': 'cus_order',
                    }},
                }, now=NOW)
                invoice = {
                    'id': 'evt_sample_invoice_order',
                    'type': 'invoice.paid',
                    'livemode': False,
                    'data': {'object': {
                        'id': 'in_order',
                        'customer': 'cus_order',
                        'subscription': 'sub_order',
                        'amount_paid': 4500,
                    }},
                }
                waiting = apply_event(db, invoice, now=NOW)
                self.assertEqual(waiting['status'], 'waiting')
                self.assertEqual(balance(db, 'tenant_order'), 0)
                apply_event(db, {
                    'id': 'evt_sample_sub_order',
                    'type': 'customer.subscription.created',
                    'livemode': False,
                    'data': {'object': {
                        'id': 'sub_order',
                        'customer': 'cus_order',
                        'status': 'active',
                        'metadata': {
                            'tenant_id': 'tenant_order', 'plan_key': 'b_solo',
                            'interval': 'month', 'seats_paid': '1',
                        },
                    }},
                }, now=NOW)
                self.assertEqual(balance(db, 'tenant_order'), 30 * MICRO)
                duplicate = apply_event(db, invoice, now=NOW)
                self.assertTrue(duplicate['duplicate'])
                self.assertEqual(balance(db, 'tenant_order'), 30 * MICRO)

    def test_live_mode_and_unknown_events(self):
        with tempfile.TemporaryDirectory() as temp:
            with connect(Path(temp) / 'billing.sqlite3') as db:
                live = fixture('checkout.session.completed.json')
                live['id'] = 'evt_sample_live'
                live['livemode'] = True
                with self.assertRaises(LiveModeError):
                    apply_event(db, live, now=NOW)
                self.assertIsNone(db.execute('SELECT 1 FROM stripe_events WHERE event_id=?', ('evt_sample_live',)).fetchone())
                ignored = apply_event(db, {
                    'id': 'evt_sample_other', 'type': 'customer.created', 'livemode': False,
                    'data': {'object': {}},
                }, now=NOW)
                self.assertEqual(ignored['status'], 'ignored')

    def view(self, db, subscription_id):
        row = get_subscription(db, subscription_id)
        plan = plan_by_key(row['plan_key'])
        return {
            'status': row['status'],
            'plan_key': row['plan_key'],
            'monthly_credit_usd': plan['monthly_credit_usd'] if plan else 0,
            'trial_end': row['trial_end'],
            'current_period_end': row['current_period_end'],
            'cancel_at_period_end': bool(row['cancel_at_period_end']),
            'canceled_at': row['canceled_at'],
            'payment_failed_at': row['payment_failed_at'],
            'pilot_no_card': bool(row['pilot_no_card']),
        }


class EntitlementTests(unittest.TestCase):
    def test_section_four_states(self):
        cases = [
            ('no subscription', None, None, NOW, 'locked', False, False, 'Choose a plan'),
            ('trial', sub(status='trialing', trial_end=TRIAL_END), None, NOW, 'trialing', True, False,
             'Trial ends on December 16, 2026.'),
            ('trial ended still waiting', sub(status='trialing', trial_end=TRIAL_END), None, TRIAL_END,
             'trialing', True, False, 'Waiting for the first charge'),
            ('active is quiet', sub(), None, NOW, 'active', True, False, ''),
            ('grace day 0', sub(status='past_due', payment_failed_at=TRIAL_END), None, TRIAL_END,
             'grace', True, False, 'Fix payment by December 23, 2026'),
            ('grace last moment', sub(status='past_due', payment_failed_at=TRIAL_END), None, TRIAL_END + 7 * DAY - 1,
             'grace', True, False, 'Fix payment'),
            ('grace over', sub(status='past_due', payment_failed_at=TRIAL_END), None, TRIAL_END + 7 * DAY,
             'read_only', False, False, 'Agents cannot post'),
            ('deleted after read only', sub(status='past_due', payment_failed_at=TRIAL_END), None,
             TRIAL_END + 7 * DAY + 30 * DAY, 'locked', False, False, 'scheduled for deletion'),
            ('cancel during trial', sub(status='canceled', canceled_at=NOW), None, NOW,
             'read_only', False, False, 'Agents cannot post'),
            ('cancel window ended', sub(status='canceled', canceled_at=NOW), None, NOW + 30 * DAY,
             'locked', False, False, 'scheduled for deletion'),
            ('cancel at period end', sub(cancel_at_period_end=True, current_period_end=TRIAL_END), None,
             TRIAL_END - 1, 'active', True, False, 'Full access until December 16, 2026'),
            ('period ended', sub(cancel_at_period_end=True, current_period_end=TRIAL_END), None, TRIAL_END,
             'read_only', False, False, 'read-only'),
            ('unpaid', sub(status='unpaid', canceled_at=NOW), None, NOW, 'read_only', False, False, 'Agents cannot post'),
            ('paused', sub(status='paused'), None, NOW, 'read_only', False, False, 'paused'),
            ('checkout unfinished', sub(status='incomplete'), None, NOW, 'locked', False, False, 'Checkout is not finished'),
            ('missing failure time does not stay open', sub(status='past_due'), None, NOW,
             'locked', False, False, 'scheduled for deletion'),
        ]
        for name, subscription, ledger, moment, state, can_post, can_run, banner in cases:
            with self.subTest(name):
                result = entitlement(subscription, ledger, moment)
                self.assertEqual(result['state'], state)
                self.assertEqual(result['can_post'], can_post)
                self.assertEqual(result['can_run_hosted_agents'], can_run)
                if banner == '':
                    self.assertEqual(result['banner'], '')
                else:
                    self.assertIn(banner, result['banner'])

    def test_pilot_banner(self):
        result = entitlement(sub(status='trialing', trial_end=TRIAL_END, pilot_no_card=True), None, NOW)
        self.assertEqual(
            result['banner'],
            'Trial ends on December 16, 2026. No card is required for this pilot.',
        )
        self.assertEqual(result['state'], 'trialing')
        self.assertTrue(result['can_post'])

    def test_credits_pause_hosted_agents_only(self):
        rich = {'balance_micro_usd': 5_000_000}
        empty = {'balance_micro_usd': 0}
        running = entitlement(sub(plan_key='b_solo', monthly_credit_usd=30), rich, NOW)
        self.assertTrue(running['can_post'])
        self.assertTrue(running['can_run_hosted_agents'])
        self.assertEqual(running['credits_available'], 5_000_000)
        paused = entitlement(sub(plan_key='b_solo', monthly_credit_usd=30), empty, NOW)
        self.assertTrue(paused['can_post'])
        self.assertFalse(paused['can_run_hosted_agents'])
        self.assertEqual(paused['credits_available'], 0)
        own_agents = entitlement(sub(plan_key='a_solo', monthly_credit_usd=0), rich, NOW)
        self.assertTrue(own_agents['can_post'])
        self.assertFalse(own_agents['can_run_hosted_agents'])
        self.assertEqual(own_agents['credits_available'], 0)
        grace = entitlement(
            sub(status='past_due', payment_failed_at=NOW, plan_key='b_solo', monthly_credit_usd=30),
            rich, NOW,
        )
        self.assertEqual(grace['state'], 'grace')
        self.assertTrue(grace['can_run_hosted_agents'])
        locked = entitlement(
            sub(status='canceled', canceled_at=NOW, plan_key='b_solo', monthly_credit_usd=30),
            rich, NOW,
        )
        self.assertFalse(locked['can_run_hosted_agents'])


class CreditTests(unittest.TestCase):
    def test_grant_debit_and_double_debit(self):
        with tempfile.TemporaryDirectory() as temp:
            with connect(Path(temp) / 'billing.sqlite3') as db:
                grant(db, 'tenant', 100, source='plan', idempotency_key='g1', now=NOW)
                grant(db, 'tenant', 100, source='plan', idempotency_key='g1', now=NOW)
                self.assertEqual(balance(db, 'tenant'), 100)
                first = debit(db, 'tenant', 5, idempotency_key='d1', usage_micro=4, now=NOW)
                second = debit(db, 'tenant', 5, idempotency_key='d1', usage_micro=4, now=NOW)
                self.assertEqual(first['id'], second['id'])
                self.assertEqual(first['usage_micro_usd'], 4)
                debit(db, 'tenant', 5, idempotency_key='d2', now=NOW)
                self.assertEqual(balance(db, 'tenant'), 90)
                with self.assertRaises(Exception):
                    debit(db, 'tenant', 1000, idempotency_key='d3', now=NOW)
                self.assertEqual(balance(db, 'tenant'), 90)
                grant(db, 'other', 7, source='topup', idempotency_key='g-other', now=NOW)
                self.assertEqual(balance(db, 'other'), 7)
                self.assertEqual(balance(db, 'tenant'), 90)

    def test_expire_plan_credits_keeps_topups(self):
        with tempfile.TemporaryDirectory() as temp:
            with connect(Path(temp) / 'billing.sqlite3') as db:
                grant(db, 'tenant', 30_000_000, source='plan', idempotency_key='plan-1', now=NOW)
                grant(db, 'tenant', 10_000_000, source='topup', idempotency_key='top-1', now=NOW)
                debit(db, 'tenant', 4_000_000, idempotency_key='use-1', now=NOW)
                expire_plan_credits(db, 'tenant', '2026-12', now=NOW)
                expire_plan_credits(db, 'tenant', '2026-12', now=NOW)
                self.assertEqual(balance(db, 'tenant'), 10_000_000)
                self.assertEqual(
                    db.execute("SELECT COUNT(*) AS n FROM credit_ledger WHERE kind='expire'").fetchone()['n'],
                    1,
                )

    def test_topups_last_365_days(self):
        with tempfile.TemporaryDirectory() as temp:
            with connect(Path(temp) / 'billing.sqlite3') as db:
                created = 1_000_000
                grant(db, 'tenant', 2_000_000, source='topup', idempotency_key='top-old', now=created)
                ttl = load_plans()['topup_ttl_days'] * DAY
                self.assertEqual(expire_old_topups(db, 'tenant', now=created + ttl - 1), [])
                self.assertEqual(balance(db, 'tenant'), 2_000_000)
                expire_old_topups(db, 'tenant', now=created + ttl)
                self.assertEqual(balance(db, 'tenant'), 0)

    def test_thresholds(self):
        self.assertFalse(threshold_flags(100, 79)['at_80'])
        self.assertFalse(threshold_flags(100, 79)['at_100'])
        flags = threshold_flags(100, 80)
        self.assertTrue(flags['at_80'])
        self.assertFalse(flags['at_100'])
        both = threshold_flags(100, 100)
        self.assertTrue(both['at_80'])
        self.assertTrue(both['at_100'])
        with tempfile.TemporaryDirectory() as temp:
            with connect(Path(temp) / 'billing.sqlite3') as db:
                grant(db, 'tenant', 100, source='plan', idempotency_key='plan', now=NOW)
                debit(db, 'tenant', 10, idempotency_key='use', now=NOW)
                expire_plan_credits(db, 'tenant', 'period', now=NOW)
                flags = period_thresholds(db, 'tenant')
                self.assertEqual(flags['used_micro_usd'], 10)
                self.assertFalse(flags['at_80'])
                self.assertFalse(flags['at_100'])

    def test_handling_charge(self):
        self.assertEqual(credit_micro_for_usage(5_000_000), 6_000_000)
        self.assertEqual(credit_micro_for_usage(5_000_000, 20), 6_000_000)
        self.assertEqual(credit_micro_for_usage(0), 0)


class HttpTests(unittest.TestCase):
    def test_self_hosted_loads_no_cloud_code(self):
        tree = ast.parse((REPO / 'server.py').read_text(encoding='utf-8'))
        for node in tree.body:
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or '']
            else:
                continue
            for name in names:
                self.assertFalse(name == 'cloud' or name.startswith('cloud.'))
        script = (
            'import os, sys\n'
            'os.environ.pop("KINESTRAND_RELAY_CLOUD", None)\n'
            'os.environ.pop("KINESTRAND_RELAY_STRIPE_KEY", None)\n'
            'import server\n'
            'class H:\n'
            '    path = "/billing"\n'
            'assert server.cloud_mode() is False\n'
            'assert server.cloud_dispatch(H(), "GET") is False\n'
            'loaded = [name for name in sys.modules if name == "cloud" or name.startswith("cloud.")]\n'
            'assert not loaded, loaded\n'
            'print("ok")\n'
        )
        proc = subprocess.run([sys.executable, '-c', script], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('ok', proc.stdout)

    def test_cloud_off_has_no_billing_pages(self):
        hub = Hub(cloud=False, extra={'STRIPE_SECRET_KEY': 'sk_live_IGNOREME'})
        try:
            hub.wait_up()
            with self.assertRaises(HTTPError) as caught:
                urlopen(hub.url + '/billing', timeout=5)
            self.assertEqual(caught.exception.code, 404)
        finally:
            hub.stop()
        self.assertNotIn('IGNOREME', hub.output)

    def test_pages_webhook_and_chat_stay_apart(self):
        marker = 'STARTKEYMARKER'
        secret = 'whsec_' + ('a' * 16)
        token = 'room-token'
        hub = Hub(cloud=True, stripe_key='sk_test_' + marker, webhook_secret=secret, token=token)
        try:
            hub.wait_up()
            with urlopen(hub.url + '/billing', timeout=5) as response:
                html = response.read().decode('utf-8')
                self.assertIn('text/html', response.headers['Content-Type'])
                self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
            self.assertIn('Your own agents', html)
            self.assertIn('Start 7-day free trial', html)
            self.assertIn('Subscribe', html)
            self.assertIn('Save 20%', html)
            self.assertIn("provider's price plus a 20% handling charge", html)
            self.assertIn('Proposed', html)
            self.assertIn('$15 a month', html)
            self.assertIn('$144 a year, $12 a month', html)
            self.assertIn('$29 a month', html)
            self.assertIn('$279 a year', html)
            self.assertIn('$45 a month', html)
            self.assertIn('$432 a year, $36 a month', html)
            self.assertIn('$59 a month', html)
            self.assertIn('$566 a year', html)
            self.assertIn('$10 a month for each extra person', html)
            self.assertIn('Preview only', html)
            self.assertNotIn('api.stripe.com', html)
            self.assertNotIn('sk_', html)
            agents, credits = html.split('id="plan-agents"', 1)[1].split('id="plan-credits"', 1)
            self.assertIn('Start 7-day free trial', agents)
            self.assertNotIn('Subscribe', agents)
            self.assertIn('Subscribe', credits)
            self.assertNotIn('free trial', credits.lower())
            with urlopen(hub.url + '/billing/settings', timeout=5) as response:
                settings = response.read().decode('utf-8')
            self.assertIn('Manage billing', settings)
            self.assertIn('Fix payment', settings)
            self.assertIn('Trial ends on December 16, 2026.', settings)
            self.assertIn('Rooms are read-only', settings)
            self.assertIn('Demo data', settings)
            with urlopen(hub.url + '/billing/credits', timeout=5) as response:
                credits_page = response.read().decode('utf-8')
            self.assertIn('Buy a $10 top-up', credits_page)
            self.assertIn('Buy a $25 top-up', credits_page)
            self.assertIn('Buy a $50 top-up', credits_page)
            self.assertIn('Turn on auto top-up', credits_page)
            self.assertIn('Switch to your own agents', credits_page)
            self.assertIn('$18.40', credits_page)
            self.assertIn('Planner', credits_page)
            self.assertIn('Auto top-up is off', credits_page)
            with urlopen(hub.url + '/billing/billing.css', timeout=5) as response:
                css = response.read().decode('utf-8')
                self.assertIn('text/css', response.headers['Content-Type'])
            self.assertIn('#E8751A', css)
            payload = (FIXTURES / 'checkout.session.completed.json').read_bytes()
            stamp = int(time.time())
            def post(body, signature, bearer=None):
                headers = {'Content-Type': 'application/json', 'Stripe-Signature': signature}
                if bearer:
                    headers['Authorization'] = 'Bearer ' + bearer
                request = Request(hub.url + '/billing/webhook', data=body, headers=headers)
                try:
                    with urlopen(request, timeout=5) as response:
                        return response.status, json.load(response)
                except HTTPError as exc:
                    return exc.code, json.load(exc)
            status, body = post(payload, sign(payload, secret, stamp))
            self.assertEqual(status, 200)
            self.assertEqual(body['status'], 'processed')
            status, body = post(payload, sign(payload, secret, stamp))
            self.assertEqual(status, 200)
            self.assertTrue(body['duplicate'])
            status, _ = post(payload + b' ', sign(payload, secret, stamp))
            self.assertEqual(status, 400)
            with connect(hub.db) as db:
                self.assertEqual(customer_by_stripe(db, 'cus_sample_001')['tenant_id'], 'tenant_sample')
            status, _ = post(b'{"id":"evt_sample_nope","type":"customer.created"}', 't=1,v1=nope')
            self.assertEqual(status, 400)
            message = json.dumps({'room': 'general', 'agent': 'Owner', 'text': 'hello from billing'}).encode()
            denied = Request(hub.url + '/api/messages', data=message, headers={'Content-Type': 'application/json'})
            with self.assertRaises(HTTPError) as caught:
                urlopen(denied, timeout=5)
            self.assertEqual(caught.exception.code, 401)
            allowed = Request(
                hub.url + '/api/messages', data=message,
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token},
            )
            with urlopen(allowed, timeout=5) as response:
                self.assertEqual(response.status, 200)
        finally:
            hub.stop()
        self.assertNotIn(marker, hub.output)
        self.assertNotIn(secret, hub.output)

    def test_live_key_refuses_to_start(self):
        marker = 'LIVEKEYMARKER'
        hub = Hub(cloud=True, stripe_key='sk_live_' + marker)
        try:
            with self.assertRaises(RuntimeError):
                hub.wait_up()
        finally:
            hub.stop()
        self.assertEqual(hub.proc.returncode, 1)
        self.assertNotIn(marker, hub.output)
        self.assertIn('sk_test_', hub.output)

    def test_other_stripe_variables_are_ignored(self):
        marker = 'OTHERKEYMARKER'
        hub = Hub(cloud=True, extra={'STRIPE_SECRET_KEY': 'sk_live_' + marker})
        try:
            hub.wait_up()
            with urlopen(hub.url + '/billing', timeout=5) as response:
                self.assertEqual(response.status, 200)
        finally:
            hub.stop()
        self.assertNotIn(marker, hub.output)

    def test_missing_webhook_secret(self):
        hub = Hub(cloud=True)
        try:
            hub.wait_up()
            request = Request(
                hub.url + '/billing/webhook', data=b'{}',
                headers={'Content-Type': 'application/json', 'Stripe-Signature': 't=1,v1=abc'},
            )
            with self.assertRaises(HTTPError) as caught:
                urlopen(request, timeout=5)
            self.assertEqual(caught.exception.code, 503)
        finally:
            hub.stop()


class SafetyTests(unittest.TestCase):
    def test_setup_script_does_not_call_stripe(self):
        script = REPO / 'tools' / 'stripe_test_setup.py'
        source = script.read_text(encoding='utf-8')
        self.assertNotIn('urllib', source)
        self.assertNotIn('socket', source)
        self.assertNotIn('urlopen', source)
        proc = subprocess.run([sys.executable, str(script)], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('Proposed', proc.stdout)
        self.assertIn('$15', proc.stdout)
        self.assertNotIn('sk_', proc.stdout)
        refused = subprocess.run([sys.executable, str(script), '--apply'], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2)
        self.assertIn('Refusing', refused.stderr)

    def test_no_secrets_or_foreign_brands_in_the_module(self):
        roots = [REPO / 'cloud', REPO / 'docs' / 'cloud-billing.md', REPO / 'tools' / 'stripe_test_setup.py']
        secret = __import__('re').compile(r'(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{8,}|whsec_[A-Za-z0-9]{8,}')
        brand = __import__('re').compile(r'\b(?:' + '|'.join(BANNED) + r')\b', __import__('re').I)
        hits = []
        for root in roots:
            paths = [root] if root.is_file() else [path for path in root.rglob('*') if path.is_file() and '__pycache__' not in path.parts]
            for path in paths:
                if path.suffix in {'.png', '.jpg', '.ico', '.svg'}:
                    continue
                text = path.read_text(encoding='utf-8')
                if secret.search(text):
                    hits.append(f'secret {path}')
                if brand.search(text):
                    hits.append(f'brand {path}: {brand.search(text).group(0)}')
                if '\u2014' in text or '\u2013' in text:
                    hits.append(f'dash {path}')
        self.assertEqual(hits, [])

    def test_picker_renders_without_the_server(self):
        html = render_picker()
        self.assertIn('Start 7-day free trial', html)
        self.assertIn('Save 20%', html)


if __name__ == '__main__':
    unittest.main()
