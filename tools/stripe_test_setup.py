# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Print the proposed Relay Cloud plans.

This Phase 1 copy does not contact Stripe and does not create products,
prices, or customers. --apply is refused on purpose.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cloud.plans import format_cents, load_plans


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if '--apply' in argv:
        print('Refusing to apply. Phase 1 does not create Stripe objects.', file=sys.stderr)
        return 2
    catalog = load_plans()
    print('Proposed Relay Cloud plans. Nothing is sent to Stripe.')
    print(f"Proposed flag: {str(catalog['proposed']).lower()}")
    for plan in catalog['plans']:
        trial = f"{plan['trial_days']}-day trial" if plan['has_trial'] else 'no trial'
        print(
            f"{plan['plan_key']}: {plan['name']} {plan['tier']}, "
            f"{format_cents(plan['monthly_cents'])} a month, "
            f"{format_cents(plan['yearly_cents'])} a year, "
            f"{plan['included_seats']} included, "
            f"credits ${plan['monthly_credit_usd']}, {trial}, proposed"
        )
        if plan['seat_price_month_cents']:
            print(
                f"  extra person {format_cents(plan['seat_price_month_cents'])} a month, "
                f"{format_cents(plan['seat_price_year_cents'])} a year"
            )
    for item in catalog['topups']:
        print(f"top-up {item['key']}: {format_cents(item['amount_cents'])}, proposed")
    print(catalog['credit_handling_sentence'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
