# Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
# SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
"""Hide Stripe keys if they ever land in an error string."""
import re

_SECRET = re.compile(r'(?:sk|rk)_(?:test|live)_[A-Za-z0-9]+|whsec_[A-Za-z0-9]+')


def redact(text):
    return _SECRET.sub('[redacted]', str(text))
