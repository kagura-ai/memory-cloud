"""Route-level tests for /api/v1/auth/me sign-in-method exposure (Issue #514).

The handler builds a hand-crafted dict (not a Pydantic schema) for
backwards compatibility with the frontend ``{user: {...}}`` envelope.
This test pins the new fields ``auth_method`` and ``auth_provider`` to
the response shape so a future regression that drops or renames either
column-derived field gets caught at unit-test time, not at frontend
runtime where it would silently degrade the profile UI to the "Other"
fallback.

Service-layer behaviour around how ``auth_method`` and ``auth_provider``
are set at signup / OAuth callback is covered separately in
``tests/auth/`` and ``tests/api/test_auth_providers.py``.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.routes.auth import get_current_user_info
from utils.datetime import utcnow

CREATED_AT = datetime(2030, 1, 2, 3, 4, 5)  # naive UTC, like the column


def _no_gate() -> SimpleNamespace:
    """A request the session middleware let through with no sign-in policy (#3162)."""
    return SimpleNamespace(state=SimpleNamespace())


def _session(*, user_id: str = "u-1", email: str = "u@example.com") -> dict:
    """Minimal SessionUser dict — only the keys the handler reads."""
    return {
        "user_id": user_id,
        "email": email,
        "name": "Test User",
        "picture": None,
        "role": "user",
        "current_workspace_id": None,
    }


def _db_user(
    *, auth_method: str, auth_provider: str | None, password_hash: str | None = None
) -> SimpleNamespace:
    """Stand-in for the ``User`` ORM row.

    The handler reads ``timezone``, ``auth_method``, ``auth_provider``,
    ``is_initial_admin`` from the row; the rest of the response is sourced
    from the session.
    """
    return SimpleNamespace(
        timezone="UTC",
        locale="en",
        auth_method=auth_method,
        auth_provider=auth_provider,
        password_hash=password_hash,
        totp_enabled=False,
        is_initial_admin=False,
        created_at=CREATED_AT,
    )


def _mock_db(db_user: SimpleNamespace | None) -> AsyncMock:
    """Build an ``AsyncSession`` mock whose ``execute()`` returns the
    given row (or None for the "user missing" branch).
    """
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = db_user
    db.execute.return_value = result
    return db


class TestAuthMeSignInMethod:
    """GET /api/v1/auth/me must expose ``auth_method`` and ``auth_provider``
    so the frontend can render the profile sign-in-method line (Issue #514)."""

    @pytest.mark.asyncio
    async def test_oauth_google_user_exposes_provider(self):
        """Google OAuth user → auth_method='oauth', auth_provider='google'."""
        db = _mock_db(_db_user(auth_method="oauth", auth_provider="google"))
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)

        assert result["user"]["auth_method"] == "oauth"
        assert result["user"]["auth_provider"] == "google"
        assert result["user"]["locale"] == "en"

    @pytest.mark.asyncio
    async def test_oauth_github_user_exposes_provider(self):
        """GitHub OAuth user → auth_method='oauth', auth_provider='github'."""
        db = _mock_db(_db_user(auth_method="oauth", auth_provider="github"))
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)

        assert result["user"]["auth_method"] == "oauth"
        assert result["user"]["auth_provider"] == "github"
        assert result["user"]["locale"] == "en"

    @pytest.mark.asyncio
    async def test_password_user_provider_is_null(self):
        """Password user → auth_method='password', auth_provider=None.

        The frontend falls back to the "Email + Password" label whenever
        auth_method='password', regardless of auth_provider — but we still
        pin auth_provider to ``None`` here to catch a regression that
        accidentally fills it in for password users.
        """
        db = _mock_db(_db_user(auth_method="password", auth_provider=None))
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)

        assert result["user"]["auth_method"] == "password"
        assert result["user"]["auth_provider"] is None
        assert result["user"]["locale"] == "en"

    @pytest.mark.asyncio
    async def test_legacy_oauth_user_with_null_provider(self):
        """Pre-#361 OAuth user → auth_method='oauth', auth_provider=None.

        Users created before Issue #361 introduced ``auth_provider`` may
        still have ``auth_provider=NULL`` even though they signed in via
        OAuth. The handler must surface this honestly so the frontend
        can render the "Other" fallback rather than guessing a provider.
        """
        db = _mock_db(_db_user(auth_method="oauth", auth_provider=None))
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)

        assert result["user"]["auth_method"] == "oauth"
        assert result["user"]["auth_provider"] is None
        assert result["user"]["locale"] == "en"

    @pytest.mark.asyncio
    async def test_db_user_missing_falls_back_to_oauth_default(self):
        """If the DB row is missing, the handler defaults auth_method to
        ``'oauth'`` and auth_provider to ``None``. This matches the
        legacy timezone fallback behaviour (UTC) — the response stays
        well-formed rather than 5xx-ing on a phantom session.
        """
        db = _mock_db(None)
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)

        assert result["user"]["auth_method"] == "oauth"
        assert result["user"]["auth_provider"] is None
        assert result["user"]["locale"] == "en"

    @pytest.mark.asyncio
    async def test_oauth_user_with_ja_locale(self):
        """Japanese locale user → locale='ja' exposed in response (Issue #542)."""
        db = _mock_db(
            SimpleNamespace(
                timezone="Asia/Tokyo",
                locale="ja",
                auth_method="oauth",
                auth_provider="google",
                password_hash=None,
                totp_enabled=False,
                is_initial_admin=False,
                created_at=CREATED_AT,
            )
        )
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)

        assert result["user"]["locale"] == "ja"

    @pytest.mark.asyncio
    async def test_exposes_is_initial_admin_flag(self):
        """GET /api/v1/auth/me surfaces is_initial_admin so the frontend can
        hide the self-serve account-deletion control for the protected initial
        administrator (Issue #953; backend hard-blocks erasure ERASURE-004)."""
        protected = SimpleNamespace(
            timezone="UTC",
            locale="en",
            auth_method="oauth",
            auth_provider="google",
            password_hash=None,
            totp_enabled=True,
            totp_recovery_hashes=["stored-digest"],
            is_initial_admin=True,
            created_at=CREATED_AT,
        )
        result = await get_current_user_info(
            request=_no_gate(), user=_session(), db=_mock_db(protected)
        )
        assert result["user"]["is_initial_admin"] is True
        assert result["user"]["mfa_enabled"] is True
        assert result["user"]["mfa_recovery_codes_remaining"] == 1

        normal = _db_user(auth_method="oauth", auth_provider="google")
        result2 = await get_current_user_info(
            request=_no_gate(), user=_session(), db=_mock_db(normal)
        )
        assert result2["user"]["is_initial_admin"] is False
        assert result2["user"]["mfa_enabled"] is False


