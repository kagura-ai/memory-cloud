"""The password sign-in as it is, on PostgreSQL, before a profile start (#3401).

``EXPECTED_DB`` and ``ASYNC_COMMANDS`` hold what paths of the password sign-in
do with ``HOST_PROFILES`` empty; ``LISTED_STATEMENTS`` and ``LISTED_COMMANDS``
hold what a listed profile adds on the default host. They extend the pins of
``test_sign_in_route_pins_db.py`` by four paths and by the commands of the
application's asyncio Redis client. The literals were taken before the sign-in
could answer a start ticket and are not edited to follow it.

The harness is the one of ``test_sign_in_route_pins_db.py``.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import functools
from types import SimpleNamespace
from typing import Any

import pyotp
import pytest
from pydantic import BaseModel
from sqlalchemy import update

from api.routes import auth as auth_routes
from auth.recovery_codes import issue_codes
from auth.session_grant import SessionGrant
from auth.totp import generate_totp_secret
from config.settings import get_settings
from models.auth import User
from tests.api._profile_requests import DEFAULT_HOST, profile_request
from tests.auth._host_profiles import LISTED, no_access_read, use_profiles
from tests.integration import test_sign_in_route_pins_db as pins
from tests.integration._sign_in_pins import commands
from tests.integration.test_profile_sign_in_db import _is_pinned_plus
from tests.integration.test_sign_in_route_pins_db import (  # noqa: F401
    PASSWORD,
    PASSWORD_HASH,
    Seen,
    World,
    env,
    maker,
    someone,
    world,
)
from utils.encryption import get_encryptor

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

VERSION = "2026-09"


class StartWorld(World):
    """``World`` on any host, which records the asyncio Redis client as well."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        #: The commands of the asyncio client, one list per request.
        self.async_commands: list[list[tuple[str, str]]] = []
        self._sent: list[tuple[str, str]] = []
        self._watch(self.redis)
        make_pipeline = self.redis.pipeline

        def _pipeline(*args: Any, **kwargs: Any) -> Any:
            pipe = make_pipeline(*args, **kwargs)
            self._watch(pipe)
            return pipe

        self.mp.setattr(self.redis, "pipeline", _pipeline, raising=False)

    def _watch(self, client: Any) -> None:
        """Record every command sent, or queued, through ``client``."""
        real = client.execute_command

        def _execute(*args: Any, **options: Any) -> Any:
            self._sent.append((str(args[0]).lower(), str(args[1]) if len(args) > 1 else ""))
            return real(*args, **options)

        self.mp.setattr(client, "execute_command", _execute, raising=False)

    def asynchronous(self) -> list[list[tuple[str, str]]]:
        """``async_commands`` with the run's random parts named."""
        return [
            commands(SimpleNamespace(commands=sent), self.tokens) for sent in self.async_commands
        ]

    async def request(self, route: Any, *, db: bool = False, **kwargs: Any) -> Any:
        self._sent.clear()
        try:
            return await super().request(route, db=db, **kwargs)
        finally:
            self.async_commands.append(list(self._sent))

    async def request_model(self, route: Any, *, db: bool = False, **kwargs: Any) -> Any:
        """``request`` for a route that answers with a model: its name and its fields."""
        answered: list[BaseModel] = []

        @functools.wraps(route)
        async def _named(**known: Any) -> Any:
            result = await route(**known)
            if not isinstance(result, BaseModel):
                return result
            answered.append(result)
            return result.model_dump(mode="json")

        result = await self.request(_named, db=db, **kwargs)
        if not answered:
            return result
        name = type(answered[0]).__name__
        self.seen[-1] = self.seen[-1]._replace(answer=(name, result))
        return answered[0]

    async def password_on(
        self, host: bytes, login_id: str, *, accepted_terms: str | None = None
    ) -> Any:
        """``password`` on ``host``; the pending token when a second step follows."""
        step = await self.request(
            auth_routes.password_login,
            body=auth_routes.PasswordLoginRequest(
                login_id=login_id, password=PASSWORD, accepted_terms=accepted_terms
            ),
            request=profile_request(host),
            return_to=None,
        )
        token = getattr(step, "mfa_session_token", None)
        if token:
            self.tokens[token] = "<token>"
            self.seen[-1] = self.seen[-1]._replace(redis=commands(self.recording, self.tokens))
        return token

    async def code_on(self, host: bytes, token: str, code: str) -> Any:
        """The second step with a code."""
        self.tokens[code] = "<code>"
        return await self.request(
            auth_routes.mfa_verify,
            body=auth_routes.MfaVerifyRequest(mfa_session_token=token, totp_code=code),
            request=profile_request(host),
            return_to=None,
        )

    def session_on(self, host_profile: str, account: Any, name: str = "<sid>") -> str:
        """An open session of ``account`` on ``host_profile``, not recorded."""
        identity = {
            "sub": account.user_id,
            "user_id": account.user_id,
            "email": account.email,
            "role": "user",
        }
        sid = self.manager.create_session(
            identity,
            amr="pwd",
            host_profile=host_profile,
            grant=SessionGrant(account.user_id, host_profile),
        )
        self.tokens[sid] = name
        return sid

    async def two_step_account(self) -> SimpleNamespace:
        """An account with a password, TOTP and recovery codes (``secret``, ``codes``)."""
        secret = generate_totp_secret()
        codes, hashes = issue_codes()
        account = await self.account(
            "owner",
            password_hash=PASSWORD_HASH,
            totp_enabled=True,
            totp_secret=get_encryptor().encrypt(secret),
        )
        async with self.maker() as db:
            await db.execute(
                update(User)
                .where(User.user_id == account.user_id)
                .values(totp_recovery_hashes=hashes)
            )
            await db.commit()
        account.secret = secret
        account.codes = codes
        return account


