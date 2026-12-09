# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Load proposed plan prices from cloud/plans.json. Prices are data, not code."""
import copy
import json
from pathlib import Path

PLANS_PATH = Path(__file__).resolve().parent / 'plans.json'

_CACHE = None

_PLAN_FIELDS = (
    'plan_key', 'name', 'tier', 'family', 'monthly_cents', 'yearly_cents', 'included_seats',
    'seat_price_month_cents', 'seat_price_year_cents', 'stripe_price_month', 'stripe_price_year',
    'stripe_seat_price_month', 'stripe_seat_price_year', 'monthly_credit_usd', 'trial_days',
    'has_trial', 'proposed', 'summary', 'features',
)


class PlansError(ValueError):
    pass


def format_cents(cents):
    """Whole dollars when the amount lands on a dollar, otherwise dollars and cents."""
    cents = int(cents)
    sign = '-' if cents < 0 else ''
    cents = abs(cents)
    if cents % 100:
        return f'{sign}${cents // 100}.{cents % 100:02d}'
    return f'{sign}${cents // 100}'


def load_plans():
    global _CACHE
    path = PLANS_PATH
    mtime = path.stat().st_mtime_ns
    if _CACHE and _CACHE[0] == (str(path), mtime):
        return copy.deepcopy(_CACHE[1])
    data = _read(path)
    _CACHE = ((str(path), mtime), data)
    return copy.deepcopy(data)


def plan_by_key(plan_key):
    for plan in load_plans()['plans']:
        if plan['plan_key'] == plan_key:
            return plan
    return None


def _read(path):
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise PlansError(f'Could not read plans from {path.name}') from exc
    if not isinstance(raw, dict):
        raise PlansError('Plans file must be a JSON object')
    if raw.get('currency') != 'usd':
        raise PlansError('Plans currency must be usd')
    for key in ('yearly_discount_percent', 'credit_handling_percent', 'grace_days', 'readonly_days', 'topup_ttl_days'):
        if not isinstance(raw.get(key), int) or isinstance(raw.get(key), bool):
            raise PlansError(f'{key} must be an integer')
    if not isinstance(raw.get('proposed'), bool):
        raise PlansError('proposed must be true or false')
    sentence = raw.get('credit_handling_sentence')
    if not isinstance(sentence, str) or not sentence.strip():
        raise PlansError('credit_handling_sentence is required')
    plans = raw.get('plans')
    if not isinstance(plans, list) or not plans:
        raise PlansError('plans must be a non-empty list')
    seen = set()
    cleaned = []
    for plan in plans:
        cleaned.append(_plan(plan, seen))
    topups = raw.get('topups')
    if not isinstance(topups, list) or not topups:
        raise PlansError('topups must be a non-empty list')
    seen_top = set()
    cleaned_top = []
    for item in topups:
        cleaned_top.append(_topup(item, seen_top))
    return {
        'proposed': raw['proposed'],
        'currency': 'usd',
        'yearly_discount_percent': raw['yearly_discount_percent'],
        'credit_handling_percent': raw['credit_handling_percent'],
        'credit_handling_sentence': sentence.strip(),
        'grace_days': raw['grace_days'],
        'readonly_days': raw['readonly_days'],
        'topup_ttl_days': raw['topup_ttl_days'],
        'plans': cleaned,
        'topups': cleaned_top,
    }


def _plan(plan, seen):
    if not isinstance(plan, dict):
        raise PlansError('Each plan must be an object')
    missing = [key for key in _PLAN_FIELDS if key not in plan]
    if missing:
        raise PlansError('Plan is missing ' + ', '.join(missing))
    key = plan['plan_key']
    if not isinstance(key, str) or not key.strip() or key in seen:
        raise PlansError('Each plan_key must be a unique string')
    seen.add(key)
    if plan['family'] not in ('agents', 'credits'):
        raise PlansError(f'Unknown plan family for {key}')
    for money_key in (
        'monthly_cents', 'yearly_cents', 'included_seats', 'seat_price_month_cents',
        'seat_price_year_cents', 'monthly_credit_usd', 'trial_days',
    ):
        if not isinstance(plan[money_key], int) or isinstance(plan[money_key], bool) or plan[money_key] < 0:
            raise PlansError(f'{key}.{money_key} must be a non-negative integer')
    if plan['monthly_cents'] <= 0 or plan['yearly_cents'] <= 0 or plan['included_seats'] < 1:
        raise PlansError(f'{key} needs a price and at least one seat')
    if not isinstance(plan['has_trial'], bool) or not isinstance(plan['proposed'], bool):
        raise PlansError(f'{key} flags must be true or false')
    if plan['has_trial'] and plan['trial_days'] < 1:
        raise PlansError(f'{key} trial is missing a length')
    if not plan['has_trial'] and plan['trial_days'] != 0:
        raise PlansError(f'{key} has trial days but no trial')
    for text_key in (
        'name', 'tier', 'summary', 'stripe_price_month', 'stripe_price_year',
        'stripe_seat_price_month', 'stripe_seat_price_year',
    ):
        if not isinstance(plan[text_key], str):
            raise PlansError(f'{key}.{text_key} must be a string')
    features = plan['features']
    if not isinstance(features, list) or not features or not all(isinstance(item, str) and item.strip() for item in features):
        raise PlansError(f'{key} features must be a list of strings')
    cleaned = dict(plan)
    cleaned['plan_key'] = key.strip()
    cleaned['features'] = [item.strip() for item in features]
    return cleaned


def _topup(item, seen):
    if not isinstance(item, dict):
        raise PlansError('Each top-up must be an object')
    key = item.get('key')
    amount = item.get('amount_cents')
    label = item.get('label')
    proposed = item.get('proposed')
    if not isinstance(key, str) or not key.strip() or key in seen:
        raise PlansError('Each top-up key must be unique')
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise PlansError(f'{key} amount_cents must be a positive integer')
    if not isinstance(label, str) or not label.strip():
        raise PlansError(f'{key} label is required')
    if not isinstance(proposed, bool):
        raise PlansError(f'{key} proposed must be true or false')
    seen.add(key)
    return {'key': key.strip(), 'amount_cents': amount, 'label': label.strip(), 'proposed': proposed}
