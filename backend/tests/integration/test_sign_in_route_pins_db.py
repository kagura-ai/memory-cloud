"""What a sign-in does with no host profile, on PostgreSQL (#3389).

With ``HOST_PROFILES`` empty the host profile access decision must change
nothing. ``EXPECTED_DB`` holds, per path and per request of it, what a sign-in
did before the decision was wired in: the answer, whether the session cookie
was set, the sign-in records, the commands of the session store's Redis client
and the shapes of the SQL statements, in order (so their count too). The
literals were taken before that change and are not edited to follow it.

The routes, the session store, the account and workspace services are real.
Only what leaves the process is replaced: the provider exchange, mail and the
detached notification tasks. Every path runs with the read of the access rows
made to fail, and that read is never entered.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import cbor2
import pyotp
import pytest
import pytest_asyncio
from fastapi import HTTPException, Response
from sqlalchemy import select

from api.routes import auth as auth_routes
from api.routes import passkeys as pk
from api.routes import provider_link_confirm as confirm_routes
from auth import oauth_browser
from auth.password import hash_password
from auth.roles import RoleManager
from auth.session import SESSION_COOKIE_NAME
from auth.totp import generate_totp_secret
from config.settings import get_settings
from models.auth import User, UserOAuthProvider, WebAuthnCredential
from services import provider_link_confirmation_service as link_svc
from tests.api._profile_requests import (
    DEFAULT_HOST,
    call_route,
    profile_request,
    raised,
    record_rows,
)
from tests.api.test_passkeys import Authenticator
from tests.auth._host_profiles import no_access_read
from tests.auth._mfa_policy import set_password_login, set_policy, set_providers
from tests.integration._sign_in_pins import (
    bind_async_redis,
    bind_get_db,
    commands,
    shapes,
    watching_store,
)
from tests.integration._slot_world import StatementRecorder
from tests.integration.test_email_signup_db import (  # noqa: F401
    _email_account,
    _gate,
    env,
    maker,
    someone,
)
from tests.oauth_browser_helpers import BOUND_NONCE, bind_browser
from utils.datetime import utcnow
from utils.encryption import get_encryptor
from utils.exceptions import MemoryCloudException

pytestmark = pytest.mark.asyncio(loop_scope="session")

PASSWORD = "correct horse battery"
PASSWORD_HASH = hash_password(PASSWORD)


class Seen(NamedTuple):
    """What one request did.

    ``records`` holds the action, the method, the reason and whether the row
    names an account; ``redis`` and ``sql`` are in order.
    """

    answer: Any
    session_cookie: bool
    records: list[tuple[str, str, str | None, bool]]
    redis: list[tuple[str, str]]
    sql: list[str]


class World:
    """One path: its recorders, its provider and the requests it has made."""

    def __init__(self, mp: Any, maker: Any, engine: Any, sink: Any) -> None:  # noqa: F811
        self.mp = mp
        self.maker = maker
        self.engine = engine
        self.sink = sink
        self.manager, self.recording = watching_store(mp, 3600)
        self.redis = bind_async_redis(mp)
        self.seen: list[Seen] = []
        self.tokens: dict[str, str] = {}
        self.statements: list[str] = []
        self.offers: list[dict[str, Any]] = []
        self.sid: str | None = None

    async def account(self, name: str, **columns: Any) -> SimpleNamespace:
        """A committed account; ``name`` is what the pins call it."""
        suffix = uuid4().hex[:10]
        user = User(
            **{
                "user_id": f"{name}-{suffix}",
                "email": f"{name}-{suffix}@example.test",
                "name": name,
                "role": "user",
                "auth_method": "password",
                "email_verified_at": utcnow(),
                **columns,
            }
        )
        async with self.maker() as db:
            db.add(user)
            await db.commit()
        self.tokens[user.user_id] = f"<{name}>"
        return SimpleNamespace(id=user.id, user_id=user.user_id, email=user.email)

    async def link(self, account: Any, provider: str) -> str:
        """A provider identity of ``account``; its subject."""
        sub = f"{provider}-{uuid4().hex[:10]}"
        async with self.maker() as db:
            db.add(
                UserOAuthProvider(
                    user_id=account.user_id, provider=provider, oauth_sub=sub, linked_at=utcnow()
                )
            )
            await db.commit()
        self.tokens[sub] = f"<{provider} sub>"
        return sub

    async def passkey(self, account: Any) -> Authenticator:
        """A passkey of ``account`` (sign count 1)."""
        device = Authenticator()
        numbers = device.key.public_key().public_numbers()
        public_key = cbor2.dumps(
            {
                1: 2,
                3: -7,
                -1: 1,
                -2: numbers.x.to_bytes(32, "big"),
                -3: numbers.y.to_bytes(32, "big"),
            }
        )
        async with self.maker() as db:
            db.add(
                WebAuthnCredential(
                    user_id=account.user_id,
                    credential_id=device.credential_id,
                    public_key=public_key,
                    sign_count=1,
                    transports=["internal"],
                    aaguid="00000000-0000-0000-0000-000000000000",
                    backup_eligible=False,
                    backup_state=False,
                    name="Key",
                )
            )
            await db.commit()
        return device

    def session(self, account: Any, name: str = "<sid>") -> str:
        """An open session of ``account``, not recorded."""
        sid = self.manager.create_session(
            {
                "sub": account.user_id,
                "user_id": account.user_id,
                "email": account.email,
                "role": "user",
            },
            amr="pwd",
        )
        self.tokens[sid] = name
        return sid

    async def request(self, route: Callable[..., Any], *, db: bool = False, **kwargs: Any) -> Any:
        """Call ``route`` as the application would and record what it did."""
        response = Response()
        self.recording.commands.clear()
        before = len(self.sink.rows)
        result: Any = None
        with StatementRecorder(self.engine) as recorder:
            try:
                if db:
                    async with self.maker() as session:
                        try:
                            result = await call_route(
                                route, response=response, db=session, **kwargs
                            )
                            await session.commit()
                        except Exception:
                            await session.rollback()
                            raise
                else:
                    result = await call_route(route, response=response, **kwargs)
            except (HTTPException, MemoryCloudException) as exc:
                answer: Any = raised(exc)
            else:
                if isinstance(result, Response):
                    response = result
                    answer = (
                        result.status_code,
                        result.headers.get("location") or bytes(result.body).decode(),
                    )
                elif isinstance(result, dict):
                    # The options of a passkey ceremony carry a random challenge.
                    answer = sorted(result) if "challenge" in result else result
                else:
                    answer = (type(result).__name__, result.mfa_methods)
        cookie = _session_cookie(response)
        if cookie is not None and cookie not in self.tokens:
            self.tokens[cookie] = "<new sid>"
        self.sid = cookie
        self.statements += recorder.statements
        self.seen.append(
            Seen(
                answer,
                cookie is not None,
                record_rows(self.sink.rows[before:]),
                commands(self.recording, self.tokens),
                shapes(recorder.statements),
            )
        )
        return result

    async def callback(
        self, provider: str, sub: str, email: str, *, cookies: dict[str, str] | None = None
    ) -> Response:
        """A sign-in at ``provider`` finished in the browser that started it."""
        self.tokens[sub] = f"<{provider} sub>"
        identity = {"sub": sub, "email": email, "email_verified": True, "name": "From provider"}
        idp = MagicMock()
        idp.get_user_info_web.return_value = identity
        self.mp.setattr(auth_routes, "_oauth2_manager", idp)
        self.mp.setattr(auth_routes, "_github_exchange_code", AsyncMock(return_value="at"))
        self.mp.setattr(
            auth_routes,
            "_github_get_user_info",
            AsyncMock(return_value={**identity, "login": "octo-cat"}),
        )
        self.recording.fake.setex("oauth2_state:st1", 300, "pending")
        bind_browser(self.recording.fake, "st1")
        route = auth_routes.google_callback if provider == "google" else auth_routes.github_callback
        return await self.request(
            route,
            request=profile_request(
                DEFAULT_HOST,
                cookies={oauth_browser.cookie_name(): BOUND_NONCE, **(cookies or {})},
                method="GET",
            ),
            code="c",
            state="st1",
            error=None,
            error_description=None,
        )

    async def password(self, login_id: str, password: str = PASSWORD) -> Any:
        """The password step; the pending token when a second step follows."""
        self.recording.commands.clear()
        step = await self.request(
            auth_routes.password_login,
            body=auth_routes.PasswordLoginRequest(login_id=login_id, password=password),
            request=profile_request(DEFAULT_HOST),
            return_to=None,
        )
        token = getattr(step, "mfa_session_token", None)
        if token:
            self.tokens[token] = "<token>"
            last = self.seen[-1]
            named = commands(self.recording, self.tokens)
            self.seen[-1] = last._replace(redis=named)
        return token


def _session_cookie(response: Response) -> str | None:
    for header in response.headers.getlist("set-cookie"):
        name, _, value = header.partition("=")
        if name == SESSION_COOKIE_NAME:
            return value.split(";", 1)[0]
    return None


Path = Callable[[World], Awaitable[None]]


# --- the paths ----------------------------------------------------------------------------


async def _password(world: World) -> None:
    account = await world.account("owner", password_hash=PASSWORD_HASH)
    world.session(account, "<old sid>")
    await world.password(account.email)


async def _wrong_password(world: World) -> None:
    account = await world.account("owner", password_hash=PASSWORD_HASH)
    await world.password(account.email, "not the password")


async def _unknown_identifier(world: World) -> None:
    await world.password("nobody@example.test")


async def _password_totp(world: World) -> None:
    secret = generate_totp_secret()
    account = await world.account(
        "owner",
        password_hash=PASSWORD_HASH,
        totp_enabled=True,
        totp_secret=get_encryptor().encrypt(secret),
    )
    token = await world.password(account.email)
    code = pyotp.TOTP(secret).now()
    world.tokens[code] = "<code>"
    await world.request(
        auth_routes.mfa_verify,
        body=auth_routes.MfaVerifyRequest(mfa_session_token=token, totp_code=code),
        request=profile_request(DEFAULT_HOST),
        return_to=None,
    )


async def _passkey(world: World) -> None:
    account = await world.account("owner")
    device = await world.passkey(account)
    options = await world.request(pk.authenticate_options, request=profile_request(DEFAULT_HOST))
    binding = (await world.redis.keys("webauthn_browser:*"))[0].split(":", 1)[1]
    await world.request(
        pk.authenticate_verify,
        db=True,
        body=pk.SignIn(
            challenge=options["challenge"],
            credential=device.response(options["challenge"], pk._handle(account), count=2),
        ),
        request=profile_request(DEFAULT_HOST, cookies={pk._BROWSER_COOKIE: binding}),
        return_to=None,
    )


async def _password_passkey(world: World) -> None:
    account = await world.account(
        "owner",
        password_hash=PASSWORD_HASH,
        totp_enabled=True,
        totp_secret=get_encryptor().encrypt(generate_totp_secret()),
    )
    device = await world.passkey(account)
    token = await world.password(account.email)
    options = await world.request(
        pk.second_step_options,
        db=True,
        body=pk.MfaOptions(mfa_session_token=token),
        request=profile_request(DEFAULT_HOST),
    )
    await world.request(
        pk.second_step_verify,
        db=True,
        body=pk.MfaPasskeyVerify(
            mfa_session_token=token,
            challenge=options["challenge"],
            credential=device.response(options["challenge"], pk._handle(account), count=2),
        ),
        request=profile_request(DEFAULT_HOST),
        return_to=None,
    )


def _linked(provider: str) -> Path:
    async def path(world: World) -> None:
        account = await world.account("owner")
        sub = await world.link(account, provider)
        world.session(account, "<old sid>")
        await world.callback(provider, sub, account.email)

    return path


def _created(provider: str) -> Path:
    async def path(world: World) -> None:
        world.mp.setattr(get_settings(), "allow_registration", True)
        name = uuid4().hex[:10]
        await world.callback(provider, f"new-{name}", f"new-{name}@example.test")

    return path


async def _linked_automatically(world: World) -> None:
    email, user_id = await _email_account(world.maker)
    world.tokens[user_id] = "<owner>"
    await world.callback("google", f"g-{uuid4().hex[:10]}", email)
    async with world.maker() as db:
        links = await db.scalars(
            select(UserOAuthProvider.provider).where(UserOAuthProvider.user_id == user_id)
        )
        assert links.all() == ["google"]


async def _confirmed_by_mail(world: World) -> None:
    email, user_id = await _email_account(world.maker, domain="example.test")
    world.tokens[user_id] = "<owner>"
    await world.callback("github", str(uuid4().int)[:9], email)
    (offer,) = world.offers
    mail = MagicMock()
    mail.send_provider_link_confirmation = AsyncMock(return_value=True)
    await link_svc.process_link_offer(
        **offer, session_factory=world.maker, email_service=mail, redis=world.redis
    )
    sent = mail.send_provider_link_confirmation.await_args.kwargs
    await world.request(
        confirm_routes.complete_provider_link,
        db=True,
        body=confirm_routes.ProviderLinkTokenBody(token=sent["confirm_url"].split("token=", 1)[1]),
        request=profile_request(DEFAULT_HOST, cookies={oauth_browser.cookie_name(): BOUND_NONCE}),
    )


def _added(provider: str) -> Path:
    async def path(world: World) -> None:
        first = await world.account("first")
        second = await world.account("second")
        sub = await world.link(second, provider)
        world.session(second, "<old sid>")
        sid = world.session(first)
        world.recording.fake.setex("oauth2_add_to_session:st1", 300, sid)
        await world.callback(provider, sub, second.email, cookies={SESSION_COOKIE_NAME: sid})
        assert world.sid == sid
        held = [account["user_id"] for account in world.manager.list_accounts(sid)]
        assert sorted(held) == sorted([first.user_id, second.user_id])

    return path


PATHS: dict[str, Path] = {
    "password": _password,
    "wrong password": _wrong_password,
    "unknown identifier": _unknown_identifier,
    "password, then a code": _password_totp,
    "passkey": _passkey,
    "password, then a passkey": _password_passkey,
    "google, linked account": _linked("google"),
    "github, linked account": _linked("github"),
    "google, new account": _created("google"),
    "github, new account": _created("github"),
    "google, linked automatically": _linked_automatically,
    "github, confirmed by mail": _confirmed_by_mail,
    "google, added to a session": _added("google"),
    "github, added to a session": _added("github"),
}

EXPECTED_DB: dict[str, list[Seen]] = {
    "password": [
        Seen(
            answer=(
                200,
                '{"success":true,"mfa_required":false,"mfa_session_token":null,"redirect_url":"http://localhost:3000/workspace/dashboard"}',
            ),
            session_cookie=True,
            records=[("sign_in_succeeded", "password", None, True)],
            redis=[
                ("get", "login_attempts:user:<owner>"),
                ("setex", "session:<new sid>"),
                ("sadd", "user_sessions:<owner>"),
                ("expire", "user_sessions:<owner>"),
                ("set", "signin_sweep_lock:<owner>"),
                ("get", "session:<new sid>"),
                ("watch", "signin_sweep_lock:<owner>"),
                ("get", "signin_sweep_lock:<owner>"),
                ("multi", ""),
                ("set", "signin_sweep_fence:<owner>"),
                ("smembers", "user_sessions:<owner>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<old sid>"),
                ("watch", "signin_sweep_fence:<owner>"),
                ("get", "signin_sweep_fence:<owner>"),
                ("multi", ""),
                ("delete", "session:<old sid>"),
                ("srem", "user_sessions:<owner>"),
                ("get", "session:<new sid>"),
                ("watch", "signin_sweep_lock:<owner>"),
                ("get", "signin_sweep_lock:<owner>"),
                ("multi", ""),
                ("delete", "signin_sweep_lock:<owner>"),
                ("delete", "login_attempts:user:<owner>"),
            ],
            sql=[
                "SELECT users",
                "SELECT users",
                "SELECT users FOR SHARE",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "UPDATE users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        )
    ],
    "wrong password": [
        Seen(
            answer=("InvalidCredentialsError", 401, "AUTH-002", "Invalid credentials"),
            session_cookie=False,
            records=[("sign_in_failed", "password", "invalid_credentials", True)],
            redis=[
                ("get", "login_attempts:user:<owner>"),
                ("incr", "login_attempts:user:<owner>"),
                ("expire", "login_attempts:user:<owner>"),
            ],
            sql=["SELECT users", "SELECT users"],
        )
    ],
    "unknown identifier": [
        Seen(
            answer=("InvalidCredentialsError", 401, "AUTH-002", "Invalid credentials"),
            session_cookie=False,
            records=[("sign_in_failed", "password", "invalid_credentials", False)],
            redis=[
                ("get", "login_attempts:id:nobody@example.test"),
                ("incr", "login_attempts:id:nobody@example.test"),
                ("expire", "login_attempts:id:nobody@example.test"),
            ],
            sql=["SELECT users", "SELECT users"],
        )
    ],
    "password, then a code": [
        Seen(
            answer=("PasswordLoginStep", ["totp"]),
            session_cookie=False,
            records=[],
            redis=[
                ("get", "login_attempts:user:<owner>"),
                ("setex", "mfa_pending:<token>"),
                ("setex", "mfa_pending_cred:<token>"),
            ],
            sql=["SELECT users", "SELECT users", "SELECT webauthn_credentials"],
        ),
        Seen(
            answer=(
                200,
                '{"success":true,"mfa_required":false,"mfa_session_token":null,"redirect_url":"http://localhost:3000/workspace/dashboard"}',
            ),
            session_cookie=True,
            records=[("sign_in_succeeded", "password_totp", None, True)],
            redis=[
                ("get", "mfa_pending:<token>"),
                ("incr", "login_attempts:user:<owner>"),
                ("expire", "login_attempts:user:<owner>"),
                ("get", "mfa_pending_cred:<token>"),
                ("delete", "mfa_pending_cred:<token>"),
                ("get", "mfa_pending_terms:<token>"),
                ("set", "mfa_totp_used:<owner>:<digest>"),
                ("delete", "mfa_pending:<token>"),
                ("setex", "session:<new sid>"),
                ("sadd", "user_sessions:<owner>"),
                ("expire", "user_sessions:<owner>"),
                ("set", "signin_sweep_lock:<owner>"),
                ("get", "session:<new sid>"),
                ("watch", "signin_sweep_lock:<owner>"),
                ("get", "signin_sweep_lock:<owner>"),
                ("multi", ""),
                ("set", "signin_sweep_fence:<owner>"),
                ("smembers", "user_sessions:<owner>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<new sid>"),
                ("watch", "signin_sweep_lock:<owner>"),
                ("get", "signin_sweep_lock:<owner>"),
                ("multi", ""),
                ("delete", "signin_sweep_lock:<owner>"),
                ("delete", "login_attempts:user:<owner>"),
            ],
            sql=[
                "SELECT users",
                "SELECT users FOR SHARE",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "UPDATE users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        ),
    ],
    "passkey": [
        Seen(
            answer=["allowCredentials", "challenge", "rpId", "timeout", "userVerification"],
            session_cookie=False,
            records=[],
            redis=[],
            sql=[],
        ),
        Seen(
            answer={"redirect_url": "http://localhost:3000/workspace/dashboard"},
            session_cookie=True,
            records=[("sign_in_succeeded", "passkey", None, True)],
            redis=[
                ("setex", "session:<new sid>"),
                ("sadd", "user_sessions:<owner>"),
                ("expire", "user_sessions:<owner>"),
                ("set", "signin_sweep_lock:<owner>"),
                ("get", "session:<new sid>"),
                ("watch", "signin_sweep_lock:<owner>"),
                ("get", "signin_sweep_lock:<owner>"),
                ("multi", ""),
                ("set", "signin_sweep_fence:<owner>"),
                ("smembers", "user_sessions:<owner>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<new sid>"),
                ("watch", "signin_sweep_lock:<owner>"),
                ("get", "signin_sweep_lock:<owner>"),
                ("multi", ""),
                ("delete", "signin_sweep_lock:<owner>"),
                ("delete", "login_attempts:user:<owner>"),
            ],
            sql=[
                "SELECT webauthn_credentials",
                "SELECT users FOR UPDATE",
                "SELECT webauthn_credentials FOR UPDATE",
                "UPDATE webauthn_credentials",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "UPDATE users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        ),
    ],
    "password, then a passkey": [
        Seen(
            answer=("PasswordLoginStep", ["totp", "passkey"]),
            session_cookie=False,
            records=[],
            redis=[
                ("get", "login_attempts:user:<owner>"),
                ("setex", "mfa_pending:<token>"),
                ("setex", "mfa_pending_cred:<token>"),
            ],
            sql=["SELECT users", "SELECT users", "SELECT webauthn_credentials"],
        ),
        Seen(
            answer=["allowCredentials", "challenge", "rpId", "timeout", "userVerification"],
            session_cookie=False,
            records=[],
            redis=[("get", "mfa_pending:<token>"), ("get", "login_attempts:user:<owner>")],
            sql=["SELECT webauthn_credentials"],
        ),
        Seen(
            answer={"redirect_url": "http://localhost:3000/workspace/dashboard"},
            session_cookie=True,
            records=[("sign_in_succeeded", "password_passkey", None, True)],
            redis=[
                ("get", "mfa_pending:<token>"),
                ("incr", "login_attempts:user:<owner>"),
                ("expire", "login_attempts:user:<owner>"),
                ("get", "mfa_pending_cred:<token>"),
                ("delete", "mfa_pending_cred:<token>"),
                ("get", "mfa_pending_terms:<token>"),
                ("delete", "mfa_pending:<token>"),
                ("setex", "session:<new sid>"),
                ("sadd", "user_sessions:<owner>"),
                ("expire", "user_sessions:<owner>"),
                ("set", "signin_sweep_lock:<owner>"),
                ("get", "session:<new sid>"),
                ("watch", "signin_sweep_lock:<owner>"),
                ("get", "signin_sweep_lock:<owner>"),
                ("multi", ""),
                ("set", "signin_sweep_fence:<owner>"),
                ("smembers", "user_sessions:<owner>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<new sid>"),
                ("watch", "signin_sweep_lock:<owner>"),
                ("get", "signin_sweep_lock:<owner>"),
                ("multi", ""),
                ("delete", "signin_sweep_lock:<owner>"),
                ("delete", "login_attempts:user:<owner>"),
            ],
            sql=[
                "SELECT webauthn_credentials",
                "SELECT users FOR UPDATE",
                "SELECT webauthn_credentials FOR UPDATE",
                "UPDATE webauthn_credentials",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "UPDATE users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        ),
    ],
    "google, linked account": [
        Seen(
            answer=(303, "http://localhost:3000/workspace/dashboard"),
            session_cookie=True,
            records=[("sign_in_succeeded", "google", None, True)],
            redis=[
                ("get", "oauth2_state:st1"),
                ("delete", "oauth2_state:st1"),
                ("get", "oauth2_beta_invite:st1"),
                ("get", "oauth2_accepted_terms:st1"),
                ("get", "oauth2_signup_prefs:st1"),
                ("get", "oauth2_flow:st1"),
                ("delete", "oauth2_flow:st1"),
                ("get", "oauth2_link_proof:st1"),
                ("delete", "oauth2_link_proof:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_user:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_add_to_session:st1"),
                ("smembers", "user_sessions:<owner>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<old sid>"),
                ("delete", "session:<old sid>"),
                ("srem", "user_sessions:<owner>"),
                ("smembers", "user_sessions:<google sub>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("setex", "session:<new sid>"),
                ("sadd", "user_sessions:<owner>"),
                ("expire", "user_sessions:<owner>"),
                ("get", "oauth2_return_to:st1"),
            ],
            sql=[
                "SELECT signup_gate_config",
                "SELECT signup_allowlist",
                "SELECT signup_allowlist",
                "SELECT users",
                "SELECT user_oauth_providers",
                "SELECT users",
                "UPDATE users",
                "UPDATE user_oauth_providers",
                "SELECT users",
                "SELECT users",
                "SELECT workspace_invitations",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        )
    ],
    "github, linked account": [
        Seen(
            answer=(303, "http://localhost:3000/workspace/dashboard"),
            session_cookie=True,
            records=[("sign_in_succeeded", "github", None, True)],
            redis=[
                ("get", "oauth2_state:st1"),
                ("delete", "oauth2_state:st1"),
                ("get", "oauth2_beta_invite:st1"),
                ("get", "oauth2_accepted_terms:st1"),
                ("get", "oauth2_signup_prefs:st1"),
                ("get", "oauth2_flow:st1"),
                ("delete", "oauth2_flow:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_user:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_add_to_session:st1"),
                ("smembers", "user_sessions:<owner>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<old sid>"),
                ("delete", "session:<old sid>"),
                ("srem", "user_sessions:<owner>"),
                ("smembers", "user_sessions:<github sub>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("setex", "session:<new sid>"),
                ("sadd", "user_sessions:<owner>"),
                ("expire", "user_sessions:<owner>"),
                ("get", "oauth2_return_to:st1"),
            ],
            sql=[
                "SELECT signup_gate_config",
                "SELECT signup_allowlist",
                "SELECT users",
                "SELECT user_oauth_providers",
                "SELECT users",
                "UPDATE users",
                "UPDATE user_oauth_providers",
                "SELECT users",
                "SELECT users",
                "SELECT workspace_invitations",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        )
    ],
    "google, new account": [
        Seen(
            answer=(303, "http://localhost:3000/workspace/dashboard"),
            session_cookie=True,
            records=[("sign_in_succeeded", "google", None, True)],
            redis=[
                ("get", "oauth2_state:st1"),
                ("delete", "oauth2_state:st1"),
                ("get", "oauth2_beta_invite:st1"),
                ("get", "oauth2_accepted_terms:st1"),
                ("get", "oauth2_signup_prefs:st1"),
                ("get", "oauth2_flow:st1"),
                ("delete", "oauth2_flow:st1"),
                ("get", "oauth2_link_proof:st1"),
                ("delete", "oauth2_link_proof:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_user:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_add_to_session:st1"),
                ("smembers", "user_sessions:<google sub>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("setex", "session:<new sid>"),
                ("sadd", "user_sessions:<google sub>"),
                ("expire", "user_sessions:<google sub>"),
                ("get", "oauth2_return_to:st1"),
            ],
            sql=[
                "SELECT signup_gate_config",
                "SELECT signup_allowlist",
                "SELECT signup_allowlist",
                "SELECT users",
                "SELECT users",
                "SELECT user_oauth_providers",
                "SELECT users",
                "SELECT pg_advisory_xact_lock",
                "SELECT users FOR UPDATE",
                "INSERT users",
                "INSERT user_oauth_providers",
                "SELECT users",
                "SELECT workspace_invitations",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        )
    ],
    "github, new account": [
        Seen(
            answer=(303, "http://localhost:3000/workspace/dashboard"),
            session_cookie=True,
            records=[("sign_in_succeeded", "github", None, True)],
            redis=[
                ("get", "oauth2_state:st1"),
                ("delete", "oauth2_state:st1"),
                ("get", "oauth2_beta_invite:st1"),
                ("get", "oauth2_accepted_terms:st1"),
                ("get", "oauth2_signup_prefs:st1"),
                ("get", "oauth2_flow:st1"),
                ("delete", "oauth2_flow:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_user:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_add_to_session:st1"),
                ("smembers", "user_sessions:<github sub>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("setex", "session:<new sid>"),
                ("sadd", "user_sessions:<github sub>"),
                ("expire", "user_sessions:<github sub>"),
                ("get", "oauth2_return_to:st1"),
            ],
            sql=[
                "SELECT signup_gate_config",
                "SELECT signup_allowlist",
                "SELECT users",
                "SELECT users",
                "SELECT user_oauth_providers",
                "SELECT users",
                "SELECT pg_advisory_xact_lock",
                "SELECT users FOR UPDATE",
                "INSERT users",
                "INSERT user_oauth_providers",
                "SELECT users",
                "SELECT workspace_invitations",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        )
    ],
    "google, linked automatically": [
        Seen(
            answer=(303, "http://localhost:3000/workspace/dashboard"),
            session_cookie=True,
            records=[("sign_in_succeeded", "google", None, True)],
            redis=[
                ("get", "oauth2_state:st1"),
                ("delete", "oauth2_state:st1"),
                ("get", "oauth2_beta_invite:st1"),
                ("get", "oauth2_accepted_terms:st1"),
                ("get", "oauth2_signup_prefs:st1"),
                ("get", "oauth2_flow:st1"),
                ("delete", "oauth2_flow:st1"),
                ("get", "oauth2_link_proof:st1"),
                ("delete", "oauth2_link_proof:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_user:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_add_to_session:st1"),
                ("smembers", "user_sessions:<owner>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("smembers", "user_sessions:<google sub>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("setex", "session:<new sid>"),
                ("sadd", "user_sessions:<owner>"),
                ("expire", "user_sessions:<owner>"),
                ("get", "oauth2_return_to:st1"),
            ],
            sql=[
                "SELECT signup_gate_config",
                "SELECT signup_allowlist",
                "SELECT signup_allowlist",
                "SELECT users",
                "SELECT user_oauth_providers",
                "SELECT users",
                "SELECT pg_advisory_xact_lock",
                "SELECT users FOR UPDATE",
                "SELECT user_oauth_providers",
                "INSERT audit_logs",
                "UPDATE users",
                "INSERT user_oauth_providers",
                "SELECT users",
                "SELECT users",
                "SELECT workspace_invitations",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        )
    ],
    "github, confirmed by mail": [
        Seen(
            answer=(303, "http://localhost:3000/login?error=email_in_use&link_hint=true"),
            session_cookie=False,
            records=[("sign_in_failed", "github", "email_in_use", False)],
            redis=[
                ("get", "oauth2_state:st1"),
                ("delete", "oauth2_state:st1"),
                ("get", "oauth2_beta_invite:st1"),
                ("get", "oauth2_accepted_terms:st1"),
                ("get", "oauth2_signup_prefs:st1"),
                ("get", "oauth2_flow:st1"),
                ("delete", "oauth2_flow:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_user:st1"),
                ("get", "oauth2_add_to_session:st1"),
                ("get", "oauth2_return_to:st1"),
                ("delete", "oauth2_add_to_session:st1"),
            ],
            sql=[
                "SELECT signup_gate_config",
                "SELECT signup_allowlist",
                "SELECT users",
                "SELECT user_oauth_providers",
                "SELECT users",
                "SELECT pg_advisory_xact_lock",
                "SELECT users FOR UPDATE",
                "SELECT user_oauth_providers",
            ],
        ),
        Seen(
            answer=(200, '{"redirect_url":"http://localhost:3000/workspace/dashboard"}'),
            session_cookie=True,
            records=[("sign_in_succeeded", "provider_link_confirm", None, True)],
            redis=[
                ("setex", "session:<new sid>"),
                ("sadd", "user_sessions:<owner>"),
                ("expire", "user_sessions:<owner>"),
                ("set", "signin_sweep_lock:<owner>"),
                ("get", "session:<new sid>"),
                ("watch", "signin_sweep_lock:<owner>"),
                ("get", "signin_sweep_lock:<owner>"),
                ("multi", ""),
                ("set", "signin_sweep_fence:<owner>"),
                ("smembers", "user_sessions:<owner>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<new sid>"),
                ("watch", "signin_sweep_lock:<owner>"),
                ("get", "signin_sweep_lock:<owner>"),
                ("multi", ""),
                ("delete", "signin_sweep_lock:<owner>"),
            ],
            sql=[
                "SELECT users FOR UPDATE",
                "SELECT user_oauth_providers",
                "SELECT user_oauth_providers",
                "SELECT users",
                "INSERT audit_logs",
                "UPDATE users",
                "INSERT user_oauth_providers",
                "SELECT users FOR SHARE",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "UPDATE users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        ),
    ],
    "google, added to a session": [
        Seen(
            answer=(303, "http://localhost:3000/workspace/dashboard"),
            session_cookie=True,
            records=[("sign_in_succeeded", "google", None, True)],
            redis=[
                ("get", "oauth2_state:st1"),
                ("delete", "oauth2_state:st1"),
                ("get", "oauth2_beta_invite:st1"),
                ("get", "oauth2_accepted_terms:st1"),
                ("get", "oauth2_signup_prefs:st1"),
                ("get", "oauth2_flow:st1"),
                ("delete", "oauth2_flow:st1"),
                ("get", "oauth2_link_proof:st1"),
                ("delete", "oauth2_link_proof:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_user:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_add_to_session:st1"),
                ("delete", "oauth2_add_to_session:st1"),
                ("get", "session:<sid>"),
                ("smembers", "user_sessions:<second>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<old sid>"),
                ("delete", "session:<old sid>"),
                ("srem", "user_sessions:<second>"),
                ("smembers", "user_sessions:<google sub>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<sid>"),
                ("set", "session:<sid>"),
                ("sadd", "user_sessions:<first>"),
                ("expire", "user_sessions:<first>"),
                ("sadd", "user_sessions:<second>"),
                ("expire", "user_sessions:<second>"),
                ("get", "oauth2_return_to:st1"),
            ],
            sql=[
                "SELECT signup_gate_config",
                "SELECT signup_allowlist",
                "SELECT signup_allowlist",
                "SELECT users",
                "SELECT user_oauth_providers",
                "SELECT users",
                "UPDATE users",
                "UPDATE user_oauth_providers",
                "SELECT users",
                "SELECT users",
                "SELECT workspace_invitations",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        )
    ],
    "github, added to a session": [
        Seen(
            answer=(303, "http://localhost:3000/workspace/dashboard"),
            session_cookie=True,
            records=[("sign_in_succeeded", "github", None, True)],
            redis=[
                ("get", "oauth2_state:st1"),
                ("delete", "oauth2_state:st1"),
                ("get", "oauth2_beta_invite:st1"),
                ("get", "oauth2_accepted_terms:st1"),
                ("get", "oauth2_signup_prefs:st1"),
                ("get", "oauth2_flow:st1"),
                ("delete", "oauth2_flow:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_state_user:st1"),
                ("get", "oauth2_state_intent:st1"),
                ("get", "oauth2_add_to_session:st1"),
                ("delete", "oauth2_add_to_session:st1"),
                ("get", "session:<sid>"),
                ("smembers", "user_sessions:<second>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<old sid>"),
                ("delete", "session:<old sid>"),
                ("srem", "user_sessions:<second>"),
                ("smembers", "user_sessions:<github sub>"),
                ("set", "session_index:since"),
                ("get", "session_index:since"),
                ("scan", "0"),
                ("get", "session:<sid>"),
                ("set", "session:<sid>"),
                ("sadd", "user_sessions:<first>"),
                ("expire", "user_sessions:<first>"),
                ("sadd", "user_sessions:<second>"),
                ("expire", "user_sessions:<second>"),
                ("get", "oauth2_return_to:st1"),
            ],
            sql=[
                "SELECT signup_gate_config",
                "SELECT signup_allowlist",
                "SELECT users",
                "SELECT user_oauth_providers",
                "SELECT users",
                "UPDATE users",
                "UPDATE user_oauth_providers",
                "SELECT users",
                "SELECT users",
                "SELECT workspace_invitations",
                "SELECT users",
                "SELECT current_setting",
                "SAVEPOINT",
                "SELECT set_config",
                "SELECT pg_advisory_xact_lock",
                "RELEASE SAVEPOINT",
                "SELECT set_config",
                "SELECT users",
                "SELECT workspace_members",
                "SELECT users FOR UPDATE",
                "INSERT workspaces",
                "INSERT workspace_members",
                "SELECT users",
                "UPDATE users",
                "SELECT workspaces",
                "SELECT workspaces",
                "SELECT referral_grants",
                "SELECT users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        )
    ],
}


@pytest_asyncio.fixture(loop_scope="session")
async def world(monkeypatch, maker, async_engine, env, db_session, sign_in_sink):  # noqa: F811
    await _gate(db_session, enabled=False)
    bind_get_db(monkeypatch, maker)
    set_policy(monkeypatch, "off")
    set_password_login(monkeypatch, True)
    set_providers(monkeypatch, "google", "github")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "http://localhost:8080/cb")
    built = World(monkeypatch, maker, async_engine, sign_in_sink)
    monkeypatch.setattr(auth_routes, "_session_manager", built.manager)
    monkeypatch.setattr(auth_routes, "get_role_manager", lambda: RoleManager(use_postgres=True))
    monkeypatch.setattr(auth_routes, "spawn_link_offer", lambda **kw: built.offers.append(kw))
    monkeypatch.setattr(auth_routes, "spawn_security_notification", MagicMock())
    monkeypatch.setattr(
        "services.security_notification_service.spawn_security_notification", MagicMock()
    )
    return built


@pytest.mark.parametrize("name", PATHS)
async def test_a_sign_in_without_a_host_profile(monkeypatch, world, name) -> None:
    entered = no_access_read(monkeypatch)

    await PATHS[name](world)

    assert world.seen == EXPECTED_DB[name]
    assert entered == []
    assert not [sql for sql in world.statements if "account_host_profiles" in sql]
