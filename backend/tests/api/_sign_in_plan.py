"""A ``_second_factor_plan`` stand-in for sign-in tests with a mocked database (#3162).

The real plan probes the database for a passkey once an account has TOTP. A
``MagicMock`` database would answer that probe with a truthy mock, so tests
that stub ``get_db`` patch the plan instead: TOTP alone, no passkey.
"""

from __future__ import annotations

from typing import Any

from auth.sign_in_policy import SignInPlan


async def totp_only_plan(user: Any) -> SignInPlan:
    return SignInPlan(["totp"] if user.totp_enabled and user.totp_secret else [])