@pytest.fixture
def _start_world_class(monkeypatch) -> None:
    monkeypatch.setattr(pins, "World", StartWorld)


@pytest.fixture
def start_world(_start_world_class, world) -> StartWorld:  # noqa: F811
    """The world of the released pins, built from the subclass above."""
    assert isinstance(world, StartWorld)
    return world


# --- the paths ------------------------------------------------------------------------------


async def _recovery_code(world: StartWorld) -> None:  # noqa: F811
    account = await world.two_step_account()
    token = await world.password_on(DEFAULT_HOST, account.email)
    await world.code_on(DEFAULT_HOST, token, account.codes[0])


async def _terms(world: StartWorld) -> None:  # noqa: F811
    world.mp.setattr(get_settings(), "terms_version", VERSION)
    account = await world.account("owner", password_hash=PASSWORD_HASH)
    await world.password_on(DEFAULT_HOST, account.email, accepted_terms=VERSION)


async def _code_and_terms(world: StartWorld) -> None:  # noqa: F811
    world.mp.setattr(get_settings(), "terms_version", VERSION)
    account = await world.two_step_account()
    token = await world.password_on(DEFAULT_HOST, account.email, accepted_terms=VERSION)
    await world.code_on(DEFAULT_HOST, token, pyotp.TOTP(account.secret).now())


async def _wrong_code(world: StartWorld) -> None:  # noqa: F811
    account = await world.two_step_account()
    token = await world.password_on(DEFAULT_HOST, account.email)
    await world.code_on(DEFAULT_HOST, token, "not a code")


PATHS: dict[str, Any] = {
    "password, then a recovery code": _recovery_code,
    "password, terms accepted": _terms,
    "password, then a code, terms accepted": _code_and_terms,
    "password, then a wrong code": _wrong_code,
}
#: Paths of the released pins whose asyncio commands are recorded here as well.
RELEASED = ("password", "wrong password", "unknown identifier", "password, then a code")

EXPECTED_DB: dict[str, list[Seen]] = {
    "password, then a recovery code": [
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
            records=[("sign_in_succeeded", "password_recovery_code", None, True)],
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
                "SELECT users",
                "SELECT users FOR UPDATE",
                "UPDATE users",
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
                "SELECT users FOR UPDATE",
                "INSERT audit_logs",
                "UPDATE users",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        ),
    ],
    "password, terms accepted": [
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
                "SELECT users FOR UPDATE",
                "SELECT terms_acceptances",
                "INSERT audit_logs",
                "INSERT terms_acceptances",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        )
    ],
    "password, then a code, terms accepted": [
        Seen(
            answer=("PasswordLoginStep", ["totp"]),
            session_cookie=False,
            records=[],
            redis=[
                ("get", "login_attempts:user:<owner>"),
                ("setex", "mfa_pending:<token>"),
                ("setex", "mfa_pending_cred:<token>"),
                ("setex", "mfa_pending_terms:<token>"),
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
                ("delete", "mfa_pending_terms:<token>"),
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
                "SELECT users FOR UPDATE",
                "SELECT terms_acceptances",
                "INSERT audit_logs",
                "INSERT terms_acceptances",
                "SET",
                "SELECT users FOR NO KEY UPDATE",
                "UPDATE users",
                "INSERT user_known_devices",
            ],
        ),
    ],
    "password, then a wrong code": [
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
                "AuthenticationError",
                401,
                "AUTH-001",
                "Invalid TOTP code. Please login again.",
            ),
            session_cookie=False,
            records=[("sign_in_failed", "password_totp", "invalid_code", True)],
            redis=[
                ("get", "mfa_pending:<token>"),
                ("incr", "login_attempts:user:<owner>"),
                ("expire", "login_attempts:user:<owner>"),
                ("get", "mfa_pending_cred:<token>"),
                ("delete", "mfa_pending_cred:<token>"),
                ("get", "mfa_pending_terms:<token>"),
                ("delete", "mfa_pending:<token>"),
            ],
            sql=["SELECT users"],
        ),
    ],
}

