"""Run with python -m tools.checkout_demo. Loopback only, fresh in-memory ledger per example."""
import hashlib
import hmac
import json
import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from cloud import billing_db, credits, webhooks
from cloud.entitlements import entitlement
from cloud.pages import read_page, render_picker
from cloud.plans import format_cents, plan_by_key
from cloud.stripe_client import StripeClient

FIXTURES = Path(__file__).resolve().parents[1] / 'cloud' / 'fixtures'


class OfflineCheckout(StripeClient):
    def _post(self, path, form):
        if path != '/v1/checkout/sessions':
            raise ValueError('Only simulated checkout is supported')
        return form


def checkout(key, interval):
    plan = plan_by_key(key)
    if not plan or interval not in ('month', 'year'):
        raise ValueError('Choose a listed plan and billing period.')
    return OfflineCheckout('sk_test_' + secrets.token_hex(16)).create_checkout_session(
        tenant_id='tenant_sample', plan_key=key, interval=interval, seats=plan['included_seats'],
        success_url='http://127.0.0.1/billing/settings', cancel_url='http://127.0.0.1/billing',
    )


def simulate(key, interval):
    form = checkout(key, interval)
    now = int(time.time())
    secret = 'whsec_' + secrets.token_hex(24)
    trial = form['subscription_data'].get('trial_period_days', 0)
    amount = 0 if trial else plan_by_key(key)[interval + 'ly_cents']
    with billing_db.connect(':memory:') as conn:
        for name in ('checkout.session.completed', 'customer.subscription.created', 'invoice.paid'):
            event = json.loads((FIXTURES / (name + '.json')).read_text(encoding='utf-8'))
            event['created'] = now
            obj = event['data']['object']
            obj['metadata'] = form['metadata']
            if name == 'customer.subscription.created':
                obj['status'] = 'trialing' if trial else 'active'
                obj['trial_end'] = now + trial * 86400 if trial else None
                days = trial or (365 if interval == 'year' else 30)
                obj['current_period_end'] = now + days * 86400
                obj['items']['data'][0]['price']['recurring']['interval'] = interval
            if name == 'invoice.paid':
                obj['amount_paid'] = amount
                obj['billing_reason'] = 'subscription_create'
            payload = json.dumps(event).encode()
            digest = hmac.new(secret.encode(), str(now).encode() + b'.' + payload, hashlib.sha256)
            webhooks.verify_signature(payload, f't={now},v1={digest.hexdigest()}', secret)
            webhooks.apply_event(conn, event)
        duplicate = webhooks.apply_event(conn, event)['duplicate']
        sub = dict(billing_db.get_subscription(conn, 'sub_sample_001'))
        access = entitlement(sub, credits.summary(conn, 'tenant_sample'), now)
        return dict(access, amount=format_cents(amount), duplicate=duplicate)


class Demo(BaseHTTPRequestHandler):
    def respond(self, body, mime='text/html', status=200):
        data = body.encode()
        self.send_response(status)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ('/', '/billing'):
            self.respond(render_picker(demo=True))
        elif self.path == '/billing/billing.css':
            self.respond(read_page('billing.css'), 'text/css')
        elif self.path in ('/billing/settings', '/billing/credits'):
            self.respond(read_page(self.path.split('/')[-1] + '.html'))
        else:
            self.send_error(404)

    def do_POST(self):
        origin = 'http://127.0.0.1:' + str(self.server.server_port)
        if self.path != '/simulate' or self.headers.get('Origin') != origin:
            self.send_error(403)
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 512:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            result = simulate(data['plan'], data['interval'])
        except (ValueError, TypeError, KeyError):
            self.send_error(400)
            return
        self.respond(json.dumps(result), 'application/json')


if __name__ == '__main__':
    with HTTPServer(('127.0.0.1', 18765), Demo) as server:
        print('Local simulation at http://127.0.0.1:18765/billing', flush=True)
        server.serve_forever()
