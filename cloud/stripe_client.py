# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Stripe REST calls using urllib. Test keys only. No card numbers.

Checkout collects a card by default. Plans with a trial send
subscription_data[trial_period_days]. Pilot mode is the only path that
skips the card, and only for a plan that has a trial.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from cloud.plans import load_plans, plan_by_key
from cloud.redact import redact

DEFAULT_API_BASE = 'https://api.stripe.com'


class StripeKeyError(Exception):
    """The configured key is missing or is not a test key."""


class StripeError(Exception):
    """A billing call failed. The message has already been redacted."""


def configured_secret_key():
    """Relay's own key variable. Other Stripe variables in the environment are ignored."""
    return os.environ.get('KINESTRAND_RELAY_STRIPE_KEY', '').strip()


def assert_test_key(key):
    if not isinstance(key, str):
        raise StripeKeyError('Refusing to start: the Stripe key must begin with sk_test_ or rk_test_.')
    key = key.strip()
    if key.startswith('sk_test_') or key.startswith('rk_test_'):
        return key
    raise StripeKeyError('Refusing to start: the Stripe key must begin with sk_test_ or rk_test_.')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _flatten(value, prefix=''):
    items = []
    if isinstance(value, dict):
        for key, item in value.items():
            name = f'{prefix}[{key}]' if prefix else str(key)
            items.extend(_flatten(item, name))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            items.extend(_flatten(item, f'{prefix}[{index}]'))
    elif isinstance(value, bool):
        items.append((prefix, 'true' if value else 'false'))
    elif value is None:
        return items
    else:
        items.append((prefix, str(value)))
    return items


def _http_url(value, label):
    parsed = urllib.parse.urlparse(value or '')
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise ValueError(f'{label} must start with http:// or https://')
    return value


class StripeClient:
    def __init__(self, api_key, base_url=DEFAULT_API_BASE):
        self.api_key = assert_test_key(api_key)
        self.base_url = (base_url or DEFAULT_API_BASE).rstrip('/')
        self._opener = urllib.request.build_opener(_NoRedirect)

    def __repr__(self):
        return '<StripeClient test mode>'

    def create_customer(self, *, tenant_id, email, name=None):
        tenant_id = _label(tenant_id, 'Tenant')
        email = _email(email)
        form = {
            'email': email,
            'metadata': {'tenant_id': tenant_id, 'proposed': 'true'},
        }
        if name:
            if not isinstance(name, str) or len(name.strip()) > 200:
                raise ValueError('Name must be a string up to 200 characters')
            form['name'] = name.strip()
        return self._post('/v1/customers', form)

    def create_checkout_session(
        self, *, tenant_id, plan_key, interval, seats, success_url, cancel_url, pilot=False, customer_id=None,
    ):
        tenant_id = _label(tenant_id, 'Tenant')
        plan = plan_by_key(plan_key)
        if not plan:
            raise ValueError('Unknown plan')
        if interval not in ('month', 'year'):
            raise ValueError('Interval must be month or year')
        if isinstance(seats, bool) or not isinstance(seats, int) or not 1 <= seats <= 500:
            raise ValueError('Seats must be from 1 to 500')
        extra = seats - plan['included_seats']
        if extra < 0:
            raise ValueError('Seats are below the number included in the plan')
        seat_cents = plan['seat_price_month_cents'] if interval == 'month' else plan['seat_price_year_cents']
        if extra and seat_cents <= 0:
            raise ValueError('This plan does not add extra people')
        if pilot and not plan['has_trial']:
            raise ValueError('Pilot mode is only for a plan with a trial')
        success_url = _http_url(success_url, 'Success URL')
        cancel_url = _http_url(cancel_url, 'Cancel URL')

        meta = {
            'tenant_id': tenant_id,
            'plan_key': plan['plan_key'],
            'interval': interval,
            'seats_paid': str(seats),
            'proposed': 'true' if plan['proposed'] else 'false',
        }
        if pilot:
            meta['pilot_no_card'] = 'true'
        form = {
            'mode': 'subscription',
            'client_reference_id': tenant_id,
            'success_url': success_url,
            'cancel_url': cancel_url,
            'line_items': [_price_line(plan, interval, 1, seat=False)],
            'metadata': meta,
            'subscription_data': {'metadata': dict(meta)},
        }
        if extra:
            form['line_items'].append(_price_line(plan, interval, extra, seat=True))
        if customer_id:
            form['customer'] = _label(customer_id, 'Customer')
        if plan['has_trial']:
            form['subscription_data']['trial_period_days'] = plan['trial_days']
            if pilot:
                form['payment_method_collection'] = 'if_required'
                form['subscription_data']['trial_settings'] = {
                    'end_behavior': {'missing_payment_method': 'cancel'},
                }
        return self._post('/v1/checkout/sessions', form)

    def create_portal_session(self, *, customer_id, return_url):
        form = {
            'customer': _label(customer_id, 'Customer'),
            'return_url': _http_url(return_url, 'Return URL'),
        }
        return self._post('/v1/billing_portal/sessions', form)

    def _post(self, path, form):
        body = urllib.parse.urlencode(_flatten(form)).encode('utf-8')
        request = urllib.request.Request(
            self.base_url + path,
            data=body,
            method='POST',
            headers={
                'Authorization': 'Bearer ' + self.api_key,
                'Content-Type': 'application/x-www-form-urlencoded',
            },
        )
        try:
            with self._opener.open(request, timeout=20) as response:
                payload = response.read().decode('utf-8')
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode('utf-8', 'replace')
            raise StripeError(redact(f'Billing request failed ({exc.code}): {detail}')) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise StripeError('The billing service could not be reached') from None
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            raise StripeError('The billing service returned a response that was not JSON') from None


def _price_line(plan, interval, quantity, seat):
    if seat:
        cents = plan['seat_price_month_cents'] if interval == 'month' else plan['seat_price_year_cents']
        price_id = plan['stripe_seat_price_month'] if interval == 'month' else plan['stripe_seat_price_year']
        product = 'Relay Cloud: extra person'
    else:
        cents = plan['monthly_cents'] if interval == 'month' else plan['yearly_cents']
        price_id = plan['stripe_price_month'] if interval == 'month' else plan['stripe_price_year']
        product = f"Relay Cloud: {plan['name']} ({plan['tier']})"
    line = {'quantity': quantity}
    if price_id:
        line['price'] = price_id
    else:
        line['price_data'] = {
            'currency': load_plans()['currency'],
            'unit_amount': cents,
            'recurring': {'interval': interval},
            'product_data': {'name': product},
        }
    return line


def _label(value, label):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 120:
        raise ValueError(f'{label} must be a string up to 120 characters')
    return value.strip()


def _email(value):
    if not isinstance(value, str):
        raise ValueError('Email is required')
    email = value.strip()
    if not email or '@' not in email or ' ' in email or len(email) > 200:
        raise ValueError('Email is required')
    return email