class TestAuthMeHasPassword:
    """Issue #1678: ``has_password`` follows ``password_hash``, not ``auth_method``."""

    @pytest.mark.asyncio
    async def test_oauth_user_with_a_password(self):
        db = _mock_db(_db_user(auth_method="oauth", auth_provider="google", password_hash="h"))
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)
        assert result["user"]["auth_method"] == "oauth"
        assert result["user"]["has_password"] is True

    @pytest.mark.asyncio
    async def test_oauth_user_without_a_password(self):
        db = _mock_db(_db_user(auth_method="oauth", auth_provider="github"))
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)
        assert result["user"]["has_password"] is False

    @pytest.mark.asyncio
    async def test_password_admin(self):
        db = _mock_db(_db_user(auth_method="password", auth_provider=None, password_hash="h"))
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)
        assert result["user"]["has_password"] is True

    @pytest.mark.asyncio
    async def test_missing_row(self):
        db = _mock_db(None)
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)
        assert result["user"]["has_password"] is False


class TestAuthMeCreatedAt:
    """Issue #3310: the web UI redeems a kept referral code only for an account
    created after the code was entered."""

    @pytest.mark.asyncio
    async def test_is_the_sign_up_time_in_utc(self):
        db = _mock_db(_db_user(auth_method="oauth", auth_provider="google"))
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)
        assert result["user"]["created_at"] == "2030-01-02T03:04:05Z"

    @pytest.mark.asyncio
    async def test_comes_with_the_server_time(self):
        """The account's age is the difference of the two: one clock."""
        db = _mock_db(_db_user(auth_method="oauth", auth_provider="google"))
        before = utcnow()
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=db)
        server_time = result["user"]["server_time"]
        assert server_time.endswith("Z")
        assert before <= datetime.fromisoformat(server_time).replace(tzinfo=None) <= utcnow()

    @pytest.mark.asyncio
    async def test_missing_row(self):
        result = await get_current_user_info(request=_no_gate(), user=_session(), db=_mock_db(None))
        assert result["user"]["created_at"] is None
