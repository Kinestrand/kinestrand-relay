# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Demo billing pages. Buttons do not start a charge."""
import json
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from string import Template

from cloud.plans import PlansError, format_cents, load_plans

PAGES = Path(__file__).resolve().parent / 'pages'
MODEL_PRICES_PATH = Path(__file__).resolve().parent / 'model_prices.json'

_FAMILIES = ('agents', 'credits')


def render_picker(*, demo=False):
    if not demo:
        return read_page('availability.html')
    catalog = load_plans()
    prices = load_model_prices()
    chrome = (PAGES / 'picker.html').read_text(encoding='utf-8')
    return Template(chrome).substitute(
        demo_script=read_page('demo.js'),
        heading='Local payment simulation',
        headline=_esc(prices['headline']),
        save_percent=str(catalog['yearly_discount_percent']),
        cards=''.join(_card(catalog, family) for family in _FAMILIES),
        model_table=_model_table(prices, catalog['credit_handling_percent']),
    )


def load_model_prices(path=MODEL_PRICES_PATH):
    """Model list prices in USD per million tokens, as checked on the date in the file."""
    try:
        raw = json.loads(Path(path).read_text(encoding='utf-8'))
        for key in ('checked', 'source', 'unit', 'headline'):
            if not isinstance(raw[key], str) or not raw[key].strip():
                raise PlansError(f'model prices need {key}')
        models = raw['models']
        if not isinstance(models, list) or not models:
            raise PlansError('model prices need at least one model')
        for model in models:
            for key in ('name', 'maker'):
                if not isinstance(model[key], str) or not model[key].strip():
                    raise PlansError(f'model price row needs {key}')
            for key in ('input_usd', 'output_usd'):
                if Decimal(model[key]) < 0:
                    raise PlansError(f'{model["name"]} {key} is negative')
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        if isinstance(exc, PlansError):
            raise
        raise PlansError('Could not read model prices') from exc
    return raw


def _model_table(prices, handling_percent):
    factor = Decimal(100 + handling_percent) / 100
    rows = []
    for model in prices['models']:
        given_in, given_out = Decimal(model['input_usd']), Decimal(model['output_usd'])
        rows.append(
            '<tr><td>{name}</td><td>{maker}</td><td>{gin}</td><td>{gout}</td><td>{yin}</td><td>{yout}</td></tr>'.format(
                name=_esc(model['name']),
                maker=_esc(model['maker']),
                gin=_usd(given_in),
                gout=_usd(given_out),
                yin=_usd(_cents(given_in * factor)),
                yout=_usd(_cents(given_out * factor)),
            )
        )
    note = (
        f'USD {prices["unit"]}. Provider prices from {prices["source"]}, checked {prices["checked"]}. '
        f'Credits pay the provider price plus {handling_percent}%.'
    )
    return (
        '<table class="models"><thead><tr><th>Model</th><th>Company</th>'
        '<th>Provider input</th><th>Provider output</th>'
        f'<th>Your input</th><th>Your output</th></tr></thead><tbody>{"".join(rows)}</tbody></table>'
        f'<p class="preview">{_esc(note)}</p>'
    )


def _cents(amount):
    return amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _usd(amount):
    text = format(amount.normalize(), 'f')
    whole, _, frac = text.partition('.')
    return f'${whole}.{frac.ljust(2, "0")}'


def read_page(name):
    path = PAGES / name
    if path.parent != PAGES or not path.is_file():
        raise FileNotFoundError(name)
    return path.read_text(encoding='utf-8')


def _card(catalog, family):
    plans = [plan for plan in catalog['plans'] if plan['family'] == family]
    if not plans:
        return ''
    first = plans[0]
    element = 'plan-agents' if family == 'agents' else 'plan-credits'
    button = 'Simulate 7-day trial' if any(plan['has_trial'] for plan in plans) else 'Simulate payment'
    button_id = 'start-trial' if family == 'agents' else 'subscribe'
    options = []
    blocks = []
    for index, plan in enumerate(plans):
        selected = ' selected' if index == 0 else ''
        hidden = '' if index == 0 else ' hidden'
        options.append(
            '<option value="{key}"{selected} data-monthly="{monthly}" data-yearly="{yearly}">{monthly}</option>'.format(
                key=_esc(plan['plan_key']),
                selected=selected,
                monthly=_esc(_option(plan, 'month')),
                yearly=_esc(_option(plan, 'year')),
            )
        )
        blocks.append(
            '<div class="plan-block" data-plan="{key}"{hidden}>'
            '<p class="figure" data-monthly="{month_fig}" data-yearly="{year_fig}">{month_fig}</p>'
            '<p class="people">{people}</p>'
            '{credit}'
            '</div>'.format(
                key=_esc(plan['plan_key']),
                hidden=hidden,
                month_fig=_esc(_figure(plan, 'month')),
                year_fig=_esc(_figure(plan, 'year')),
                people=_esc(_people(plan)),
                credit=_credit_line(plan),
            )
        )
    features = ''.join(f'<li>{_esc(item)}</li>' for item in first['features'])
    sentence = ''
    if family == 'credits':
        sentence = f'<p class="sentence">{_esc(catalog["credit_handling_sentence"])}</p>'
    return (
        f'<article class="card {family}" id="{element}">'
        f'<h3>{_esc(first["name"])}</h3>'
        f'<p class="summary">{_esc(first["summary"])}</p>'
        f'<label>Plan <select>{"".join(options)}</select></label>'
        f'{"".join(blocks)}'
        f'<ul class="features">{features}</ul>'
        f'{sentence}'
        f'<button type="button" id="{button_id}">{_esc(button)}</button>'
        f'</article>'
    )


def _option(plan, period):
    if period == 'month':
        return f'{plan["tier"]}, {format_cents(plan["monthly_cents"])} a month'
    return f'{plan["tier"]}, {format_cents(plan["yearly_cents"])} a year'


def _figure(plan, period):
    if period == 'month':
        return f'{format_cents(plan["monthly_cents"])} a month'
    total = format_cents(plan['yearly_cents'])
    per_note = _yearly_month_note(plan)
    if per_note:
        return f'{total} a year, {per_note}'
    return f'{total} a year'


def _yearly_month_note(plan):
    cents = plan['yearly_cents']
    if cents % 12 != 0:
        return ''
    per = cents // 12
    if per % 100 != 0:
        return ''
    return f'{format_cents(per)} a month'


def _people(plan):
    count = plan['included_seats']
    people = '1 person' if count == 1 else f'{count} people'
    month = plan['seat_price_month_cents']
    year = plan['seat_price_year_cents']
    if month <= 0 and year <= 0:
        return people + '.'
    return (
        f'{people}, then {format_cents(month)} a month for each extra person '
        f'({format_cents(year)} a year).'
    )


def _credit_line(plan):
    amount = int(plan['monthly_credit_usd'])
    if amount <= 0:
        return ''
    money = format_cents(amount * 100)
    if plan['tier'].lower() == 'team':
        text = f'{money} of pooled credits per month for model usage.'
    else:
        text = f'{money} of credits per month for model usage.'
    return f'<p class="credit-line">{_esc(text)}</p>'


def _esc(value):
    return (
        str(value)
        .replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
        .replace('"', '&quot;')
    )