#: The commands of the asyncio Redis client, one list per request.
ASYNC_COMMANDS: dict[str, list[list[tuple[str, str]]]] = {
    "password, then a recovery code": [[], []],
    "password, terms accepted": [[]],
    "password, then a code, terms accepted": [[], []],
    "password, then a wrong code": [[], []],
    "password": [[]],
    "wrong password": [[]],
    "unknown identifier": [[]],
    "password, then a code": [[], []],
}

#: What a listed profile adds to a path of ``EXPECTED_DB``, in order.
LISTED_STATEMENTS: dict[str, list[str]] = {
    "password, then a recovery code": [
        "SELECT account_host_profiles",
        "SELECT account_host_profiles",
        "SELECT account_host_profiles",
    ],
    "password, terms accepted": ["SELECT account_host_profiles", "SELECT account_host_profiles"],
    "password, then a code, terms accepted": [
        "SELECT account_host_profiles",
        "SELECT account_host_profiles",
        "SELECT account_host_profiles",
    ],
    "password, then a wrong code": ["SELECT account_host_profiles", "SELECT account_host_profiles"],
}
LISTED_COMMANDS: dict[str, list[tuple[str, str]]] = {
    "password, then a recovery code": [("get", "mfa_pending_profile:<token>")],
    "password, terms accepted": [],
    "password, then a code, terms accepted": [("get", "mfa_pending_profile:<token>")],
    "password, then a wrong code": [("get", "mfa_pending_profile:<token>")],
}


async def test_the_recorder_sees_the_asyncio_client(start_world) -> None:
    """The lists of ``ASYNC_COMMANDS`` are empty because nothing is sent."""

    async def _route() -> dict[str, str]:
        await start_world.redis.set("a", "1", ex=5)
        async with start_world.redis.pipeline(transaction=True) as pipe:
            pipe.incr("b")
            await pipe.execute()
        await start_world.redis.getdel("a")
        return {}

    await start_world.request(_route)

    assert start_world.asynchronous() == [[("set", "a"), ("incrby", "b"), ("getdel", "a")]]


@pytest.mark.parametrize("name", PATHS)
async def test_a_password_sign_in_as_it_is(monkeypatch, start_world, name) -> None:
    entered = no_access_read(monkeypatch)

    await PATHS[name](start_world)

    assert start_world.seen == EXPECTED_DB[name]
    assert entered == []
    assert not [sql for sql in start_world.statements if "account_host_profiles" in sql]


@pytest.mark.parametrize("name", [*PATHS, *RELEASED])
async def test_the_asyncio_client_as_it_is(monkeypatch, start_world, name) -> None:
    no_access_read(monkeypatch)

    await {**pins.PATHS, **PATHS}[name](start_world)

    assert start_world.asynchronous() == ASYNC_COMMANDS[name]


@pytest.mark.parametrize("name", PATHS)
async def test_a_listed_profile_adds_only_these_reads_here(monkeypatch, start_world, name) -> None:
    """The real decision, on the default host: every answer is the empty state's."""
    world = start_world  # noqa: F811
    use_profiles(monkeypatch, LISTED)
    monkeypatch.setattr("auth.host_profile_access._access_db", lambda: world.maker())

    await PATHS[name](world)

    expected = EXPECTED_DB[name]
    assert [seen[:3] for seen in world.seen] == [seen[:3] for seen in expected]
    statements = [shape for seen in world.seen for shape in seen.sql]
    pinned = [shape for seen in expected for shape in seen.sql]
    assert _is_pinned_plus(statements, pinned, LISTED_STATEMENTS[name]), statements
    sent = [command for seen in world.seen for command in seen.redis]
    pinned_commands = [command for seen in expected for command in seen.redis]
    assert _is_pinned_plus(sent, pinned_commands, LISTED_COMMANDS[name]), sent
    assert world.asynchronous() == ASYNC_COMMANDS[name]
    # Reads only, without a lock.
    on_the_rows = [sql for sql in world.statements if "account_host_profiles" in sql]
    assert len(on_the_rows) == len(LISTED_STATEMENTS[name])
    for sql in on_the_rows:
        assert sql.startswith("SELECT ") and " FOR " not in sql
