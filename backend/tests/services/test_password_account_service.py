"""PasswordAccountService against real Postgres (Issue #1678).

Reset, set-up, change and remove flows; the link rules (single use, expiry,
address changed since sending); the last-method guard; that no flow creates a
user; and that neither the token nor the link nor a password reaches the logs.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
import pytest_asyncio
import structlog
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.oauth2_bearer import find_active_oauth_token
from auth.password import hash_password, verify_password
from models.auth import (
    AuditLog,
    EmailActionToken,
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
    User,
    UserOAuthProvider,
    WebAuthnCredential,
)
from services import password_account_service as password_service_module
from services.email_action_token_service import EmailActionTokenService
from services.email_service import LoggingEmailService
from services.password_account_service import PasswordAccountService, process_reset_request
from utils.datetime import utcnow
from utils.exceptions import (
    ConflictError,
    CurrentPasswordMismatchError,
    EmailDispatchError,
    PasswordLinkInvalidError,
    PasswordSetupNotAllowedError,
    ValidationError,
)
from utils.hashing import sha256_hex

OLD = "Old-Password-123!"
NEW = "New-Password-456!"

pytestmark = pytest.mark.asyncio(loop_scope="session")


class _Made:
    def __init__(self) -> None:
        self.user_ids: list[str] = []


@pytest_asyncio.fixture(loop_scope="session")
async def made(db_session: AsyncSession) -> AsyncIterator[_Made]:
    record = _Made()
    yield record
    await db_session.rollback()
    if record.user_ids:
        await db_session.execute(delete(AuditLog).where(AuditLog.user_id.in_(record.user_ids)))
        await db_session.execute(delete(User).where(User.user_id.in_(record.user_ids)))
        await db_session.commit()


async def _user(
    db: AsyncSession,
    made: _Made,
    *,
    password: str | None = OLD,
    verified: bool = True,
    email: str | None = None,
    provider: str | None = None,
) -> User:
    uid = f"u_{uuid4().hex[:10]}"
    user = User(
        user_id=uid,
        email=email or f"{uid}@pw.example",
        name="PW",
        role="user",
        is_initial_admin=False,
        auth_method="oauth",
        password_hash=hash_password(password) if password else None,
        email_verified_at=utcnow() if verified else None,
    )
    db.add(user)
    if provider:
        db.add(UserOAuthProvider(user_id=uid, provider=provider, oauth_sub=f"sub-{uid}"))
    await db.commit()
    made.user_ids.append(uid)
    return user


def _token_from(url: str) -> str:
    return parse_qs(urlparse(url).query)["token"][0]


async def _user_count(db: AsyncSession) -> int:
    return int(await db.scalar(select(func.count()).select_from(User)) or 0)


def _email() -> AsyncMock:
    email = AsyncMock()
    email.send_password_reset = AsyncMock(return_value=True)
    email.send_password_setup = AsyncMock(return_value=True)
    return email


async def _reload(db: AsyncSession, user_id: str) -> User:
    db.expire_all()
    return (await db.execute(select(User).where(User.user_id == user_id))).scalar_one()


# ---------------------------------------------------------------------------
# Reset
# ---------------------------------------------------------------------------


class TestReset:
    async def test_full_flow(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made)
        before = await _user_count(db_session)
        email = _email()
        service = PasswordAccountService(db_session, email_service=email)

        pending = await service.request_reset(email=f"  {user.email.upper()} ")
        assert pending is not None
        assert pending.to_email == user.email
        assert pending.expires_in_minutes == 30
        assert "/password/reset?token=" in pending.reset_url
        await service.send_reset_email(pending)
        email.send_password_reset.assert_awaited_once()

        user_id = await service.complete_reset(
            raw_token=_token_from(pending.reset_url), new_password=NEW
        )
        assert user_id == user.user_id
        refreshed = await _reload(db_session, user.user_id)
        assert refreshed.password_hash and verify_password(NEW, refreshed.password_hash)
        assert await _user_count(db_session) == before

    @pytest.mark.parametrize("kind", ["unknown", "unverified", "no_password", "local"])
    async def test_ineligible_addresses_get_nothing(
        self, db_session: AsyncSession, made: _Made, kind: str
    ) -> None:
        if kind == "unknown":
            address = f"nobody-{uuid4().hex[:6]}@pw.example"
        elif kind == "unverified":
            address = (await _user(db_session, made, verified=False)).email
        elif kind == "no_password":
            address = (await _user(db_session, made, password=None)).email
        else:
            address = (await _user(db_session, made, email=f"x{uuid4().hex[:6]}@local")).email
        rows_before = await db_session.scalar(select(func.count()).select_from(EmailActionToken))

        pending = await PasswordAccountService(db_session, email_service=_email()).request_reset(
            email=address
        )

        assert pending is None
        rows_after = await db_session.scalar(select(func.count()).select_from(EmailActionToken))
        assert rows_after == rows_before

    async def test_link_works_once(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made)
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None
        token = _token_from(pending.reset_url)

        await service.complete_reset(raw_token=token, new_password=NEW)
        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_reset(raw_token=token, new_password="Another-Pass-789!")

    async def test_expired_link(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made)
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None
        token = _token_from(pending.reset_url)
        await db_session.execute(
            update(EmailActionToken)
            .where(EmailActionToken.token_hash == sha256_hex(token))
            .values(expires_at=utcnow() - timedelta(seconds=1))
        )
        await db_session.commit()

        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_reset(raw_token=token, new_password=NEW)

    async def test_policy_failure_keeps_the_link(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None
        token = _token_from(pending.reset_url)

        with pytest.raises(ValidationError):
            await service.complete_reset(raw_token=token, new_password="weak")
        await service.complete_reset(raw_token=token, new_password=NEW)

    async def test_link_dies_when_the_email_changed(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None
        await db_session.execute(
            update(User)
            .where(User.user_id == user.user_id)
            .values(email=f"moved-{uuid4().hex[:6]}@pw.example")
        )
        await db_session.commit()

        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_reset(raw_token=_token_from(pending.reset_url), new_password=NEW)

    async def test_a_newer_request_invalidates_the_older_link(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        service = PasswordAccountService(db_session, email_service=_email())
        first = await service.request_reset(email=user.email)
        second = await service.request_reset(email=user.email)
        assert first is not None and second is not None
        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_reset(raw_token=_token_from(first.reset_url), new_password=NEW)
        await service.complete_reset(raw_token=_token_from(second.reset_url), new_password=NEW)

    async def test_a_setup_link_is_not_a_reset_link(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made, password=None)
        email = _email()
        service = PasswordAccountService(db_session, email_service=email)
        await service.request_setup(user_id=user.user_id)
        token = _token_from(email.send_password_setup.await_args.kwargs["setup_url"])
        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_reset(raw_token=token, new_password=NEW)

    async def test_send_failure_is_swallowed(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made)
        email = _email()
        email.send_password_reset = AsyncMock(side_effect=RuntimeError("boom"))
        service = PasswordAccountService(db_session, email_service=email)
        pending = await service.request_reset(email=user.email)
        assert pending is not None
        await service.send_reset_email(pending)  # does not raise


# ---------------------------------------------------------------------------
# Reset revokes OAuth grants (#1738)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(loop_scope="session")
async def oauth_client(db_session: AsyncSession) -> AsyncIterator[str]:
    client_id = f"pw-reset-{uuid4().hex[:10]}"
    db_session.add(
        OAuth2Client(
            client_id=client_id,
            client_secret_hash="",
            client_name="Reset test client",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope="memory:read",
            redirect_uris=["https://client.example/cb"],
            token_endpoint_auth_method="none",
            provider="claude",
        )
    )
    await db_session.commit()
    yield client_id
    await db_session.rollback()
    # Tokens and device codes cascade with the client; codes have no FK.
    await db_session.execute(
        delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.client_id == client_id)
    )
    await db_session.execute(delete(OAuth2Client).where(OAuth2Client.client_id == client_id))
    await db_session.commit()


def _passkey(user_id: str) -> WebAuthnCredential:
    return WebAuthnCredential(
        user_id=user_id,
        credential_id=uuid4().bytes,
        public_key=b"public-key",
        sign_count=0,
        transports=["internal"],
        aaguid=str(uuid4()),
        backup_eligible=False,
        backup_state=False,
        name="Passkey",
    )


async def _grants(db: AsyncSession, client_id: str, user_id: str) -> str:
    """Give ``user_id`` a live token, a pending code and an approved device code.

    Returns the access token (plain values only: the rows expire on commit).
    """
    suffix = uuid4().hex
    db.add(
        OAuth2Token(
            client_id=client_id,
            user_id=user_id,
            access_token=f"at-{suffix}",
            refresh_token=f"rt-{suffix}",
            scope="memory:read",
            expires_in=3600,
        )
    )
    db.add(
        OAuth2AuthorizationCode(
            code=f"code-{suffix}",
            client_id=client_id,
            user_id=user_id,
            redirect_uri="https://client.example/cb",
            scope="memory:read",
            expires_at=utcnow() + timedelta(minutes=5),
        )
    )
    db.add(
        OAuth2DeviceCode(
            device_code=f"dc-{suffix}",
            user_code=suffix[:8].upper(),
            client_id=client_id,
            user_id=user_id,
            scope="memory:read",
            expires_at=utcnow() + timedelta(minutes=10),
            authorized_at=utcnow(),
        )
    )
    await db.commit()
    return f"at-{suffix}"


async def _pending_grants(db: AsyncSession, user_id: str) -> tuple[int, int]:
    codes = await db.scalar(
        select(func.count())
        .select_from(OAuth2AuthorizationCode)
        .where(OAuth2AuthorizationCode.user_id == user_id)
    )
    devices = await db.scalar(
        select(func.count())
        .select_from(OAuth2DeviceCode)
        .where(OAuth2DeviceCode.user_id == user_id)
    )
    return int(codes or 0), int(devices or 0)


async def _wait_until_blocked(
    async_engine, timeout: float = 10.0, *, blocked_by: int | None = None
) -> None:
    """Wait until some backend of this database is waiting on a row lock.

    With ``blocked_by`` (a backend pid), wait for a backend that pid is
    blocking — so another test's lock wait cannot satisfy the probe.
    """
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    deadline = asyncio.get_running_loop().time() + timeout
    query = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        + (
            " AND pg_blocking_pids(pid) @> ARRAY[CAST(:pid AS int)]"
            if blocked_by is not None
            else ""
        )
    )
    params = {"pid": blocked_by} if blocked_by is not None else {}
    async with factory() as probe:
        while True:
            waiting = await probe.scalar(query, params)
            await probe.rollback()
            if waiting:
                return
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("nobody waited on the lock")
            await asyncio.sleep(0.05)


class TestResetRevokesOAuthGrants:
    async def test_reset_revokes_the_users_tokens_and_pending_grants(
        self, db_session: AsyncSession, made: _Made, oauth_client: str
    ) -> None:
        user = await _user(db_session, made)
        other = await _user(db_session, made)
        uid, other_uid = user.user_id, other.user_id
        access = await _grants(db_session, oauth_client, uid)
        theirs = await _grants(db_session, oauth_client, other_uid)
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None

        await service.complete_reset(raw_token=_token_from(pending.reset_url), new_password=NEW)

        db_session.expire_all()
        assert await find_active_oauth_token(access, db_session, host_profile="default") is None
        revoked = (
            await db_session.execute(select(OAuth2Token).where(OAuth2Token.access_token == access))
        ).scalar_one()
        assert revoked.revoked is True
        assert revoked.access_token_revoked_at is not None
        assert revoked.refresh_token_revoked_at is not None
        assert not revoked.is_refresh_token_active()
        assert await _pending_grants(db_session, uid) == (0, 0)
        # Another account's grants are untouched.
        assert await find_active_oauth_token(theirs, db_session, host_profile="default") is not None
        assert await _pending_grants(db_session, other_uid) == (1, 1)

    async def test_reset_forgets_the_accounts_known_devices(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        # #1769: after a reset every browser is a new device again — the next
        # sign-in from each, the attacker's included, emails the owner.
        from models.auth import UserKnownDevice

        user = await _user(db_session, made)
        other = await _user(db_session, made)
        now = utcnow()
        for uid in (user.user_id, other.user_id):
            db_session.add(
                UserKnownDevice(user_id=uid, device_hash="d" * 64, first_seen=now, last_seen=now)
            )
        await db_session.flush()
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None

        await service.complete_reset(raw_token=_token_from(pending.reset_url), new_password=NEW)

        remaining = (
            (
                await db_session.execute(
                    select(UserKnownDevice.user_id).where(
                        UserKnownDevice.user_id.in_([user.user_id, other.user_id])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert remaining == [other.user_id]

    async def test_reset_removes_the_accounts_passkeys(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        # #2660: a passkey registered from a stolen session must not outlive
        # the reset; it would still sign in, without TOTP.
        user = await _user(db_session, made)
        other = await _user(db_session, made)
        for uid in (user.user_id, user.user_id, other.user_id):
            db_session.add(_passkey(uid))
        await db_session.flush()
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None

        await service.complete_reset(raw_token=_token_from(pending.reset_url), new_password=NEW)

        remaining = (
            (
                await db_session.execute(
                    select(WebAuthnCredential.user_id).where(
                        WebAuthnCredential.user_id.in_([user.user_id, other.user_id])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert remaining == [other.user_id]
        # The deletion is audited like the profile's own removal, so an
        # investigation sees it next to `password_reset`.
        audited = await db_session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.user_id == user.user_id, AuditLog.action == "passkey_removed")
        )
        assert audited == 1

    async def test_reset_unlinks_the_accounts_providers(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made, provider="google")
        other = await _user(db_session, made, provider="google")
        uid, other_uid = user.user_id, other.user_id
        db_session.add(UserOAuthProvider(user_id=uid, provider="github", oauth_sub=f"gh-{uid}"))
        user.auth_provider = "google"
        await db_session.commit()
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None

        await service.complete_reset(raw_token=_token_from(pending.reset_url), new_password=NEW)

        db_session.expire_all()
        remaining = (
            (
                await db_session.execute(
                    select(UserOAuthProvider.user_id).where(
                        UserOAuthProvider.user_id.in_([uid, other_uid])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert remaining == [other_uid]
        refreshed = await _reload(db_session, uid)
        assert refreshed.auth_provider is None
        rows = (
            await db_session.execute(
                select(AuditLog.user_email, AuditLog.resource)
                .where(AuditLog.user_id == uid, AuditLog.action == "oauth_provider_unlinked")
                .order_by(AuditLog.resource)
            )
        ).all()
        assert [tuple(row) for row in rows] == [
            ("email-link", "oauth_provider:github"),
            ("email-link", "oauth_provider:google"),
        ]

    async def test_setup_keeps_the_providers(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made, password=None, provider="github")
        uid = user.user_id
        user.auth_provider = "github"
        await db_session.commit()
        email = _email()
        service = PasswordAccountService(db_session, email_service=email)
        await service.request_setup(user_id=uid)
        token = _token_from(email.send_password_setup.await_args.kwargs["setup_url"])

        await service.complete_setup(raw_token=token, new_password=NEW)

        db_session.expire_all()
        providers = await db_session.scalar(
            select(func.count())
            .select_from(UserOAuthProvider)
            .where(UserOAuthProvider.user_id == uid)
        )
        assert providers == 1
        assert (await _reload(db_session, uid)).auth_provider == "github"

    async def test_revocation_rolls_back_with_the_reset(
        self, db_session: AsyncSession, made: _Made, oauth_client: str
    ) -> None:
        user = await _user(db_session, made, provider="google")
        uid = user.user_id
        db_session.add(_passkey(uid))
        token = await _grants(db_session, oauth_client, uid)  # commits the passkey too
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None

        def fail(_user_id: str) -> None:
            raise _RevocationFailed()

        with pytest.raises(_RevocationFailed):
            await service.complete_reset(
                raw_token=_token_from(pending.reset_url), new_password=NEW, revoke_sessions=fail
            )

        db_session.expire_all()
        assert await find_active_oauth_token(token, db_session, host_profile="default") is not None
        assert await _pending_grants(db_session, uid) == (1, 1)
        passkeys = await db_session.scalar(
            select(func.count())
            .select_from(WebAuthnCredential)
            .where(WebAuthnCredential.user_id == uid)
        )
        assert passkeys == 1
        providers = await db_session.scalar(
            select(func.count())
            .select_from(UserOAuthProvider)
            .where(UserOAuthProvider.user_id == uid)
        )
        assert providers == 1

    async def test_keeps_earlier_revocation_times(
        self, db_session: AsyncSession, made: _Made, oauth_client: str
    ) -> None:
        # A rotated token (timestamps set, ``revoked`` still false) keeps the
        # time it was revoked at; only live tokens are counted.
        user = await _user(db_session, made)
        uid = user.user_id
        live = await _grants(db_session, oauth_client, uid)
        rotated_at = utcnow() - timedelta(days=3)
        db_session.add(
            OAuth2Token(
                client_id=oauth_client,
                user_id=uid,
                access_token=f"at-old-{uuid4().hex}",
                refresh_token=f"rt-old-{uuid4().hex}",
                scope="memory:read",
                expires_in=3600,
                access_token_revoked_at=rotated_at,
                refresh_token_revoked_at=rotated_at,
            )
        )
        await db_session.commit()
        service = PasswordAccountService(db_session, email_service=_email())

        revoked = await service._revoke_oauth_grants(uid)
        await db_session.commit()

        assert revoked == 1
        db_session.expire_all()
        rows = (
            (await db_session.execute(select(OAuth2Token).where(OAuth2Token.user_id == uid)))
            .scalars()
            .all()
        )
        old = next(r for r in rows if r.access_token != live)
        assert old.access_token_revoked_at == rotated_at
        assert old.refresh_token_revoked_at == rotated_at
        assert not old.is_refresh_token_active() and old.is_revoked()

    async def test_reset_revokes_through_the_shared_revoker_in_lock_order(self) -> None:
        # One revoker owns the order (#1770): the owner's users row FOR UPDATE
        # first (every grant writer share-locks it before writing), then the
        # DELETEs, which wait for an in-flight exchange, then the UPDATE — a
        # later statement that sees the token the exchange stored.
        db = AsyncMock()
        db.execute = AsyncMock(return_value=type("R", (), {"rowcount": 0})())
        await PasswordAccountService(db)._revoke_oauth_grants("u-order")
        statements = [call.args[0] for call in db.execute.await_args_list]
        kinds = [type(stmt).__name__ for stmt in statements]
        assert kinds == ["Select", "Delete", "Delete", "Update", "Update"]
        lock, *writes = statements
        assert lock.get_final_froms()[0].name == "users"
        assert lock._for_update_arg is not None and not lock._for_update_arg.read
        assert [w.table.name for w in writes] == [
            "oauth_authorization_codes",
            "oauth_device_codes",
            "oauth_tokens",
            "oidc_grants",
        ]

    async def test_a_code_exchange_racing_the_reset_is_revoked(
        self, db_session: AsyncSession, made: _Made, oauth_client: str, async_engine
    ) -> None:
        # An exchange holding its code row when the reset runs: the reset
        # waits for it, then revokes the token it stored.
        user = await _user(db_session, made)
        uid = user.user_id
        suffix = uuid4().hex
        code = f"race-{suffix}"
        db_session.add(
            OAuth2AuthorizationCode(
                code=code,
                client_id=oauth_client,
                user_id=uid,
                redirect_uri="https://client.example/cb",
                scope="memory:read",
                expires_at=utcnow() + timedelta(minutes=5),
            )
        )
        await db_session.commit()
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None

        factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as exchange:
            # The exchange locks its code, as query_authorization_code does.
            await exchange.execute(
                select(OAuth2AuthorizationCode)
                .where(OAuth2AuthorizationCode.code == code)
                .with_for_update()
            )
            reset = asyncio.create_task(
                service.complete_reset(raw_token=_token_from(pending.reset_url), new_password=NEW)
            )
            await _wait_until_blocked(async_engine)  # the reset waits on the code row
            assert not reset.done()
            exchange.add(
                OAuth2Token(
                    client_id=oauth_client,
                    user_id=uid,
                    access_token=f"at-race-{suffix}",
                    refresh_token=f"rt-race-{suffix}",
                    scope="memory:read",
                    expires_in=3600,
                )
            )
            await exchange.execute(
                delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.code == code)
            )
            await exchange.commit()
        await asyncio.wait_for(reset, timeout=10)

        db_session.expire_all()
        assert (
            await find_active_oauth_token(f"at-race-{suffix}", db_session, host_profile="default")
            is None
        )

    async def test_a_refresh_racing_the_reset_is_revoked(
        self, db_session: AsyncSession, made: _Made, oauth_client: str, async_engine
    ) -> None:
        # A refresh holding the owner lock and its token row when the reset
        # starts: the reset waits for it, then revokes the token it minted.
        user = await _user(db_session, made)
        uid = user.user_id
        old = await _grants(db_session, oauth_client, uid)
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None
        suffix = uuid4().hex

        factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as refresh:
            # authenticate_refresh_token: owner KEY SHARE, then the token row.
            await refresh.execute(
                select(User.user_id)
                .where(User.user_id == uid)
                .with_for_update(read=True, key_share=True)
            )
            await refresh.execute(
                select(OAuth2Token).where(OAuth2Token.access_token == old).with_for_update()
            )
            reset = asyncio.create_task(
                service.complete_reset(raw_token=_token_from(pending.reset_url), new_password=NEW)
            )
            await _wait_until_blocked(async_engine)  # the reset waits on the user row
            assert not reset.done()
            # save_token: rotate the old pair and store the new one.
            now = utcnow()
            await refresh.execute(
                update(OAuth2Token)
                .where(OAuth2Token.access_token == old)
                .values(access_token_revoked_at=now, refresh_token_revoked_at=now)
            )
            refresh.add(
                OAuth2Token(
                    client_id=oauth_client,
                    user_id=uid,
                    access_token=f"at-new-{suffix}",
                    refresh_token=f"rt-new-{suffix}",
                    scope="memory:read",
                    expires_in=3600,
                )
            )
            await refresh.commit()
        await asyncio.wait_for(reset, timeout=10)

        db_session.expire_all()
        assert (
            await find_active_oauth_token(f"at-new-{suffix}", db_session, host_profile="default")
            is None
        )

    async def test_remove_keeps_oauth_tokens(
        self, db_session: AsyncSession, made: _Made, oauth_client: str
    ) -> None:
        user = await _user(db_session, made, provider="google")
        token = await _grants(db_session, oauth_client, user.user_id)

        await PasswordAccountService(db_session).remove(user_id=user.user_id, current_password=OLD)

        db_session.expire_all()
        assert await find_active_oauth_token(token, db_session, host_profile="default") is not None

    async def test_change_keeps_oauth_tokens(
        self, db_session: AsyncSession, made: _Made, oauth_client: str
    ) -> None:
        user = await _user(db_session, made)
        token = await _grants(db_session, oauth_client, user.user_id)

        await PasswordAccountService(db_session).change(
            user_id=user.user_id, current_password=OLD, new_password=NEW
        )

        db_session.expire_all()
        assert await find_active_oauth_token(token, db_session, host_profile="default") is not None


def _fake_session_store(monkeypatch, uid: str) -> dict[str, dict]:
    """One live browser session for ``uid``; the simulated reset clears it."""
    from types import SimpleNamespace

    from auth import oauth2_server

    sessions: dict[str, dict] = {"sid-1": {"user_id": uid}}
    manager = SimpleNamespace(
        session_holds_user=lambda sid, uid: sessions.get(sid, {}).get("user_id") == uid
    )
    monkeypatch.setattr(oauth2_server, "get_session_manager", lambda: manager)
    return sessions


async def _writer_waits_on_a_reset(async_engine, uid: str, sessions: dict, writer) -> object:
    """Run ``writer(sync_session)`` in a thread while a simulated reset holds the user row.

    The reset: ``users FOR UPDATE``, revoke, drop the browser sessions, commit.
    The writer is released only after the sessions are gone; on any failure
    the sessions are cleared before the lock is released and the thread is
    always joined, so a stray writer cannot commit a grant.
    """
    import threading

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from tests.conftest import TEST_DATABASE_URL

    sync_engine = create_engine(TEST_DATABASE_URL.replace("+asyncpg", "+psycopg2"))
    outcome: dict[str, object] = {}

    def run() -> None:
        sync = sessionmaker(bind=sync_engine)()
        try:
            outcome["result"] = writer(sync)
        finally:
            sync.close()

    thread = threading.Thread(target=run)
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as reset:
            reset_pid = await reset.scalar(text("SELECT pg_backend_pid()"))
            await reset.execute(select(User.user_id).where(User.user_id == uid).with_for_update())
            thread.start()
            try:
                await _wait_until_blocked(async_engine, blocked_by=reset_pid)
                assert thread.is_alive()
                await reset.execute(
                    delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.user_id == uid)
                )
                await reset.execute(delete(OAuth2DeviceCode).where(OAuth2DeviceCode.user_id == uid))
            finally:
                sessions.clear()  # before the lock is released, whatever happened above
            await reset.commit()
    finally:
        if thread.is_alive() or thread.ident is not None:
            await asyncio.to_thread(thread.join, 10)
        sync_engine.dispose()
    return outcome.get("result")


class TestGrantWritersRacingTheReset:
    """A consent or device approval racing the reset leaves no usable grant (#1770).

    Both writers share-lock the owner's ``users`` row before they write and
    re-check the browser session afterwards. The two orders:

    - writer first: the reset waits on the user row, then its revocation
      covers the grant the writer committed;
    - reset first: the writer waits on the user row; by the time it gets it
      the reset has deleted the sessions, so the re-check fails and nothing
      is written.
    """

    async def test_a_consent_racing_the_reset_is_deleted(
        self, db_session: AsyncSession, made: _Made, oauth_client: str, async_engine
    ) -> None:
        user = await _user(db_session, made)
        uid = user.user_id
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None
        code = f"consent-{uuid4().hex}"

        factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as consent:
            # save_authorization_code: owner KEY SHARE, session check, INSERT.
            await consent.execute(
                select(User.user_id)
                .where(User.user_id == uid)
                .with_for_update(read=True, key_share=True)
            )
            reset = asyncio.create_task(
                service.complete_reset(raw_token=_token_from(pending.reset_url), new_password=NEW)
            )
            await _wait_until_blocked(async_engine)  # the reset waits on the user row
            assert not reset.done()
            consent.add(
                OAuth2AuthorizationCode(
                    code=code,
                    client_id=oauth_client,
                    user_id=uid,
                    redirect_uri="https://client.example/cb",
                    scope="memory:read",
                    expires_at=utcnow() + timedelta(minutes=5),
                )
            )
            await consent.commit()
        await asyncio.wait_for(reset, timeout=10)

        db_session.expire_all()
        assert (
            await db_session.scalar(
                select(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.code == code)
            )
        ) is None

    async def test_a_device_approval_racing_the_reset_is_deleted(
        self, db_session: AsyncSession, made: _Made, oauth_client: str, async_engine
    ) -> None:
        user = await _user(db_session, made)
        uid = user.user_id
        suffix = uuid4().hex
        db_session.add(
            OAuth2DeviceCode(
                device_code=f"dc-{suffix}",
                user_code=suffix[:8].upper(),
                client_id=oauth_client,
                user_id=None,  # pending: nobody has approved it yet
                scope="memory:read",
                expires_at=utcnow() + timedelta(minutes=10),
            )
        )
        await db_session.commit()
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None

        factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as approval:
            # device_confirm: owner KEY SHARE first, then the device-code row.
            await approval.execute(
                select(User.user_id)
                .where(User.user_id == uid)
                .with_for_update(read=True, key_share=True)
            )
            await approval.execute(
                select(OAuth2DeviceCode)
                .where(OAuth2DeviceCode.device_code == f"dc-{suffix}")
                .with_for_update()
            )
            reset = asyncio.create_task(
                service.complete_reset(raw_token=_token_from(pending.reset_url), new_password=NEW)
            )
            await _wait_until_blocked(async_engine)  # the reset waits on the user row
            assert not reset.done()
            await approval.execute(
                update(OAuth2DeviceCode)
                .where(OAuth2DeviceCode.device_code == f"dc-{suffix}")
                .values(user_id=uid, authorized_at=utcnow())
            )
            await approval.commit()
        await asyncio.wait_for(reset, timeout=10)

        db_session.expire_all()
        assert (
            await db_session.scalar(
                select(OAuth2DeviceCode).where(OAuth2DeviceCode.device_code == f"dc-{suffix}")
            )
        ) is None

    async def test_a_consent_that_waited_on_the_reset_writes_no_code(
        self, db_session: AsyncSession, made: _Made, oauth_client: str, async_engine, monkeypatch
    ) -> None:
        """The real grant, on a real sync session, against a reset holding the user row."""
        from types import SimpleNamespace

        from authlib.oauth2.rfc6749.errors import AccessDeniedError
        from authlib.oauth2.rfc6749.requests import BasicOAuth2Payload

        from auth.oauth2_server import AuthorizationCodeGrant, _OAuthUser

        user = await _user(db_session, made)
        uid = user.user_id
        client = await db_session.scalar(
            select(OAuth2Client).where(OAuth2Client.client_id == oauth_client)
        )
        assert client is not None
        code = f"late-{uuid4().hex}"
        sessions = _fake_session_store(monkeypatch, uid)

        def consent(sync) -> str:
            grant = AuthorizationCodeGrant.__new__(AuthorizationCodeGrant)
            grant.server = SimpleNamespace(db_session=sync, host_profile="default")
            request = SimpleNamespace(
                client=client,
                user=_OAuthUser(user_id=uid, email=user.email, session_id="sid-1"),
                payload=BasicOAuth2Payload(
                    {"redirect_uri": "https://client.example/cb", "scope": "memory:read"}
                ),
            )
            try:
                grant.save_authorization_code(code, request)
                return "saved"
            except AccessDeniedError:
                sync.rollback()
                return "denied"

        outcome = await _writer_waits_on_a_reset(async_engine, uid, sessions, consent)

        assert outcome == "denied"
        assert (
            await db_session.scalar(
                select(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.code == code)
            )
        ) is None

    async def test_a_device_approval_that_waited_on_the_reset_approves_nothing(
        self, db_session: AsyncSession, made: _Made, oauth_client: str, async_engine, monkeypatch
    ) -> None:
        """The real approval body, on a real sync session, against a reset holding the user row."""
        from fastapi import HTTPException

        from api.routes.oauth import _confirm_device_sync

        user = await _user(db_session, made)
        uid = user.user_id
        suffix = uuid4().hex
        user_code = suffix[:8].upper()
        db_session.add(
            OAuth2DeviceCode(
                device_code=f"dc-{suffix}",
                user_code=user_code,
                client_id=oauth_client,
                user_id=None,
                scope="memory:read",
                expires_at=utcnow() + timedelta(minutes=10),
            )
        )
        await db_session.commit()
        sessions = _fake_session_store(monkeypatch, uid)

        def approve(sync) -> str:
            monkeypatch.setattr("api.routes.oauth.get_sync_session", lambda: sync)
            try:
                status_str, _, _ = _confirm_device_sync(
                    user_id=uid,
                    session_id="sid-1",
                    user_code=user_code,
                    approve=True,
                    host_profile="default",
                )
                return status_str
            except HTTPException as exc:
                return f"http {exc.status_code}"

        outcome = await _writer_waits_on_a_reset(async_engine, uid, sessions, approve)

        assert outcome == "http 401"
        db_session.expire_all()
        device = await db_session.scalar(
            select(OAuth2DeviceCode).where(OAuth2DeviceCode.device_code == f"dc-{suffix}")
        )
        assert device is not None and device.authorized_at is None and device.user_id is None


class TestBackgroundResetRequest:
    """``process_reset_request`` does all of a reset request's work after the
    response, on its own session: lookup, token, audit row, commit, email."""

    @staticmethod
    def _factory(async_engine) -> async_sessionmaker[AsyncSession]:
        return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    async def test_issues_and_sends_a_link_for_an_eligible_account(
        self, async_engine, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        email = _email()

        await process_reset_request(
            email=f"  {user.email.upper()} ",
            ip_address="192.0.2.1",
            user_agent="pytest",
            session_factory=self._factory(async_engine),
            email_service=email,
        )

        email.send_password_reset.assert_awaited_once()
        kwargs = email.send_password_reset.await_args.kwargs
        assert kwargs["to_email"] == user.email
        audits = await db_session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.user_id == user.user_id, AuditLog.action == "password_reset_requested")
        )
        assert audits == 1
        await PasswordAccountService(db_session, email_service=_email()).complete_reset(
            raw_token=_token_from(kwargs["reset_url"]), new_password=NEW
        )

    @pytest.mark.parametrize("kind", ["unknown", "unverified", "no_password", "local"])
    async def test_does_nothing_for_an_ineligible_address(
        self, async_engine, db_session: AsyncSession, made: _Made, kind: str
    ) -> None:
        if kind == "unknown":
            address = f"nobody-{uuid4().hex[:6]}@pw.example"
        elif kind == "unverified":
            address = (await _user(db_session, made, verified=False)).email
        elif kind == "no_password":
            address = (await _user(db_session, made, password=None)).email
        else:
            address = (await _user(db_session, made, email=f"x{uuid4().hex[:6]}@local")).email
        tokens_before = await db_session.scalar(select(func.count()).select_from(EmailActionToken))
        audits_before = await db_session.scalar(select(func.count()).select_from(AuditLog))
        email = _email()

        await process_reset_request(
            email=address, session_factory=self._factory(async_engine), email_service=email
        )

        email.send_password_reset.assert_not_awaited()
        assert (
            await db_session.scalar(select(func.count()).select_from(EmailActionToken))
            == tokens_before
        )
        assert await db_session.scalar(select(func.count()).select_from(AuditLog)) == audits_before

    async def test_a_failure_is_logged_without_the_address(self) -> None:
        address = f"secret-{uuid4().hex[:6]}@pw.example"

        def _broken_factory():
            raise RuntimeError(f"db down while handling {address}")

        email = _email()
        with structlog.testing.capture_logs() as logs:
            await process_reset_request(  # does not raise
                email=address, session_factory=_broken_factory, email_service=email
            )

        email.send_password_reset.assert_not_awaited()
        assert any(e.get("event") == "password_reset_request_failed" for e in logs)
        assert address not in repr(logs)


# ---------------------------------------------------------------------------
# Set up
# ---------------------------------------------------------------------------


class TestSetup:
    async def test_full_flow_verifies_the_email(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made, password=None, verified=False, provider="github")
        before = await _user_count(db_session)
        email = _email()
        service = PasswordAccountService(db_session, email_service=email)

        await service.request_setup(user_id=user.user_id)
        kwargs = email.send_password_setup.await_args.kwargs
        assert kwargs["to_email"] == user.email
        assert kwargs["expires_in_minutes"] == 30
        token = _token_from(kwargs["setup_url"])
        assert "/password/setup?token=" in kwargs["setup_url"]

        user_id = await service.complete_setup(raw_token=token, new_password=NEW)

        assert user_id == user.user_id
        refreshed = await _reload(db_session, user.user_id)
        assert refreshed.password_hash and verify_password(NEW, refreshed.password_hash)
        assert refreshed.email_verified_at is not None
        assert refreshed.auth_method == "oauth"  # the original method is unchanged
        assert await _user_count(db_session) == before
        providers = await db_session.scalar(
            select(func.count())
            .select_from(UserOAuthProvider)
            .where(UserOAuthProvider.user_id == user.user_id)
        )
        assert providers == 1

    async def test_keeps_an_existing_verification_time(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made, password=None)
        verified_at = user.email_verified_at
        email = _email()
        service = PasswordAccountService(db_session, email_service=email)
        await service.request_setup(user_id=user.user_id)
        token = _token_from(email.send_password_setup.await_args.kwargs["setup_url"])
        await service.complete_setup(raw_token=token, new_password=NEW)
        assert (await _reload(db_session, user.user_id)).email_verified_at == verified_at

    async def test_ends_the_accounts_app_connections(
        self, db_session: AsyncSession, made: _Made, oauth_client: str
    ) -> None:
        user = await _user(db_session, made, password=None, provider="github")
        other = await _user(db_session, made, password=None, provider="github")
        uid, other_uid = user.user_id, other.user_id
        access = await _grants(db_session, oauth_client, uid)
        theirs = await _grants(db_session, oauth_client, other_uid)
        email = _email()
        service = PasswordAccountService(db_session, email_service=email)
        await service.request_setup(user_id=uid)
        token = _token_from(email.send_password_setup.await_args.kwargs["setup_url"])
        # Asking for the link ends nothing; following it does.
        assert await find_active_oauth_token(access, db_session, host_profile="default") is not None

        with structlog.testing.capture_logs() as logs:
            await service.complete_setup(raw_token=token, new_password=NEW)

        db_session.expire_all()
        assert await find_active_oauth_token(access, db_session, host_profile="default") is None
        ended = (
            await db_session.execute(select(OAuth2Token).where(OAuth2Token.access_token == access))
        ).scalar_one()
        assert ended.revoked is True
        assert ended.access_token_revoked_at is not None
        assert not ended.is_refresh_token_active()
        assert await _pending_grants(db_session, uid) == (0, 0)
        # Another account's grants are untouched.
        assert await find_active_oauth_token(theirs, db_session, host_profile="default") is not None
        assert await _pending_grants(db_session, other_uid) == (1, 1)
        (completed,) = [e for e in logs if e["event"] == "password_setup_completed"]
        assert completed["user_id"] == uid
        assert completed["oauth_tokens_revoked"] == 1

    async def test_app_connections_survive_a_set_up_that_rolls_back(
        self, db_session: AsyncSession, made: _Made, oauth_client: str
    ) -> None:
        user = await _user(db_session, made, password=None)
        uid = user.user_id
        access = await _grants(db_session, oauth_client, uid)
        email = _email()
        service = PasswordAccountService(db_session, email_service=email)
        await service.request_setup(user_id=uid)
        token = _token_from(email.send_password_setup.await_args.kwargs["setup_url"])

        def fail(_user_id: str) -> None:
            raise _RevocationFailed()

        with pytest.raises(_RevocationFailed):
            await service.complete_setup(raw_token=token, new_password=NEW, revoke_sessions=fail)

        db_session.expire_all()
        assert await find_active_oauth_token(access, db_session, host_profile="default") is not None
        assert await _pending_grants(db_session, uid) == (1, 1)

    async def test_a_consent_racing_the_set_up_is_deleted(
        self, db_session: AsyncSession, made: _Made, oauth_client: str, async_engine
    ) -> None:
        # A consent that holds the owner lock first: the set-up waits on the
        # user row, then its revocation covers the code the consent stored.
        user = await _user(db_session, made, password=None)
        uid = user.user_id
        email = _email()
        service = PasswordAccountService(db_session, email_service=email)
        await service.request_setup(user_id=uid)
        token = _token_from(email.send_password_setup.await_args.kwargs["setup_url"])
        code = f"consent-{uuid4().hex}"

        factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as consent:
            consent_pid = await consent.scalar(text("SELECT pg_backend_pid()"))
            await consent.execute(
                select(User.user_id)
                .where(User.user_id == uid)
                .with_for_update(read=True, key_share=True)
            )
            setup = asyncio.create_task(service.complete_setup(raw_token=token, new_password=NEW))
            await _wait_until_blocked(async_engine, blocked_by=consent_pid)
            assert not setup.done()
            consent.add(
                OAuth2AuthorizationCode(
                    code=code,
                    client_id=oauth_client,
                    user_id=uid,
                    redirect_uri="https://client.example/cb",
                    scope="memory:read",
                    expires_at=utcnow() + timedelta(minutes=5),
                )
            )
            await consent.commit()
        await asyncio.wait_for(setup, timeout=10)

        db_session.expire_all()
        assert (
            await db_session.scalar(
                select(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.code == code)
            )
        ) is None

    async def test_refused_when_a_password_exists(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        with pytest.raises(ConflictError):
            await PasswordAccountService(db_session, email_service=_email()).request_setup(
                user_id=user.user_id
            )

    async def test_refused_for_local_accounts(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made, password=None, email=f"cli-{uuid4().hex[:6]}@LOCAL")
        with pytest.raises(PasswordSetupNotAllowedError):
            await PasswordAccountService(db_session, email_service=_email()).request_setup(
                user_id=user.user_id
            )

    @pytest.mark.parametrize("failure", ["raises", "false", "timeout"])
    async def test_failed_send_is_a_503_but_keeps_the_committed_token(
        self, db_session: AsyncSession, made: _Made, failure: str, monkeypatch
    ) -> None:
        # The token is committed before the send: a send that times out may
        # still deliver its email (the provider call cannot be cancelled), and
        # its link must then work. A stranded token is harmless: the next
        # request invalidates it.
        user = await _user(db_session, made, password=None)
        user_id = user.user_id
        email = _email()
        if failure == "raises":
            email.send_password_setup = AsyncMock(side_effect=RuntimeError("smtp"))
        elif failure == "false":
            email.send_password_setup = AsyncMock(return_value=False)
        else:
            monkeypatch.setattr(password_service_module, "_EMAIL_TIMEOUT_SECONDS", 0.01)

            async def _slow(**kwargs) -> bool:
                await asyncio.sleep(1)
                return True

            email.send_password_setup = AsyncMock(side_effect=_slow)
        service = PasswordAccountService(db_session, email_service=email)

        with pytest.raises(EmailDispatchError):
            await service.request_setup(user_id=user_id)

        token = _token_from(email.send_password_setup.await_args.kwargs["setup_url"])
        assert await _live_links(db_session, user_id) == 1
        requested = await db_session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.user_id == user_id, AuditLog.action == "password_setup_requested")
        )
        assert requested == 1
        # The delivered-late link still works.
        await service.complete_setup(raw_token=token, new_password=NEW)

    async def test_token_is_committed_before_the_send(
        self, async_engine, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made, password=None)
        seen_by_another_session: list[int] = []
        factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

        async def _send(**kwargs) -> bool:
            async with factory() as other:
                seen_by_another_session.append(await _live_links(other, user.user_id))
            return True

        email = _email()
        email.send_password_setup = AsyncMock(side_effect=_send)
        await PasswordAccountService(db_session, email_service=email).request_setup(
            user_id=user.user_id
        )
        assert seen_by_another_session == [1]


# ---------------------------------------------------------------------------
# Change / remove
# ---------------------------------------------------------------------------


class TestChange:
    async def test_changes_with_the_current_password(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        await PasswordAccountService(db_session).change(
            user_id=user.user_id, current_password=OLD, new_password=NEW
        )
        refreshed = await _reload(db_session, user.user_id)
        assert refreshed.password_hash and verify_password(NEW, refreshed.password_hash)

    async def test_wrong_current_password(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made)
        with pytest.raises(CurrentPasswordMismatchError):
            await PasswordAccountService(db_session).change(
                user_id=user.user_id, current_password="Wrong-Pass-000!", new_password=NEW
            )

    async def test_policy(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made)
        with pytest.raises(ValidationError) as exc_info:
            await PasswordAccountService(db_session).change(
                user_id=user.user_id, current_password=OLD, new_password="alllowercase1!"
            )
        assert "uppercase" in exc_info.value.message
        assert "alllowercase1!" not in exc_info.value.message

    async def test_no_password_to_change(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made, password=None)
        with pytest.raises(ConflictError):
            await PasswordAccountService(db_session).change(
                user_id=user.user_id, current_password=OLD, new_password=NEW
            )


class TestRemove:
    async def test_refused_as_the_last_method(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made)
        with pytest.raises(ConflictError):
            await PasswordAccountService(db_session).remove(
                user_id=user.user_id, current_password=OLD
            )
        assert (await _reload(db_session, user.user_id)).password_hash is not None

    async def test_removed_when_a_provider_remains(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made, provider="google")
        await PasswordAccountService(db_session).remove(user_id=user.user_id, current_password=OLD)
        assert (await _reload(db_session, user.user_id)).password_hash is None

    async def test_wrong_current_password(self, db_session: AsyncSession, made: _Made) -> None:
        user = await _user(db_session, made, provider="google")
        with pytest.raises(CurrentPasswordMismatchError):
            await PasswordAccountService(db_session).remove(
                user_id=user.user_id, current_password="Wrong-Pass-000!"
            )


# ---------------------------------------------------------------------------
# Outstanding links die when the password changes
# ---------------------------------------------------------------------------


async def _issue_link(db: AsyncSession, user: User, purpose: str) -> str:
    issued = await EmailActionTokenService(db).issue(
        user_id=user.user_id,
        email=user.email,
        purpose=purpose,  # type: ignore[arg-type]
    )
    await db.commit()
    return issued.raw_token


async def _live_links(db: AsyncSession, user_id: str) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(EmailActionToken)
            .where(EmailActionToken.user_id == user_id, EmailActionToken.used_at.is_(None))
        )
        or 0
    )


class TestOutstandingLinks:
    async def test_change_kills_an_outstanding_reset_link(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        service = PasswordAccountService(db_session, email_service=_email())
        token = await _issue_link(db_session, user, "reset_password")

        await service.change(user_id=user.user_id, current_password=OLD, new_password=NEW)

        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_reset(raw_token=token, new_password="Another-Pass-789!")

    async def test_remove_kills_outstanding_links(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made, provider="google")
        await _issue_link(db_session, user, "reset_password")
        await _issue_link(db_session, user, "set_password")

        await PasswordAccountService(db_session).remove(user_id=user.user_id, current_password=OLD)

        assert await _live_links(db_session, user.user_id) == 0

    async def test_complete_reset_kills_the_other_links(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        setup = await _issue_link(db_session, user, "set_password")
        reset = await _issue_link(db_session, user, "reset_password")
        service = PasswordAccountService(db_session, email_service=_email())

        await service.complete_reset(raw_token=reset, new_password=NEW)

        assert await _live_links(db_session, user.user_id) == 0
        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_setup(raw_token=setup, new_password=NEW)

    async def test_complete_setup_kills_the_other_links(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made, password=None)
        reset = await _issue_link(db_session, user, "reset_password")
        setup = await _issue_link(db_session, user, "set_password")
        service = PasswordAccountService(db_session, email_service=_email())

        await service.complete_setup(raw_token=setup, new_password=NEW)

        assert await _live_links(db_session, user.user_id) == 0
        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_reset(raw_token=reset, new_password="Another-Pass-789!")

    async def test_reset_link_refused_once_the_password_is_gone(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        token = await _issue_link(db_session, user, "reset_password")
        await db_session.execute(
            update(User).where(User.user_id == user.user_id).values(password_hash=None)
        )
        await db_session.commit()
        service = PasswordAccountService(db_session, email_service=_email())

        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_reset(raw_token=token, new_password=NEW)
        assert (await _reload(db_session, user.user_id)).password_hash is None

        # The link stays burned even once the account is eligible again.
        await db_session.execute(
            update(User)
            .where(User.user_id == user.user_id)
            .values(password_hash=hash_password(OLD))
        )
        await db_session.commit()
        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_reset(raw_token=token, new_password=NEW)

    async def test_setup_link_refused_once_a_password_exists(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made, password=None)
        token = await _issue_link(db_session, user, "set_password")
        await db_session.execute(
            update(User)
            .where(User.user_id == user.user_id)
            .values(password_hash=hash_password(OLD))
        )
        await db_session.commit()
        service = PasswordAccountService(db_session, email_service=_email())

        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_setup(raw_token=token, new_password=NEW)
        refreshed = await _reload(db_session, user.user_id)
        assert refreshed.password_hash and verify_password(OLD, refreshed.password_hash)

        # The link stays burned even once the account is eligible again.
        await db_session.execute(
            update(User).where(User.user_id == user.user_id).values(password_hash=None)
        )
        await db_session.commit()
        with pytest.raises(PasswordLinkInvalidError):
            await service.complete_setup(raw_token=token, new_password=NEW)


# ---------------------------------------------------------------------------
# Session revocation runs before the commit
# ---------------------------------------------------------------------------


class _RevocationFailed(Exception):
    pass


async def _committed_hash(async_engine, user_id: str) -> str | None:
    """Read ``password_hash`` on a separate connection: committed state only."""
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as other:
        return await other.scalar(select(User.password_hash).where(User.user_id == user_id))


async def _run_flow(flow: str, db: AsyncSession, made: _Made, revoke) -> tuple[User, str | None]:
    """Run one password write with ``revoke_sessions``; return (user, link token)."""
    service = PasswordAccountService(db, email_service=_email())
    if flow == "reset":
        user = await _user(db, made)
        pending = await service.request_reset(email=user.email)
        assert pending is not None
        token = _token_from(pending.reset_url)
        await service.complete_reset(raw_token=token, new_password=NEW, revoke_sessions=revoke)
        return user, token
    if flow == "setup":
        user = await _user(db, made, password=None)
        await service.request_setup(user_id=user.user_id)
        token = _token_from(
            service.email_service.send_password_setup.await_args.kwargs["setup_url"]
        )
        await service.complete_setup(raw_token=token, new_password=NEW, revoke_sessions=revoke)
        return user, token
    if flow == "change":
        user = await _user(db, made)
        await service.change(
            user_id=user.user_id, current_password=OLD, new_password=NEW, revoke_sessions=revoke
        )
        return user, None
    user = await _user(db, made, provider="github")
    await service.remove(user_id=user.user_id, current_password=OLD, revoke_sessions=revoke)
    return user, None


FLOWS = ["reset", "setup", "change", "remove"]


class TestSessionRevocationOrder:
    @pytest.mark.parametrize("flow", FLOWS)
    async def test_revokes_before_the_write_is_committed(
        self, async_engine, db_session: AsyncSession, made: _Made, flow: str
    ) -> None:
        seen: list[tuple[str, str | None]] = []
        users: list[str] = []

        def revoke(user_id: str) -> None:
            users.append(user_id)

        async def _check_uncommitted() -> None:
            seen.append((users[0], await _committed_hash(async_engine, users[0])))

        # The callback is sync; record the committed state right after it.
        original_commit = db_session.commit

        async def commit() -> None:
            if users and not seen:
                await _check_uncommitted()
            await original_commit()

        db_session.commit = commit  # type: ignore[method-assign]
        try:
            user, _ = await _run_flow(flow, db_session, made, revoke)
        finally:
            db_session.commit = original_commit  # type: ignore[method-assign]

        assert users == [user.user_id]
        # At revocation time the new password was not committed yet.
        (_, committed_then) = seen[0]
        if flow == "setup":
            assert committed_then is None
        else:
            assert committed_then is not None and verify_password(OLD, committed_then)
        refreshed = await _reload(db_session, user.user_id)
        if flow == "remove":
            assert refreshed.password_hash is None
        else:
            assert refreshed.password_hash and verify_password(NEW, refreshed.password_hash)

    @pytest.mark.parametrize("flow", FLOWS)
    async def test_a_failed_revocation_rolls_the_write_back(
        self, db_session: AsyncSession, made: _Made, flow: str
    ) -> None:
        def revoke(user_id: str) -> None:
            raise _RevocationFailed

        # _run_flow creates the user itself; capture its id from the audit.
        with pytest.raises(_RevocationFailed):
            await _run_flow(flow, db_session, made, revoke)

        user_id = made.user_ids[-1]
        refreshed = await _reload(db_session, user_id)
        if flow == "setup":
            assert refreshed.password_hash is None
        else:
            assert refreshed.password_hash and verify_password(OLD, refreshed.password_hash)
        written = await db_session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(
                AuditLog.user_id == user_id,
                AuditLog.action.in_(
                    ["password_reset", "password_set", "password_changed", "password_removed"]
                ),
            )
        )
        assert written == 0

    @pytest.mark.parametrize("flow", ["reset", "setup"])
    async def test_the_link_survives_a_failed_revocation(
        self, db_session: AsyncSession, made: _Made, flow: str
    ) -> None:
        state: dict[str, str | None] = {}

        def revoke(user_id: str) -> None:
            raise _RevocationFailed

        service = PasswordAccountService(db_session, email_service=_email())
        if flow == "reset":
            user = await _user(db_session, made)
            pending = await service.request_reset(email=user.email)
            assert pending is not None
            state["token"] = _token_from(pending.reset_url)
            complete = service.complete_reset
        else:
            user = await _user(db_session, made, password=None)
            await service.request_setup(user_id=user.user_id)
            state["token"] = _token_from(
                service.email_service.send_password_setup.await_args.kwargs["setup_url"]
            )
            complete = service.complete_setup
        token = state["token"]
        assert token is not None
        with pytest.raises(_RevocationFailed):
            await complete(raw_token=token, new_password=NEW, revoke_sessions=revoke)

        # Retrying once Redis is back works: the link was not burned.
        await complete(raw_token=token, new_password=NEW, revoke_sessions=lambda _uid: None)
        refreshed = await _reload(db_session, user.user_id)
        assert refreshed.password_hash and verify_password(NEW, refreshed.password_hash)


# ---------------------------------------------------------------------------
# bcrypt runs off the event loop
# ---------------------------------------------------------------------------


class TestBcryptOffTheLoop:
    @pytest.fixture
    def offloaded(self, monkeypatch) -> list[object]:
        calls: list[object] = []
        real = asyncio.to_thread

        async def _to_thread(func, /, *args, **kwargs):
            calls.append(func)
            return await real(func, *args, **kwargs)

        monkeypatch.setattr(password_service_module.asyncio, "to_thread", _to_thread)
        return calls

    @pytest.mark.parametrize("flow", FLOWS)
    async def test_hash_and_verify_are_offloaded(
        self, db_session: AsyncSession, made: _Made, flow: str, offloaded: list[object]
    ) -> None:
        await _run_flow(flow, db_session, made, None)
        names = {getattr(f, "__name__", "") for f in offloaded}
        if flow in ("change", "remove"):
            assert "verify_password" in names
        if flow != "remove":
            assert "hash_password" in names


# ---------------------------------------------------------------------------
# Nothing secret reaches the logs
# ---------------------------------------------------------------------------


class TestNoSecretsInLogs:
    async def test_reset_and_setup_flows(self, db_session: AsyncSession, made: _Made) -> None:
        reset_user = await _user(db_session, made)
        setup_user = await _user(db_session, made, password=None)
        logging_email = LoggingEmailService()
        setup_urls: list[str] = []
        original_setup = logging_email.send_password_setup

        async def _capture_setup(**kwargs):
            setup_urls.append(kwargs["setup_url"])
            return await original_setup(**kwargs)

        logging_email.send_password_setup = _capture_setup  # type: ignore[method-assign]
        service = PasswordAccountService(db_session, email_service=logging_email)

        with structlog.testing.capture_logs() as logs:
            pending = await service.request_reset(email=reset_user.email)
            assert pending is not None
            await service.send_reset_email(pending)
            reset_token = _token_from(pending.reset_url)
            await service.complete_reset(raw_token=reset_token, new_password=NEW)

            await service.request_setup(user_id=setup_user.user_id)
            setup_token = _token_from(setup_urls[0])
            await service.complete_setup(raw_token=setup_token, new_password=NEW)

            await service.change(user_id=reset_user.user_id, current_password=NEW, new_password=OLD)

        dump = repr(logs)
        assert logs, "expected the flows to log"
        for secret in (reset_token, setup_token, pending.reset_url, setup_urls[0], NEW, OLD):
            assert secret not in dump
        assert reset_user.email not in dump
        assert setup_user.email not in dump
        # The logging backend still flags the emails for manual dispatch.
        assert any(e.get("email_dispatch_required") for e in logs)


# ---------------------------------------------------------------------------
# Password sign-in racing a reset's session sweep (#1809)
# ---------------------------------------------------------------------------


class TestPasswordLoginRacingTheSweep:
    """A password sign-in that completes during a reset leaves no live session (#1809).

    ``password_login`` checks the committed (old) hash, then writes a session.
    The reset deletes the account's sessions BEFORE it commits the new hash,
    holding the ``users`` row ``FOR UPDATE`` throughout. A sign-in whose
    session lands after the sweep would survive it — unless the sign-in
    re-reads the hash ``FOR SHARE`` after writing its session
    (``password_unchanged``): that read waits for the reset to commit, sees
    the new hash, and the route deletes the session it just wrote.

    The other order needs nothing new: a session written before the sweep
    is deleted by it.
    """

    @staticmethod
    def _store():
        import fakeredis

        from auth.session import SessionManager

        fake = fakeredis.FakeRedis(decode_responses=True)
        manager = SessionManager.__new__(SessionManager)
        manager.redis_url = "redis://fake"
        manager.session_ttl = 3600
        manager._legacy_scan_over = False
        manager._redis = fake
        return manager

    async def test_a_session_written_after_the_sweep_does_not_survive(
        self, db_session: AsyncSession, made: _Made, async_engine
    ) -> None:
        import threading

        user = await _user(db_session, made)
        uid = user.user_id
        verified = password_service_module.credential_fingerprint(user.password_hash)
        store = self._store()
        service = PasswordAccountService(db_session, email_service=_email())
        pending = await service.request_reset(email=user.email)
        assert pending is not None

        swept = threading.Event()
        release = threading.Event()

        def revoke(user_id: str) -> None:
            store.delete_user_sessions(user_id, strict=True)
            swept.set()
            # Hold the reset between its sweep and its commit.
            release.wait(10)

        factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
        reset_pid: dict[str, int] = {}

        async def reset() -> None:
            async with factory() as db:
                reset_pid["pid"] = await db.scalar(text("SELECT pg_backend_pid()"))
                await PasswordAccountService(db, email_service=_email()).complete_reset(
                    raw_token=_token_from(pending.reset_url),
                    new_password=NEW,
                    revoke_sessions=revoke,
                )

        async def recheck() -> bool:
            async with factory() as db:
                try:
                    return await password_service_module.password_unchanged(db, uid, verified)
                finally:
                    await db.rollback()

        reset_task = asyncio.create_task(reset())
        check_task: asyncio.Task | None = None
        try:
            assert await asyncio.to_thread(swept.wait, 10), "the reset never swept"
            # The sign-in checked the old hash before the reset; its session
            # lands after the sweep has passed.
            session_id = store.create_session({"sub": uid, "user_id": uid, "role": "user"})
            check_task = asyncio.create_task(recheck())
            await _wait_until_blocked(async_engine, blocked_by=reset_pid["pid"])
            assert not check_task.done(), "the re-check must wait for the reset"
        finally:
            release.set()
            await asyncio.wait_for(reset_task, timeout=10)

        assert check_task is not None
        still_current = await asyncio.wait_for(check_task, timeout=10)
        assert still_current is False
        # What the route does with that answer.
        store.delete_session(session_id)
        assert store.get_session(session_id) is None
        assert store.delete_user_sessions(uid) == 0

    async def test_an_unchanged_password_keeps_the_session(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        verified = password_service_module.credential_fingerprint(user.password_hash)
        try:
            assert await password_service_module.password_unchanged(
                db_session, user.user_id, verified
            )
        finally:
            await db_session.rollback()

    async def test_a_removed_password_or_user_is_not_current(
        self, db_session: AsyncSession, made: _Made
    ) -> None:
        user = await _user(db_session, made)
        verified = password_service_module.credential_fingerprint(user.password_hash)
        await db_session.execute(
            update(User).where(User.user_id == user.user_id).values(password_hash=None)
        )
        await db_session.commit()
        assert not await password_service_module.password_unchanged(
            db_session, user.user_id, verified
        )
        assert not await password_service_module.password_unchanged(
            db_session, "u_missing", verified
        )
        await db_session.rollback()

    def test_the_fingerprint_does_not_carry_the_hash(self) -> None:
        stored = hash_password(OLD)
        fingerprint = password_service_module.credential_fingerprint(stored)
        assert fingerprint and stored not in fingerprint
        assert fingerprint == password_service_module.credential_fingerprint(stored)
        assert fingerprint != password_service_module.credential_fingerprint(hash_password(OLD))
