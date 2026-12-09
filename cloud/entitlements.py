# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Turn a subscription and a credit balance into what the room may do.

Stripe keeps the money state. This function only answers access.
credits_available is an integer number of micro-dollars (millionths of a dollar).
A plan without credits always reports 0, even if the ledger has a balance.
"""
from datetime import datetime, timezone

from cloud.plans import load_plans, plan_by_key

DAY = 86400
_MONTHS = (
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December',
)


def format_date(timestamp):
    moment = datetime.fromtimestamp(int(timestamp), timezone.utc)
    return f'{_MONTHS[moment.month - 1]} {moment.day}, {moment.year}'


def entitlement(subscription, ledger, now):
    now = int(now)
    rules = load_plans()
    grace = int(rules['grace_days']) * DAY
    readonly = int(rules['readonly_days']) * DAY
    if not subscription or not subscription.get('status'):
        return _result('locked', 'Choose a plan to open your rooms.', False, subscription, ledger)
    status = subscription['status']
    if status in ('incomplete', 'incomplete_expired'):
        return _result('locked', 'Checkout is not finished.', False, subscription, ledger)
    if status == 'trialing':
        return _trial(subscription, ledger, now)
    if status == 'active':
        return _active(subscription, ledger, now, readonly)
    if status == 'past_due':
        return _past_due(subscription, ledger, now, grace, readonly)
    if status == 'paused':
        return _result('read_only', 'Your plan is paused. Agents cannot post.', False, subscription, ledger)
    if status in ('canceled', 'unpaid'):
        anchor = _first(subscription, 'canceled_at', 'payment_failed_at', 'current_period_end', 'trial_end')
        return _readonly_window(subscription, ledger, anchor if anchor is not None else 0, now, readonly)
    return _result('locked', 'Billing status is not recognized.', False, subscription, ledger)


def _trial(subscription, ledger, now):
    trial_end = subscription.get('trial_end')
    pilot = bool(subscription.get('pilot_no_card'))
    if not trial_end:
        banner = 'Your free trial is running.'
        if pilot:
            banner = 'Your free trial is running. No card is required for this pilot.'
    elif now >= int(trial_end):
        when = format_date(trial_end)
        if pilot:
            banner = f'Trial ended on {when}. No card is required for this pilot.'
        else:
            banner = f'Trial ended on {when}. Waiting for the first charge.'
    else:
        when = format_date(trial_end)
        banner = f'Trial ends on {when}.'
        if pilot:
            banner = f'Trial ends on {when}. No card is required for this pilot.'
    return _result('trialing', banner, True, subscription, ledger)


def _active(subscription, ledger, now, readonly):
    if subscription.get('cancel_at_period_end'):
        period_end = subscription.get('current_period_end')
        if period_end and now >= int(period_end):
            return _readonly_window(subscription, ledger, int(period_end), now, readonly)
        if period_end:
            banner = f'Full access until {format_date(period_end)}. Rooms become read-only after that.'
        else:
            banner = 'Your plan is set to cancel at the end of this period.'
        return _result('active', banner, True, subscription, ledger)
    return _result('active', '', True, subscription, ledger)


def _past_due(subscription, ledger, now, grace, readonly):
    start = _first(subscription, 'payment_failed_at', 'current_period_end', 'trial_end')
    if start is None:
        start = 0
    grace_end = int(start) + grace
    if now < grace_end:
        banner = f'Payment failed. Fix payment by {format_date(grace_end)} to keep full access.'
        return _result('grace', banner, True, subscription, ledger)
    return _readonly_window(subscription, ledger, grace_end, now, readonly)


def _readonly_window(subscription, ledger, anchor, now, readonly):
    lock_at = int(anchor) + readonly
    if now < lock_at:
        banner = (
            f'Rooms are read-only until {format_date(lock_at)}. '
            'You can read and export. Agents cannot post.'
        )
        return _result('read_only', banner, False, subscription, ledger)
    return _result('locked', 'This space is locked. Data is scheduled for deletion.', False, subscription, ledger)


def _first(subscription, *keys):
    for key in keys:
        value = subscription.get(key)
        if value is not None and value != '':
            return int(value)
    return None


def _credits(subscription, ledger):
    monthly = _monthly_credit(subscription)
    if monthly <= 0:
        return 0
    balance = 0
    if isinstance(ledger, dict) and ledger.get('balance_micro_usd') is not None:
        balance = int(ledger['balance_micro_usd'])
    return max(0, balance)


def _monthly_credit(subscription):
    if not subscription:
        return 0
    if subscription.get('monthly_credit_usd') is not None:
        return int(subscription['monthly_credit_usd'])
    plan = plan_by_key(subscription.get('plan_key') or '')
    if not plan:
        return 0
    return int(plan['monthly_credit_usd'])


def _result(state, banner, can_post, subscription, ledger):
    available = _credits(subscription, ledger)
    return {
        'state': state,
        'banner': banner,
        'can_post': bool(can_post),
        'can_run_hosted_agents': bool(can_post and available > 0),
        'credits_available': available,
    }
