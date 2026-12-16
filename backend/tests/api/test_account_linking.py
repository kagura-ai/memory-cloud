"""Service-level tests for AccountLinkingService (#517 Task 4).

Covers the link/unlink/list logic plus the gate1 security edge cases:

- link unbound identity -> INSERT + ``oauth_provider_linked`` audit row
- link already-mine identity -> idempotent ``last_used_at`` touch (no dup/error)
- link identity owned by another user -> ``oauth_provider_link_failed`` audit
  row IS written, then ConflictError (edge case 6: failures are audited)
- unlink that would leave zero sign-in methods -> ConflictError
- unlink the legacy "primary" provider repoints ``User.auth_provider`` to the
  surviving original identity only, else clears it (edge case 7)
- list_providers returns the user's provider rows

These run against the real PostgreSQL test DB (``conftest.async_engine`` skips
when unreachable). The ``db_session`` fixture is SESSION-SCOPED, so every test
seeds uuid-suffixed identifiers to avoid colliding on the unique columns.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes import me_account
from api.routes import passkeys as passkeys_module
from api.routes.me_account import (
    LinkProviderRequest,
    LinkProviderResponse,
    ProvidersListResponse,
    UnlinkProviderRequest,
    link_provider,
    list_providers,
    unlink_provider,
)
from auth.password import hash_password
from auth.roles import Role, RoleManager
from auth.session import SESSION_COOKIE_NAME
from models.auth import AuditLog, User, UserOAuthProvider
from services.account_linking_service import AccountLinkingService
from services.security_notification_service import notify_security_event
from utils.datetime import utcnow
from utils.exceptions import AuthorizationError, ConflictError, NotFoundException


@pytest.fixture(autouse=True)
def _providers_configured(monkeypatch):
    """Both providers configured unless a test says otherwise: a linked provider
    counts as a way in only while its client id is set (#3162)."""
    from tests.auth._mfa_policy import set_providers

    set_providers(monkeypatch, "google", "github")


async def _make_user(
    db: AsyncSession,
    *,
    suffix: str,
    auth_method: str = "oauth",
    auth_provider: str | None = "google",
    password_hash: str | None = None,
) -> User:
    user = User(
        email=f"link-{suffix}@example.com",
        user_id=f"u-{suffix}",
        name="Link Tester",
        role="user",
        auth_method=auth_method,
        auth_provider=auth_provider,
        password_hash=password_hash,
    )
    db.add(user)
    await db.commit()
    return user


async def _audit_rows(db: AsyncSession, user_id: str, action: str) -> list[AuditLog]:
    return list(
        (await db.execute(select(AuditLog).filter_by(user_id=user_id, action=action)))
        .scalars()
        .all()
    )


@pytest.mark.asyncio
async def test_link_unbound_inserts_row_and_audit(db_session: AsyncSession):
    suffix = uuid4().hex[:8]
    user = await _make_user(db_session, suffix=suffix)
    sub = f"gh-{suffix}"
    svc = AccountLinkingService(db_session)

    await svc.link(
        user_id=user.user_id,
        provider="github",
        oauth_sub=sub,
        email=user.email,
        ip_address="1.2.3.4",
        user_agent="pytest",
    )

    row = (
        await db_session.execute(
            select(UserOAuthProvider).filter_by(provider="github", oauth_sub=sub)
        )
    ).scalar_one_or_none()
    assert row is not None
    assert row.user_id == user.user_id
    assert row.last_used_at is not None

    audits = await _audit_rows(db_session, user.user_id, "oauth_provider_linked")
    assert len(audits) == 1
    assert audits[0].resource == "oauth_provider:github"


@pytest.mark.asyncio
async def test_link_already_mine_is_idempotent_touch(db_session: AsyncSession):
    suffix = uuid4().hex[:8]
    user = await _make_user(db_session, suffix=suffix)
    sub = f"gh-{suffix}"
    svc = AccountLinkingService(db_session)

    # #1752: True only for a new link (the caller then notifies the owner).
    assert (
        await svc.link(user_id=user.user_id, provider="github", oauth_sub=sub, email=user.email)
        is True
    )
    first = (
        await db_session.execute(
            select(UserOAuthProvider).filter_by(provider="github", oauth_sub=sub)
        )
    ).scalar_one()
    first_used = first.last_used_at

    # Re-link the same identity to the same user: no error, no duplicate row.
    assert (
        await svc.link(user_id=user.user_id, provider="github", oauth_sub=sub, email=user.email)
        is False
    )

    rows = list(
        (
            await db_session.execute(
                select(UserOAuthProvider).filter_by(provider="github", oauth_sub=sub)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].last_used_at is not None
    assert rows[0].last_used_at >= first_used

    # Idempotent touch must NOT emit a second linked audit.
    audits = await _audit_rows(db_session, user.user_id, "oauth_provider_linked")
    assert len(audits) == 1


@pytest.mark.asyncio
async def test_link_owned_by_other_audits_failure_then_conflict(db_session: AsyncSession):
    suffix = uuid4().hex[:8]
    owner = await _make_user(db_session, suffix=f"owner-{suffix}")
    intruder = await _make_user(db_session, suffix=f"intruder-{suffix}")
    sub = f"gh-{suffix}"
    svc = AccountLinkingService(db_session)

    # Owner links the identity first.
    await svc.link(user_id=owner.user_id, provider="github", oauth_sub=sub, email=owner.email)

    # Intruder attempts to link the SAME identity -> ConflictError + failed audit.
    with pytest.raises(ConflictError):
        await svc.link(
            user_id=intruder.user_id,
            provider="github",
            oauth_sub=sub,
            email=intruder.email,
        )

    # Edge case 6: the failed attempt IS audited.
    failed = await _audit_rows(db_session, intruder.user_id, "oauth_provider_link_failed")
    assert len(failed) == 1
    assert failed[0].resource == "oauth_provider:github"

    # The identity still belongs to the owner (no hijack).
    row = (
        await db_session.execute(
            select(UserOAuthProvider).filter_by(provider="github", oauth_sub=sub)
        )
    ).scalar_one()
    assert row.user_id == owner.user_id


@pytest.mark.asyncio
async def test_unlink_last_method_raises_conflict(db_session: AsyncSession):
    suffix = uuid4().hex[:8]
    # oauth-only user with a single linked provider and no usable password.
    user = await _make_user(db_session, suffix=suffix, auth_provider="google")
    sub = f"g-{suffix}"
    svc = AccountLinkingService(db_session)
    await svc.link(user_id=user.user_id, provider="google", oauth_sub=sub, email=user.email)

    with pytest.raises(ConflictError):
        await svc.unlink(user_id=user.user_id, provider="google")

    # Provider row must still exist — nothing was deleted.
    row = (
        await db_session.execute(
            select(UserOAuthProvider).filter_by(provider="google", oauth_sub=sub)
        )
    ).scalar_one_or_none()
    assert row is not None


@pytest.mark.asyncio
async def test_unlink_not_linked_raises_not_found(db_session: AsyncSession):
    suffix = uuid4().hex[:8]
    # Password user with one linked provider; unlinking a DIFFERENT provider
    # they never linked must 404, and must not delete the existing row.
    user = await _make_user(
        db_session,
        suffix=suffix,
        auth_method="password",
        auth_provider=None,
        password_hash="hashed",
    )
    sub = f"g-{suffix}"
    svc = AccountLinkingService(db_session)
    await svc.link(user_id=user.user_id, provider="google", oauth_sub=sub, email=user.email)

    with pytest.raises(NotFoundException):
        await svc.unlink(user_id=user.user_id, provider="github")

    # The provider the user actually linked must still exist — nothing deleted.
    row = (
        await db_session.execute(
            select(UserOAuthProvider).filter_by(provider="google", oauth_sub=sub)
        )
    ).scalar_one_or_none()
    assert row is not None


@pytest.mark.asyncio
async def test_unlink_secondary_keeps_primary_succeeds(db_session: AsyncSession):
    """Unlinking a secondary provider succeeds while the primary remains.

    Post-#938 (legacy ``users.user_id``-as-sub fallback + self-heal removed,
    backfill saturated) every usable OAuth method has a ``user_oauth_providers``
    row, so ``remaining_methods`` is computed purely from the rows + password.
    A user with both a google and a github row unlinks github → remaining_methods
    = (2-1)+0 = 1 → succeeds, the google row stays, and ``auth_provider`` (the
    denormalized primary pointer) is untouched because we unlinked the secondary.

    (This replaces the old ``test_unlink_with_legacy_fallback_provider_succeeds``,
    which pinned the removed legacy_provider_usable term. Its scenario — a user
    with ``auth_provider='google'`` but NO google row — can no longer occur:
    the e37_517 backfill covered all such users and the new-user path always
    writes a provider row for known providers.)"""
    suffix = uuid4().hex[:8]
    user = await _make_user(db_session, suffix=suffix, auth_provider="google")
    svc = AccountLinkingService(db_session)
    # Backfill model: the primary (google) has a real provider row, as does github.
    await svc.link(
        user_id=user.user_id, provider="google", oauth_sub=f"g-{suffix}", email=user.email
    )
    await svc.link(
        user_id=user.user_id, provider="github", oauth_sub=f"gh-{suffix}", email=user.email
    )

    # Unlink the secondary: (2-1)+0 = 1 remaining → succeeds.
    await svc.unlink(user_id=user.user_id, provider="github")

    remaining = await svc.list_providers(user.user_id)
    assert {r.provider for r in remaining} == {"google"}

    # auth_provider untouched (we unlinked github, not the primary).
    refreshed = (
        await db_session.execute(select(User).filter_by(user_id=user.user_id))
    ).scalar_one()
    assert refreshed.auth_provider == "google"


@pytest.mark.asyncio
async def test_unlink_primary_clears_the_pointer_when_only_attached_providers_remain(
    db_session: AsyncSession,
):
    """Edge case 7: the pointer leaves the removed provider — but it moves only
    to the identity the account was created with (sub == ``user_id``), the
    same rule a sign-in follows. A surviving provider that was attached later
    (its sub is not the ``user_id``) does not become primary: the pointer is
    cleared, and no provider syncs the profile until the original identity is
    attached again and signs in."""
    suffix = uuid4().hex[:8]
    user = await _make_user(db_session, suffix=suffix, auth_provider="google")
    g_sub = f"g-{suffix}"
    gh_sub = f"gh-{suffix}"
    svc = AccountLinkingService(db_session)
    await svc.link(user_id=user.user_id, provider="google", oauth_sub=g_sub, email=user.email)
    await svc.link(user_id=user.user_id, provider="github", oauth_sub=gh_sub, email=user.email)

    await svc.unlink(user_id=user.user_id, provider="google")

    refreshed = (
        await db_session.execute(select(User).filter_by(user_id=user.user_id))
    ).scalar_one()
    assert refreshed.auth_provider is None

    remaining = await svc.list_providers(user.user_id)
    assert {r.provider for r in remaining} == {"github"}

    audits = await _audit_rows(db_session, user.user_id, "oauth_provider_unlinked")
    assert len(audits) == 1


@pytest.mark.asyncio
async def test_unlink_primary_repoints_to_the_surviving_original_identity(
    db_session: AsyncSession,
):
    """The primary is a later attached provider (set before this rule, or by
    an operator) and the identity the account was created with survives:
    unlinking the primary points the account back at its original identity."""
    suffix = uuid4().hex[:8]
    user = await _make_user(db_session, suffix=suffix, auth_provider="github")
    svc = AccountLinkingService(db_session)
    await svc.link(
        user_id=user.user_id, provider="google", oauth_sub=user.user_id, email=user.email
    )
    await svc.link(
        user_id=user.user_id, provider="github", oauth_sub=f"gh-{suffix}", email=user.email
    )

    await svc.unlink(user_id=user.user_id, provider="github")

    refreshed = (
        await db_session.execute(
            select(User).filter_by(user_id=user.user_id).execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert refreshed.auth_provider == "google"


@pytest.mark.asyncio
async def test_unlink_primary_of_a_password_account_keeps_repointing_to_a_survivor(
    db_session: AsyncSession,
):
    """A password account's pointer semantics are unchanged: the pointer moves
    to a surviving provider as before (a password account never adopts a
    provider on sign-in, so this rule is the sign-in rule's concern only for
    OAuth accounts)."""
    suffix = uuid4().hex[:8]
    user = await _make_user(
        db_session, suffix=suffix, auth_method="password", auth_provider="google", password_hash="x"
    )
    svc = AccountLinkingService(db_session)
    await svc.link(
        user_id=user.user_id, provider="google", oauth_sub=f"g-{suffix}", email=user.email
    )
    await svc.link(
        user_id=user.user_id, provider="github", oauth_sub=f"gh-{suffix}", email=user.email
    )

    await svc.unlink(user_id=user.user_id, provider="google")

    refreshed = (
        await db_session.execute(
            select(User).filter_by(user_id=user.user_id).execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert refreshed.auth_provider == "github"


@pytest.mark.asyncio
async def test_list_providers_returns_user_rows(db_session: AsyncSession):
    suffix = uuid4().hex[:8]
    user = await _make_user(db_session, suffix=suffix)
    svc = AccountLinkingService(db_session)
    await svc.link(
        user_id=user.user_id,
        provider="google",
        oauth_sub=f"g-{suffix}",
        email=user.email,
    )
    await svc.link(
        user_id=user.user_id,
        provider="github",
        oauth_sub=f"gh-{suffix}",
        email=user.email,
    )

    rows = await svc.list_providers(user.user_id)
    assert {r.provider for r in rows} == {"google", "github"}
    assert all(r.user_id == user.user_id for r in rows)


# ---------------------------------------------------------------------------
# Endpoint-level tests (#517 Task 5)
#
# These call the route handlers directly (the repo's established pattern for
# me_account / me_oauth — see test_me_account.py / test_me_refresh_oauth.py),
# mocking the session user via a plain dict, the Redis handle via
# ``auth_module._session_manager._redis``, and the linking service where the
# DB-backed logic is already covered by the service tests above.
# ---------------------------------------------------------------------------


def _session(*, user_id: str = "u-link-1") -> dict:
    """Minimal SessionUser dict — handlers only read ``user_id``."""
    return {"user_id": user_id}


LINK_SESSION_ID = "sess-link-initiator"


def _request(*, cookie: str | None = LINK_SESSION_ID) -> SimpleNamespace:
    """Minimal Request stand-in for ``.client.host`` / ``.headers.get`` /
    ``.cookies`` (``cookie=None`` → no session cookie)."""
    return SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"user-agent": "pytest"},
        cookies={} if cookie is None else {SESSION_COOKIE_NAME: cookie},
    )


def _mock_managers():
    """Patch the OAuth manager singletons ``link_provider`` reads.

    Returns the redis mock so tests can assert the four state keys the
    link-mode callback later consumes.
    """
    redis = MagicMock()
    session_manager = MagicMock()
    session_manager._redis = redis

    oauth2_manager = MagicMock()
    oauth2_manager.get_authorization_url_web.return_value = (
        "https://accounts.google.com/o/oauth2/auth?state=...&..."
    )
    return session_manager, oauth2_manager, redis


LINK_PASSWORD = "Link-Password-123!"


@pytest_asyncio.fixture
async def link_user(db_session: AsyncSession, monkeypatch) -> AsyncIterator[str]:
    """A password account for the link endpoint; the proof counter is mocked."""
    monkeypatch.setattr(passkeys_module, "increment_counter", AsyncMock(return_value=1))
    user = await _make_user(
        db_session, suffix=uuid4().hex[:8], password_hash=hash_password(LINK_PASSWORD)
    )
    user_id = user.user_id
    yield user_id
    await db_session.rollback()
    await db_session.execute(delete(User).where(User.user_id == user_id))
    await db_session.commit()


def _github_env(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_CLIENT_ID", "test-client")
    monkeypatch.setenv("GITHUB_REDIRECT_URI", "http://localhost:8080/api/v1/auth/github/callback")


class TestLinkProviderEndpoint:
    async def test_link_provider_starts_the_round_trip_after_a_password_proof(
        self, monkeypatch, db_session: AsyncSession, link_user: str
    ):
        """A current-password proof starts a github link: 200-shape
        (authorization_url + state) and all five link-mode Redis state keys,
        with intent == "link" and the originating user and session pinned.
        """
        session_manager, oauth2_manager, redis = _mock_managers()
        session_manager.proven_within.return_value = False
        _github_env(monkeypatch)

        with (
            patch.object(me_account.auth_module, "_session_manager", session_manager),
            patch.object(me_account.auth_module, "_oauth2_manager", oauth2_manager),
        ):
            result = await link_provider(
                body=LinkProviderRequest(provider="github", current_password=LINK_PASSWORD),
                request=_request(),
                user=_session(user_id=link_user),
                db=db_session,
            )

        assert isinstance(result, LinkProviderResponse)
        assert result.authorization_url.startswith("http")
        assert "github.com/login/oauth/authorize" in result.authorization_url
        assert result.state  # non-empty CSRF token

        keys_written = {call.args[0] for call in redis.setex.call_args_list}
        assert f"oauth2_state:{result.state}" in keys_written
        assert f"oauth2_state_intent:{result.state}" in keys_written
        assert f"oauth2_state_user:{result.state}" in keys_written
        assert f"oauth2_return_to:{result.state}" in keys_written

        intent_call = next(
            c
            for c in redis.setex.call_args_list
            if c.args[0] == f"oauth2_state_intent:{result.state}"
        )
        assert intent_call.args[2] == "link"
        user_call = next(
            c
            for c in redis.setex.call_args_list
            if c.args[0] == f"oauth2_state_user:{result.state}"
        )
        assert user_call.args[2] == link_user
        return_call = next(
            c for c in redis.setex.call_args_list if c.args[0] == f"oauth2_return_to:{result.state}"
        )
        assert return_call.args[2] == "/profile?linked=1"
        # The initiating browser session is pinned too: the callback only
        # honours the link when the same cookie comes back.
        assert f"oauth2_state_session:{result.state}" in keys_written
        session_call = next(
            c
            for c in redis.setex.call_args_list
            if c.args[0] == f"oauth2_state_session:{result.state}"
        )
        assert session_call.args[2] == LINK_SESSION_ID

    async def test_link_provider_without_proof_writes_no_state(
        self, monkeypatch, db_session: AsyncSession, link_user: str
    ):
        """No password, no passkey and no recent verified sign-in → 403
        before any Redis write: no round trip starts."""
        session_manager, oauth2_manager, redis = _mock_managers()
        session_manager.proven_within.return_value = False
        _github_env(monkeypatch)

        with (
            patch.object(me_account.auth_module, "_session_manager", session_manager),
            patch.object(me_account.auth_module, "_oauth2_manager", oauth2_manager),
        ):
            with pytest.raises(AuthorizationError, match="Verify"):
                await link_provider(
                    body=LinkProviderRequest(provider="github"),
                    request=_request(),
                    user=_session(user_id=link_user),
                    db=db_session,
                )
        redis.setex.assert_not_called()

    async def test_link_provider_with_a_wrong_password_writes_no_state(
        self, monkeypatch, db_session: AsyncSession, link_user: str
    ):
        session_manager, oauth2_manager, redis = _mock_managers()
        session_manager.proven_within.return_value = True
        _github_env(monkeypatch)

        with (
            patch.object(me_account.auth_module, "_session_manager", session_manager),
            patch.object(me_account.auth_module, "_oauth2_manager", oauth2_manager),
        ):
            with pytest.raises(AuthorizationError, match="Verify"):
                await link_provider(
                    body=LinkProviderRequest(provider="github", current_password="not-it"),
                    request=_request(),
                    user=_session(user_id=link_user),
                    db=db_session,
                )
        redis.setex.assert_not_called()

    async def test_link_provider_accepts_a_recent_verified_sign_in(
        self, monkeypatch, db_session: AsyncSession, link_user: str
    ):
        session_manager, oauth2_manager, redis = _mock_managers()
        session_manager.proven_within.return_value = True
        _github_env(monkeypatch)

        with (
            patch.object(me_account.auth_module, "_session_manager", session_manager),
            patch.object(me_account.auth_module, "_oauth2_manager", oauth2_manager),
        ):
            result = await link_provider(
                body=LinkProviderRequest(provider="github"),
                request=_request(),
                user=_session(user_id=link_user),
                db=db_session,
            )
        assert result.state
        session_manager.proven_within.assert_called_once()
        assert session_manager.proven_within.call_args.args[:2] == (LINK_SESSION_ID, link_user)
        assert redis.setex.call_count == 5

    async def test_link_provider_refuses_without_session_cookie(
        self, monkeypatch, db_session: AsyncSession, link_user: str
    ):
        """No session cookie on the request → 401 before any Redis write: a
        link that cannot be bound to a browser session is never started."""
        session_manager, oauth2_manager, redis = _mock_managers()
        _github_env(monkeypatch)

        with (
            patch.object(me_account.auth_module, "_session_manager", session_manager),
            patch.object(me_account.auth_module, "_oauth2_manager", oauth2_manager),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await link_provider(
                    body=LinkProviderRequest(provider="github", current_password=LINK_PASSWORD),
                    request=_request(cookie=None),
                    user=_session(user_id=link_user),
                    db=db_session,
                )
        assert exc_info.value.status_code == 401
        redis.setex.assert_not_called()

    async def test_link_provider_google(
        self, monkeypatch, db_session: AsyncSession, link_user: str
    ):
        """Google link → manager-built authorization URL, intent == link."""
        session_manager, oauth2_manager, redis = _mock_managers()
        monkeypatch.setenv("GOOGLE_REDIRECT_URI", "http://localhost:8080/cb")

        with (
            patch.object(me_account.auth_module, "_session_manager", session_manager),
            patch.object(me_account.auth_module, "_oauth2_manager", oauth2_manager),
        ):
            result = await link_provider(
                body=LinkProviderRequest(provider="google", current_password=LINK_PASSWORD),
                request=_request(),
                user=_session(user_id=link_user),
                db=db_session,
            )
        assert result.authorization_url.startswith("https://accounts.google.com/")

    async def test_link_provider_missing_env_does_not_pollute_redis(
        self, monkeypatch, db_session: AsyncSession, link_user: str
    ):
        """Missing GITHUB_CLIENT_ID → 500 BEFORE any Redis write (config is
        resolved before any state key is written, so none are orphaned)."""
        session_manager, oauth2_manager, redis = _mock_managers()
        monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)

        with (
            patch.object(me_account.auth_module, "_session_manager", session_manager),
            patch.object(me_account.auth_module, "_oauth2_manager", oauth2_manager),
        ):
            with pytest.raises(Exception) as exc_info:
                await link_provider(
                    body=LinkProviderRequest(provider="github", current_password=LINK_PASSWORD),
                    request=_request(),
                    user=_session(user_id=link_user),
                    db=db_session,
                )
            assert exc_info.value.status_code == 500  # type: ignore[attr-defined]
        redis.setex.assert_not_called()


class TestProvidersListEndpoint:
    @pytest.mark.asyncio
    async def test_get_providers_lists_linked(self):
        """GET providers → 200 listing the session user's linked providers,
        with datetimes serialized to ISO-8601 Z strings."""
        linked = datetime(2026, 1, 2, 3, 4, 5)  # naive UTC, as stored
        rows = [
            SimpleNamespace(provider="google", linked_at=linked, last_used_at=linked),
            SimpleNamespace(provider="github", linked_at=linked, last_used_at=None),
        ]
        with patch.object(me_account, "AccountLinkingService") as mock_cls:
            mock_cls.return_value.list_providers = AsyncMock(return_value=rows)
            result = await list_providers(user=_session(), db=AsyncMock())

        assert isinstance(result, ProvidersListResponse)
        assert {p.provider for p in result.providers} == {"google", "github"}
        google = next(p for p in result.providers if p.provider == "google")
        assert google.linked_at == "2026-01-02T03:04:05Z"
        assert google.last_used_at == "2026-01-02T03:04:05Z"
        github = next(p for p in result.providers if p.provider == "github")
        assert github.last_used_at is None


class TestUnlinkProviderEndpoint:
    @pytest.mark.asyncio
    async def test_unlink_provider_endpoint(self):
        """Unlinking one of two providers → 200 {"status": "ok"}; the handler
        forwards ip/user-agent to the service for the audit row."""
        tasks = BackgroundTasks()
        with patch.object(me_account, "AccountLinkingService") as mock_cls:
            mock_cls.return_value.unlink = AsyncMock(return_value=None)
            result = await unlink_provider(
                body=UnlinkProviderRequest(provider="github"),
                request=_request(),
                background_tasks=tasks,
                user=_session(),
                db=AsyncMock(),
            )

        assert result.status == "ok"
        _, kwargs = mock_cls.return_value.unlink.call_args
        assert kwargs["provider"] == "github"
        assert kwargs["ip_address"] == "127.0.0.1"
        assert kwargs["user_agent"] == "pytest"
        # Issue #1752: the owner is told a sign-in method was removed.
        (task,) = tasks.tasks
        assert task.func is notify_security_event
        assert task.args == (_session()["user_id"], "sign_in_method_removed")
        assert task.kwargs["sign_in_method"] == "GitHub sign-in"

    @pytest.mark.asyncio
    async def test_unlink_last_method_propagates_conflict(self):
        """Last-method unlink → service raises ConflictError (→ 409 via the
        global exception handler); the handler does not swallow it."""
        with patch.object(me_account, "AccountLinkingService") as mock_cls:
            mock_cls.return_value.unlink = AsyncMock(
                side_effect=ConflictError("Cannot unlink the only remaining sign-in method")
            )
            tasks = BackgroundTasks()
            with pytest.raises(ConflictError) as exc_info:
                await unlink_provider(
                    body=UnlinkProviderRequest(provider="google"),
                    request=_request(),
                    background_tasks=tasks,
                    user=_session(),
                    db=AsyncMock(),
                )
        assert exc_info.value.status_code == 409
        assert tasks.tasks == []  # nothing was removed, nothing to notify

    @pytest.mark.asyncio
    async def test_unlink_not_linked_propagates_not_found(self):
        """Unlinking a provider that isn't linked → NotFoundException (404)."""
        with patch.object(me_account, "AccountLinkingService") as mock_cls:
            mock_cls.return_value.unlink = AsyncMock(
                side_effect=NotFoundException("OAuth provider", resource_id="github")
            )
            with pytest.raises(NotFoundException) as exc_info:
                await unlink_provider(
                    body=UnlinkProviderRequest(provider="github"),
                    request=_request(),
                    background_tasks=BackgroundTasks(),
                    user=_session(),
                    db=AsyncMock(),
                )
        assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_unlink_last_provider_allowed_when_oauth_user_added_a_password(
    db_session: AsyncSession,
):
    """#1678: a password counts as a sign-in method whatever ``auth_method`` says."""
    suffix = uuid4().hex[:8]
    user = await _make_user(db_session, suffix=suffix, password_hash="hashed")
    svc = AccountLinkingService(db_session)
    await svc.link(
        user_id=user.user_id, provider="google", oauth_sub=f"g-{suffix}", email=user.email
    )

    await svc.unlink(user_id=user.user_id, provider="google")

    assert await svc.list_providers(user.user_id) == []


@pytest.mark.asyncio
async def test_unlink_last_provider_refused_with_password_sign_in_off(
    db_session: AsyncSession, monkeypatch
):
    """#3162: with password sign-in off a password is no way in, so the provider stays."""
    from tests.auth._mfa_policy import set_password_login

    set_password_login(monkeypatch, False)
    suffix = uuid4().hex[:8]
    user = await _make_user(db_session, suffix=suffix, password_hash="hashed")
    svc = AccountLinkingService(db_session)
    await svc.link(
        user_id=user.user_id, provider="google", oauth_sub=f"g-{suffix}", email=user.email
    )

    with pytest.raises(ConflictError):
        await svc.unlink(user_id=user.user_id, provider="google")

    assert [row.provider for row in await svc.list_providers(user.user_id)] == ["google"]


@pytest.mark.asyncio
async def test_unlink_refused_when_only_an_unconfigured_provider_would_remain(
    db_session: AsyncSession, monkeypatch
):
    """#3162: a provider whose client id is unset is no way in, so it is not a survivor."""
    from tests.auth._mfa_policy import set_providers

    set_providers(monkeypatch, "google")
    suffix = uuid4().hex[:8]
    user = await _make_user(db_session, suffix=suffix, auth_provider="google")
    svc = AccountLinkingService(db_session)
    await svc.link(
        user_id=user.user_id, provider="google", oauth_sub=f"g-{suffix}", email=user.email
    )
    await svc.link(
        user_id=user.user_id, provider="github", oauth_sub=f"h-{suffix}", email=user.email
    )

    with pytest.raises(ConflictError):
        await svc.unlink(user_id=user.user_id, provider="google")

    # The unconfigured one can go: the configured provider remains.
    await svc.unlink(user_id=user.user_id, provider="github")
    assert [row.provider for row in await svc.list_providers(user.user_id)] == ["google"]


@pytest.mark.asyncio
async def test_unlink_last_provider_refused_for_password_primary_without_hash(
    db_session: AsyncSession,
):
    """#1678: ``auth_method='password'`` alone is not a usable method."""
    suffix = uuid4().hex[:8]
    user = await _make_user(
        db_session, suffix=suffix, auth_method="password", auth_provider=None, password_hash=None
    )
    svc = AccountLinkingService(db_session)
    await svc.link(
        user_id=user.user_id, provider="github", oauth_sub=f"gh-{suffix}", email=user.email
    )

    with pytest.raises(ConflictError):
        await svc.unlink(user_id=user.user_id, provider="github")


@pytest.mark.asyncio
async def test_sign_in_owner_is_the_linked_account_not_a_stale_same_sub_row(
    db_session: AsyncSession,
):
    """#1805: a link row wins over a leftover ``users`` row keyed by the sub.

    The OAuth callbacks open the session for this owner, so a stale row whose
    ``user_id`` equals the provider sub must not capture the sign-in.
    """
    from api.routes.auth import _owning_user

    suffix = uuid4().hex[:8]
    owner = await _make_user(db_session, suffix=f"own-{suffix}")
    sub = f"gh-{suffix}"
    stale = User(
        email=f"stale-{suffix}@example.com",
        user_id=sub,
        name="Stale",
        role="user",
        auth_method="oauth",
        auth_provider="github",
    )
    db_session.add(stale)
    await db_session.commit()
    await AccountLinkingService(db_session).link(
        user_id=owner.user_id,
        provider="github",
        oauth_sub=sub,
        email=owner.email,
        ip_address="1.2.3.4",
        user_agent="pytest",
    )

    resolved = await _owning_user(db_session, "github", sub)
    assert (resolved.user_id, resolved.email) == (owner.user_id, owner.email)
    # #1875: the owner's own profile, and when the identity was attached.
    assert (resolved.name, resolved.picture) == (owner.name, owner.picture)
    assert resolved.provider_linked_at is not None
    assert abs(utcnow() - resolved.provider_linked_at) < timedelta(minutes=1)
    assert resolved.account_created_at is not None
    # #3202: the internal row id the sign-in log lines carry, in its own field.
    assert resolved.account_id == owner.id
    # The fallback for a provider without link rows: the row keyed by the sub,
    # with no link time, and its own row id last.
    fallback = await _owning_user(db_session, "legacy", sub)
    assert (fallback.user_id, fallback.email) == (sub, stale.email)
    assert fallback.provider_linked_at is None
    assert fallback.account_created_at is not None
    assert fallback.account_id == stale.id
    # An identity with no link row owns nothing — the row keyed by its sub is
    # the account that removed this sign-in method, not this identity's.
    unlinked = User(
        email=f"unlinked-{suffix}@example.com",
        user_id=f"gh2-{suffix}",
        name="Unlinked",
        role="user",
        auth_method="oauth",
        auth_provider="github",
    )
    db_session.add(unlinked)
    await db_session.commit()
    assert await _owning_user(db_session, "github", unlinked.user_id) is None


# --- #1811: a linked provider's sign-in never rewrites the owner's profile ---


@contextmanager
def _sign_in_session(db: AsyncSession):
    """Route ``RoleManager.ensure_user`` onto the test session; capture notices."""

    async def _fake_get_db():
        yield db

    with (
        patch("db.base.get_db", new=_fake_get_db),
        patch("services.security_notification_service.spawn_email_change_notification") as notify,
    ):
        yield notify


async def _owner_with_github_link(
    db: AsyncSession, suffix: str, *, verified: bool = True
) -> tuple[User, str]:
    """A google-primary account (link row sub == user_id) with github linked."""
    owner = await _make_user(db, suffix=suffix)
    owner.email_verified_at = utcnow() if verified else None
    owner.last_login_at = datetime(2020, 1, 1)
    db.add(UserOAuthProvider(user_id=owner.user_id, provider="google", oauth_sub=owner.user_id))
    await db.commit()
    gh_sub = f"gh-{suffix}"
    await AccountLinkingService(db).link(
        user_id=owner.user_id, provider="github", oauth_sub=gh_sub, email=owner.email
    )
    return owner, gh_sub


async def _reload(db: AsyncSession, user_id: str) -> User:
    return (
        await db.execute(
            select(User).filter_by(user_id=user_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_linked_provider_sign_in_keeps_owner_email_and_name(db_session: AsyncSession):
    suffix = uuid4().hex[:8]
    owner, gh_sub = await _owner_with_github_link(db_session, suffix)
    old_email, old_name = owner.email, owner.name
    link = (
        await db_session.execute(
            select(UserOAuthProvider).filter_by(provider="github", oauth_sub=gh_sub)
        )
    ).scalar_one()
    link.last_used_at = datetime(2020, 1, 1)
    await db_session.commit()

    with _sign_in_session(db_session) as notify:
        role = await RoleManager(use_postgres=True).ensure_user(
            email=f"other-{suffix}@github.example",
            user_id=gh_sub,
            name="gh-handle",
            auth_provider="github",
            email_verified=True,
        )

    assert role == Role.USER
    user = await _reload(db_session, owner.user_id)
    assert user.email == old_email
    assert user.name == old_name
    assert user.last_login_at is not None and user.last_login_at > datetime(2020, 1, 1)
    notify.assert_not_called()
    assert await _audit_rows(db_session, owner.user_id, "oauth_user_email_synced") == []
    link = (
        await db_session.execute(
            select(UserOAuthProvider)
            .filter_by(provider="github", oauth_sub=gh_sub)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert link.last_used_at is not None and link.last_used_at > datetime(2020, 1, 1)


@pytest.mark.asyncio
async def test_primary_provider_sign_in_still_syncs_verified_email(db_session: AsyncSession):
    suffix = uuid4().hex[:8]
    owner, _ = await _owner_with_github_link(db_session, suffix)
    new_email = f"moved-{suffix}@example.com"

    with _sign_in_session(db_session) as notify:
        await RoleManager(use_postgres=True).ensure_user(
            email=new_email,
            user_id=owner.user_id,
            name="Renamed",
            auth_provider="google",
            email_verified=True,
        )

    user = await _reload(db_session, owner.user_id)
    assert user.email == new_email
    assert user.name == "Renamed"
    notify.assert_called_once()
    assert len(await _audit_rows(db_session, owner.user_id, "oauth_user_email_synced")) == 1


@pytest.mark.asyncio
async def test_attached_provider_syncs_nothing_after_the_original_is_unlinked(
    db_session: AsyncSession,
):
    """A session attaches github, then unlinks the owner's primary (google, the
    identity the account was created with). The pointer is cleared rather than
    moved to github, so a github sign-in — now or once its link is older than
    the window — syncs neither email nor name."""
    suffix = uuid4().hex[:8]
    owner, gh_sub = await _owner_with_github_link(db_session, suffix)
    old_email, old_name = owner.email, owner.name
    await AccountLinkingService(db_session).unlink(user_id=owner.user_id, provider="google")
    assert (await _reload(db_session, owner.user_id)).auth_provider is None
    link = (
        await db_session.execute(
            select(UserOAuthProvider).filter_by(provider="github", oauth_sub=gh_sub)
        )
    ).scalar_one()
    link.linked_at = utcnow() - timedelta(minutes=11)
    await db_session.commit()

    with _sign_in_session(db_session) as notify:
        await RoleManager(use_postgres=True).ensure_user(
            email=f"gh-primary-{suffix}@example.com",
            user_id=gh_sub,
            name="gh-handle",
            auth_provider="github",
            email_verified=True,
        )

    user = await _reload(db_session, owner.user_id)
    assert user.auth_provider is None
    assert user.email == old_email
    assert user.name == old_name
    notify.assert_not_called()
    assert await _audit_rows(db_session, owner.user_id, "oauth_user_email_synced") == []


@pytest.mark.asyncio
async def test_linked_provider_with_another_accounts_email_signs_in(db_session: AsyncSession):
    """#1811: the secondary's address is never written, so no 409 on sign-in."""
    suffix = uuid4().hex[:8]
    owner, gh_sub = await _owner_with_github_link(db_session, suffix)
    other = await _make_user(db_session, suffix=f"other-{suffix}")

    with _sign_in_session(db_session) as notify:
        role = await RoleManager(use_postgres=True).ensure_user(
            email=other.email,
            user_id=gh_sub,
            auth_provider="github",
            email_verified=True,
        )

    assert role == Role.USER
    assert (await _reload(db_session, owner.user_id)).email == owner.email
    notify.assert_not_called()


@pytest.mark.asyncio
async def test_linked_provider_other_address_leaves_owner_unverified(db_session: AsyncSession):
    """#1811: a linked IdP attesting a different address verifies nothing."""
    suffix = uuid4().hex[:8]
    owner, gh_sub = await _owner_with_github_link(db_session, suffix, verified=False)

    with _sign_in_session(db_session):
        await RoleManager(use_postgres=True).ensure_user(
            email=f"other-{suffix}@github.example",
            user_id=gh_sub,
            auth_provider="github",
            email_verified=True,
        )

    assert (await _reload(db_session, owner.user_id)).email_verified_at is None


@pytest.mark.asyncio
async def test_linked_provider_same_address_verifies_owner(db_session: AsyncSession):
    """#1811: a linked IdP attesting the owner's own address marks it verified."""
    suffix = uuid4().hex[:8]
    owner, gh_sub = await _owner_with_github_link(db_session, suffix, verified=False)

    with _sign_in_session(db_session):
        await RoleManager(use_postgres=True).ensure_user(
            email=owner.email,
            user_id=gh_sub,
            auth_provider="github",
            email_verified=True,
        )

    assert (await _reload(db_session, owner.user_id)).email_verified_at is not None


# --- #1875: an OAuth account with no primary provider gets one back ----------


async def _oauth_account_without_primary(
    db: AsyncSession, suffix: str, *, linked: timedelta, oauth_sub: str | None = None
) -> tuple[User, str]:
    """An OAuth account whose last provider was unlinked (it has a password),
    then given a provider row ``linked`` ago: a live provider row,
    ``auth_provider`` NULL — the state every relink left behind before #1875.

    By default the row is another identity (its sub is not the ``user_id``),
    as ``link-provider`` attaches; pass ``oauth_sub=owner.user_id`` for the
    identity the account was created with."""
    owner = await _make_user(db, suffix=suffix, password_hash="x")
    owner.email_verified_at = utcnow()
    gh_sub = oauth_sub or f"gh-{suffix}"
    db.add(
        UserOAuthProvider(
            user_id=owner.user_id,
            provider="github",
            oauth_sub=gh_sub,
            linked_at=utcnow() - linked,
        )
    )
    owner.auth_provider = None
    await db.commit()
    return owner, gh_sub


@pytest.mark.asyncio
async def test_sign_in_adopts_the_original_identity_of_an_oauth_account_without_one(
    db_session: AsyncSession,
):
    """The identity the account was created with (its sub is the ``user_id``),
    attached again after an unlink and older than the window: adopted, syncs."""
    suffix = uuid4().hex[:8]
    owner, gh_sub = await _oauth_account_without_primary(
        db_session, suffix, linked=timedelta(minutes=11), oauth_sub=f"u-{suffix}"
    )
    assert gh_sub == owner.user_id
    new_email = f"moved-{suffix}@example.com"

    with _sign_in_session(db_session):
        await RoleManager(use_postgres=True).ensure_user(
            email=new_email,
            user_id=gh_sub,
            name="Renamed",
            auth_provider="github",
            email_verified=True,
        )

    user = await _reload(db_session, owner.user_id)
    assert user.auth_provider == "github"
    assert user.email == new_email
    assert user.name == "Renamed"
    assert len(await _audit_rows(db_session, owner.user_id, "oauth_user_email_synced")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [timedelta(minutes=11), timedelta(days=400)])
async def test_sign_in_through_a_provider_attached_later_never_adopts_it(
    db_session: AsyncSession, linked: timedelta
):
    """A provider attached to the account through ``link-provider`` (its sub
    is not the ``user_id``) does not become primary once its link is older
    than the window either: whoever held a session could have attached it.
    It signs in as a linked provider; email and name stay the account's."""
    suffix = uuid4().hex[:8]
    owner, gh_sub = await _oauth_account_without_primary(db_session, suffix, linked=linked)
    old_email, old_name = owner.email, owner.name

    with _sign_in_session(db_session) as notify:
        role = await RoleManager(use_postgres=True).ensure_user(
            email=f"moved-{suffix}@example.com",
            user_id=gh_sub,
            name="Renamed",
            auth_provider="github",
            email_verified=True,
        )

    assert role == Role.USER
    user = await _reload(db_session, owner.user_id)
    assert user.auth_provider is None
    assert user.email == old_email
    assert user.name == old_name
    notify.assert_not_called()
    assert await _audit_rows(db_session, owner.user_id, "oauth_user_email_synced") == []


@pytest.mark.asyncio
async def test_sign_in_through_a_freshly_linked_provider_adopts_nothing(
    db_session: AsyncSession,
):
    """A provider row younger than the identity-link window signs in, but does
    not become primary: email and name stay the account's."""
    suffix = uuid4().hex[:8]
    owner, gh_sub = await _oauth_account_without_primary(
        db_session, suffix, linked=timedelta(minutes=3)
    )
    old_email, old_name = owner.email, owner.name

    with _sign_in_session(db_session) as notify:
        role = await RoleManager(use_postgres=True).ensure_user(
            email=f"moved-{suffix}@example.com",
            user_id=gh_sub,
            name="Renamed",
            auth_provider="github",
            email_verified=True,
        )

    assert role == Role.USER
    user = await _reload(db_session, owner.user_id)
    assert user.auth_provider is None
    assert user.email == old_email
    assert user.name == old_name
    notify.assert_not_called()
    assert await _audit_rows(db_session, owner.user_id, "oauth_user_email_synced") == []


@pytest.mark.asyncio
async def test_sign_in_through_the_original_identity_adopts_it(db_session: AsyncSession):
    """The identity the account was created with: its sub is the ``user_id``
    and its row carries the account's creation time."""
    suffix = uuid4().hex[:8]
    owner = await _make_user(db_session, suffix=suffix)
    await db_session.refresh(owner)
    db_session.add(
        UserOAuthProvider(
            user_id=owner.user_id,
            provider="google",
            oauth_sub=owner.user_id,
            linked_at=owner.created_at,
        )
    )
    owner.auth_provider = None
    await db_session.commit()
    new_email = f"moved-{suffix}@example.com"

    with _sign_in_session(db_session):
        await RoleManager(use_postgres=True).ensure_user(
            email=new_email,
            user_id=owner.user_id,
            auth_provider="google",
            email_verified=True,
        )

    user = await _reload(db_session, owner.user_id)
    assert user.auth_provider == "google"
    assert user.email == new_email


@pytest.mark.asyncio
async def test_sign_in_leaves_a_password_account_without_a_primary_provider(
    db_session: AsyncSession,
):
    """A password account that linked a provider keeps its own email and name."""
    suffix = uuid4().hex[:8]
    owner = await _make_user(
        db_session, suffix=suffix, auth_method="password", auth_provider=None, password_hash="x"
    )
    old_email = owner.email
    gh_sub = f"gh-{suffix}"
    await AccountLinkingService(db_session).link(
        user_id=owner.user_id, provider="github", oauth_sub=gh_sub, email=owner.email
    )

    with _sign_in_session(db_session):
        await RoleManager(use_postgres=True).ensure_user(
            email=f"other-{suffix}@github.example",
            user_id=gh_sub,
            name="gh-handle",
            auth_provider="github",
            email_verified=True,
        )

    user = await _reload(db_session, owner.user_id)
    assert user.auth_provider is None
    assert user.email == old_email


@pytest.mark.asyncio
async def test_relinking_after_the_last_provider_was_unlinked_leaves_the_pointer_unset(
    db_session: AsyncSession,
):
    suffix = uuid4().hex[:8]
    owner = await _make_user(db_session, suffix=suffix, password_hash="x")
    db_session.add(
        UserOAuthProvider(user_id=owner.user_id, provider="google", oauth_sub=owner.user_id)
    )
    await db_session.commit()
    service = AccountLinkingService(db_session)
    await service.unlink(user_id=owner.user_id, provider="google")
    assert (await _reload(db_session, owner.user_id)).auth_provider is None

    await service.link(
        user_id=owner.user_id, provider="github", oauth_sub=f"gh-{suffix}", email=owner.email
    )

    # Linking alone never makes a provider primary; a later sign-in through
    # the account's original identity does (see the sign-in tests above).
    assert (await _reload(db_session, owner.user_id)).auth_provider is None


@pytest.mark.asyncio
async def test_a_provider_attached_with_link_provider_never_becomes_primary(
    db_session: AsyncSession,
):
    """The whole path: an OAuth account with no primary provider attaches
    another identity through ``AccountLinkingService.link`` (as the
    ``link-provider`` callback does); once the link is older than the window
    the identity signs in, and the account's email and name are still its own."""
    suffix = uuid4().hex[:8]
    owner = await _make_user(db_session, suffix=suffix, auth_provider=None, password_hash="x")
    owner.email_verified_at = utcnow()
    await db_session.commit()
    old_email, old_name = owner.email, owner.name
    gh_sub = f"gh-{suffix}"
    await AccountLinkingService(db_session).link(
        user_id=owner.user_id, provider="github", oauth_sub=gh_sub, email=owner.email
    )
    link = (
        await db_session.execute(
            select(UserOAuthProvider).filter_by(provider="github", oauth_sub=gh_sub)
        )
    ).scalar_one()
    link.linked_at = utcnow() - timedelta(minutes=11)
    await db_session.commit()

    with _sign_in_session(db_session) as notify:
        await RoleManager(use_postgres=True).ensure_user(
            email=f"moved-{suffix}@example.com",
            user_id=gh_sub,
            name="Renamed",
            auth_provider="github",
            email_verified=True,
        )

    user = await _reload(db_session, owner.user_id)
    assert user.auth_provider is None
    assert user.email == old_email
    assert user.name == old_name
    notify.assert_not_called()


@pytest.mark.asyncio
async def test_linking_a_second_provider_keeps_the_primary_pointer(db_session: AsyncSession):
    suffix = uuid4().hex[:8]
    owner, _ = await _owner_with_github_link(db_session, suffix)

    assert (await _reload(db_session, owner.user_id)).auth_provider == "google"
