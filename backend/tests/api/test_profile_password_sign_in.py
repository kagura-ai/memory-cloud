"""Password sign-in and its second step on a host profile (#3389).

- the access decision is taken after the password is verified and before
  anything else is read or written, again at the second step before the
  attempt is reserved, and last when the session is written;
- a pending second step finishes only on the host profile that issued it;
- the counters, the default terms document and the personal workspace of the
  default profile are untouched by a sign-in on another profile.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
from fastapi import HTTPException

from api.routes import auth as auth_routes
from auth.password import hash_password
from auth.recovery_codes import RecoveryClaim
from auth.session import SESSION_COOKIE_NAME, SessionManager
from auth.sign_in_policy import SignInPlan
from config.settings import get_settings
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request, record_rows
from tests.auth._host_profiles import SECOND, THIRD, use_access, use_profiles
from tests.auth._mfa_policy import set_password_login, set_policy
from utils.exceptions import (
    AuthenticationError,
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    InvalidCredentialsError,
)

PASSWORD = "Correct-Horse-1!"
PASSWORD_HASH = hash_password(PASSWORD)
THIRD_HOST = THIRD.hosts[0].encode()
TOTP_CODE = "123456"
RECOVERY_CODE = "0a1b2c3d-0a1b2c3d-0a1b2c3d-0a1b2c3d"
BUDGET = "login_attempts:user:u-1"
REFUSED = ("AUTH-315", 403)
UNAVAILABLE = ("AUTH-304", 503)
VERSION = "2026-09"


class World(SimpleNamespace):
    """The sign-in routes over a fake Redis; what surrounds them is replaced."""

    def keys(self) -> set[str]:
        return set(self.redis.scan_iter("*"))

    def sessions(self) -> set[str]:
        return set(self.redis.scan_iter("session:*"))

    def records(self) -> list[tuple[str, str, str | None, bool]]:
        return record_rows(self.sink.rows)

    async def login(self, host: bytes = SECOND_HOST, **body: Any) -> Any:
        fields = {"login_id": self.user.email, "password": PASSWORD, **body}
        return await auth_routes.password_login(
            auth_routes.PasswordLoginRequest(**fields), profile_request(host), return_to=None
        )

    async def verify(self, token: str, host: bytes = SECOND_HOST, code: str = TOTP_CODE) -> Any:
        body = auth_routes.MfaVerifyRequest(mfa_session_token=token, totp_code=code)
        return await auth_routes.mfa_verify(body, profile_request(host), return_to=None)


@pytest.fixture
def world(monkeypatch, sign_in_sink) -> World:
    redis = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: redis)
    )
    manager = SessionManager(redis_url="redis://fake:6379")
    monkeypatch.setattr(auth_routes, "_session_manager", manager)
    use_profiles(monkeypatch, SECOND, THIRD)
    set_policy(monkeypatch, "off")
    set_password_login(monkeypatch, True)

    log: list[Any] = []
    user = SimpleNamespace(
        id=1,
        user_id="u-1",
        email="person@example.test",
        name="Person",
        role="user",
        password_hash=PASSWORD_HASH,
        mfa_generation=None,
        totp_enabled=False,
        totp_secret=None,
        last_login_at=None,
    )
    result = MagicMock()
    result.scalar_one_or_none.return_value = user
    db = MagicMock(commit=AsyncMock(), rollback=AsyncMock())

    async def execute(*_args: Any, **_kw: Any) -> Any:
        log.append("database")
        return result

    db.execute = execute

    async def get_db():
        yield db

    plan = SignInPlan([])
    built = World(
        redis=redis, manager=manager, log=log, user=user, db=db, sink=sign_in_sink, plan=plan
    )

    async def second_factor_plan(_user: Any) -> SignInPlan:
        log.append("plan")
        return built.plan

    built.workspace = AsyncMock()
    built.prepare = AsyncMock()
    built.verify_password = MagicMock(wraps=auth_routes.verify_password)
    built.resolve = AsyncMock(return_value=user)
    built.sweep = MagicMock(wraps=manager.delete_user_sessions)
    built.verify_totp = MagicMock(return_value=True)
    monkeypatch.setattr(manager, "delete_user_sessions", built.sweep)
    monkeypatch.setattr(auth_routes, "get_db", get_db)
    monkeypatch.setattr(auth_routes, "_second_factor_plan", second_factor_plan)
    monkeypatch.setattr(auth_routes, "resolve_password_login_user", built.resolve)
    monkeypatch.setattr(auth_routes, "password_unchanged", AsyncMock(return_value=True))
    monkeypatch.setattr(auth_routes, "verify_password", built.verify_password)
    monkeypatch.setattr(auth_routes, "verify_totp", built.verify_totp)
    monkeypatch.setattr(auth_routes, "note_browser_sign_in", AsyncMock())
    monkeypatch.setattr(auth_routes, "spawn_security_notification", MagicMock())
    monkeypatch.setattr(
        auth_routes, "get_encryptor", lambda: SimpleNamespace(decrypt=lambda _s: "secret")
    )
    monkeypatch.setattr(
        auth_routes,
        "WorkspaceService",
        MagicMock(return_value=MagicMock(ensure_personal_workspace=built.workspace)),
    )
    monkeypatch.setattr(auth_routes, "_prepare_profile_workspace", built.prepare)
    return built


@pytest.fixture
def second_step(world, monkeypatch) -> World:
    """The account has TOTP and recovery codes; its password step was answered."""
    world.user.totp_enabled = True
    world.user.totp_secret = "enc"
    world.plan = SignInPlan(["totp"])
    world.claim = AsyncMock(return_value=RecoveryClaim("digest", "marker", 2_000_000_000))
    world.settle = AsyncMock(return_value=True)
    monkeypatch.setattr(auth_routes, "claim_login_code", world.claim)
    monkeypatch.setattr(auth_routes, "settle_login_code", world.settle)
    monkeypatch.setattr(get_settings(), "terms_version", VERSION)
    return world


def _code(error: Exception) -> tuple[str, int]:
    return (error.error_code, error.status_code)  # type: ignore[attr-defined]


def _step_state(world: World, token: str) -> dict[str, str | None]:
    """Everything a second step consumes, as it is stored now."""
    return {
        key: world.redis.get(key)
        for key in (
            f"mfa_pending:{token}",
            f"mfa_pending_cred:{token}",
            f"mfa_pending_terms:{token}",
            f"mfa_pending_profile:{token}",
            BUDGET,
        )
    }


# --- the password step ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_refused_account_gets_the_fixed_refusal(monkeypatch, world) -> None:
    await _assert_refused_at_the_password(monkeypatch, world, "refuse")


@pytest.mark.asyncio
async def test_start_is_answered_like_refuse(monkeypatch, world) -> None:
    await _assert_refused_at_the_password(monkeypatch, world, "start")


async def _assert_refused_at_the_password(monkeypatch, world: World, outcome: str) -> None:
    world.redis.setex(BUDGET, 900, 3)
    access = use_access(monkeypatch, default=outcome, log=world.log)

    with pytest.raises(HostProfileAccessRefusedError) as refused:
        await world.login()

    assert _code(refused.value) == REFUSED
    assert refused.value.message == HostProfileAccessRefusedError().message
    assert world.records() == [("sign_in_failed", "password", "profile_not_allowed", True)]
    assert world.sink.rows[0].user_id == "u-1"
    assert access.calls == [("u-1", "second")]
    # No plan, no pending step, no session, and the budget is as it was.
    assert world.log == [("access", "u-1", "second")]
    assert world.keys() == {BUDGET}
    assert world.redis.get(BUDGET) == "3"


@pytest.mark.asyncio
async def test_an_unavailable_decision_is_503_without_a_record(monkeypatch, world) -> None:
    use_access(monkeypatch, default="unavailable", log=world.log)

    with pytest.raises(HostProfileAccessUnavailableError) as failed:
        await world.login()

    assert _code(failed.value) == UNAVAILABLE
    assert world.records() == []
    assert world.keys() == set()
    assert "plan" not in world.log


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False], ids=["wrong password", "unknown identifier"])
async def test_a_wrong_password_never_reaches_the_decision(monkeypatch, world, known) -> None:
    access = use_access(monkeypatch, default="refuse")
    if not known:
        world.resolve.return_value = None

    with pytest.raises(InvalidCredentialsError) as refused:
        await world.login(password="Wrong-Horse-1!")

    assert _code(refused.value) == ("AUTH-002", 401)
    assert world.verify_password.call_count == 1
    assert access.calls == []
    assert world.records() == [("sign_in_failed", "password", "invalid_credentials", known)]


@pytest.mark.asyncio
async def test_the_decision_precedes_the_plan_and_the_pending_step(monkeypatch, world) -> None:
    use_access(monkeypatch, default="allow", log=world.log)
    world.plan = SignInPlan(["totp"])
    real = world.redis.setex

    def setex(key: str, ttl: int, value: Any) -> Any:
        world.log.append(key.split(":", 1)[0])
        return real(key, ttl, value)

    monkeypatch.setattr(world.redis, "setex", setex)

    await world.login()

    assert world.log == [
        ("access", "u-1", "second"),
        "plan",
        "mfa_pending_profile",
        "mfa_pending",
        "mfa_pending_cred",
    ]


@pytest.mark.asyncio
async def test_the_pending_step_carries_the_profile(monkeypatch, world) -> None:
    use_access(monkeypatch, default="allow")
    world.plan = SignInPlan(["totp"])

    token = (await world.login()).mfa_session_token

    assert world.redis.get(f"mfa_pending_profile:{token}") == "second"
    assert world.redis.ttl(f"mfa_pending_profile:{token}") > world.redis.ttl(f"mfa_pending:{token}")

    token = (await world.login(DEFAULT_HOST)).mfa_session_token

    assert world.redis.exists(f"mfa_pending:{token}")
    assert not world.redis.exists(f"mfa_pending_profile:{token}")


@pytest.mark.asyncio
async def test_a_passkey_only_plan_is_refused_off_the_default_profile(monkeypatch, world) -> None:
    use_access(monkeypatch, default="allow")
    world.plan = SignInPlan(["passkey"])

    with pytest.raises(HostProfileAccessRefusedError) as refused:
        await world.login()

    assert _code(refused.value) == REFUSED
    assert world.records() == [("sign_in_failed", "password", "profile_not_allowed", True)]
    assert world.keys() == set()


@pytest.mark.asyncio
async def test_only_offered_steps_are_listed(monkeypatch, world) -> None:
    use_access(monkeypatch, default="allow")
    world.plan = SignInPlan(["totp", "passkey"])

    assert (await world.login()).mfa_methods == ["totp"]
    assert (await world.login(DEFAULT_HOST)).mfa_methods == ["totp", "passkey"]
    methods = world.plan.methods
    assert auth_routes._second_steps_offered(methods, "default") is methods


# --- the second step ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_second_step_on_another_profile_is_an_unknown_token(
    monkeypatch, second_step
) -> None:
    world = second_step
    access = use_access(monkeypatch, default="allow")
    token = (await world.login(accepted_terms=VERSION)).mfa_session_token
    before = _step_state(world, token)
    asked = len(access.calls)
    with pytest.raises(AuthenticationError) as unknown:
        await world.verify("never-issued")

    for host in (DEFAULT_HOST, THIRD_HOST):
        with pytest.raises(AuthenticationError) as refused:
            await world.verify(token, host)
        assert (*_code(refused.value), refused.value.message) == (
            *_code(unknown.value),
            unknown.value.message,
        )

    assert _step_state(world, token) == before
    assert before[BUDGET] is None and before[f"mfa_pending_terms:{token}"] == VERSION
    assert len(access.calls) == asked
    assert world.sessions() == set()

    response = await world.verify(token)

    assert response.status_code == 200
    assert len(world.sessions()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "method"),
    [(TOTP_CODE, "password_totp"), (RECOVERY_CODE, "password_recovery_code")],
)
@pytest.mark.parametrize("outcome", ["refuse", "unavailable"])
async def test_a_refusal_at_the_second_step_consumes_nothing(
    monkeypatch, second_step, code, method, outcome
) -> None:
    world = second_step
    world.redis.setex(BUDGET, 900, 2)
    access = use_access(monkeypatch, {("u-1", "second"): ["allow", outcome]})
    token = (await world.login(accepted_terms=VERSION)).mfa_session_token
    before = _step_state(world, token)
    assert None not in before.values()
    world.log.clear()

    with pytest.raises((HostProfileAccessRefusedError, HostProfileAccessUnavailableError)) as error:
        await world.verify(token, code=code)

    if outcome == "refuse":
        assert _code(error.value) == REFUSED
        assert world.records() == [("sign_in_failed", method, "profile_not_allowed", True)]
        assert world.sink.rows[0].user_id == "u-1"
    else:
        assert _code(error.value) == UNAVAILABLE
        assert world.records() == []
    assert access.count("u-1", "second") == 2
    assert _step_state(world, token) == before
    assert not list(world.redis.scan_iter("mfa_totp_used:*"))
    world.verify_totp.assert_not_called()
    world.claim.assert_not_awaited()
    assert "database" not in world.log  # the account was not read
    assert world.sessions() == set()

    # The same token and code sign in once the account may use the profile.
    use_access(monkeypatch, default="allow")
    response = await world.verify(token, code=code)

    assert response.status_code == 200
    assert len(world.sessions()) == 1


@pytest.mark.asyncio
async def test_the_second_step_decides_before_the_attempt(monkeypatch, second_step) -> None:
    world = second_step
    use_access(monkeypatch, default="allow", log=world.log)
    token = (await world.login()).mfa_session_token
    for name in ("_require_pending_profile", "_reserve_login_attempt", "_take_pending_fingerprint"):
        real = getattr(auth_routes, name)

        def wrapped(*args: Any, _name: str = name, _real: Any = real, **kw: Any) -> Any:
            world.log.append(_name)
            return _real(*args, **kw)

        monkeypatch.setattr(auth_routes, name, wrapped)
    world.log.clear()

    await world.verify(token)

    assert [entry for entry in world.log if entry != "database"][:4] == [
        "_require_pending_profile",
        ("access", "u-1", "second"),
        "_reserve_login_attempt",
        "_take_pending_fingerprint",
    ]


# --- the grant ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_late_refusal_is_recorded_and_opens_nothing(monkeypatch, world) -> None:
    access = use_access(monkeypatch, {("u-1", "second"): ["allow", "refuse"]})

    with pytest.raises(HostProfileAccessRefusedError):
        await world.login()

    assert access.calls == [("u-1", "second")] * 2
    assert world.records() == [("sign_in_failed", "password", "profile_not_allowed", True)]
    assert world.keys() == set()
    world.sweep.assert_not_called()
    assert world.user.last_login_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "method"),
    [(TOTP_CODE, "password_totp"), (RECOVERY_CODE, "password_recovery_code")],
)
async def test_a_late_refusal_at_the_second_step_opens_nothing(
    monkeypatch, second_step, code, method
) -> None:
    world = second_step
    access = use_access(monkeypatch, {("u-1", "second"): ["allow", "allow", "refuse"]})
    token = (await world.login()).mfa_session_token

    with pytest.raises(HostProfileAccessRefusedError):
        await world.verify(token, code=code)

    assert access.count("u-1", "second") == 3
    assert world.records() == [("sign_in_failed", method, "profile_not_allowed", True)]
    assert world.sessions() == set()
    world.sweep.assert_not_called()
    # The code was claimed and the step spent before the grant was asked for.
    assert not world.redis.exists(f"mfa_pending:{token}")
    if code == TOTP_CODE:
        assert len(list(world.redis.scan_iter("mfa_totp_used:u-1:*"))) == 1
        world.settle.assert_not_awaited()
    else:
        world.settle.assert_awaited_once()
        assert world.settle.await_args.kwargs == {"audit": None}


@pytest.mark.asyncio
async def test_the_late_decision_reads_on_the_callers_session(monkeypatch, world) -> None:
    access = use_access(monkeypatch, default="allow")
    held = object()
    account: dict[str, Any] = {
        "user_id": "u-1",
        "email": "person@example.test",
        "name": None,
        "role": "user",
        "amr": "passkey",
        "host_profile": "second",
    }

    await auth_routes._create_password_session(**account, db=held)
    await auth_routes._create_password_session(**account)

    assert access.calls == [("u-1", "second"), ("u-1", "second")]
    assert access.sessions == [held, None]


@pytest.mark.asyncio
async def test_an_allowed_sign_in_opens_a_session_of_the_profile(monkeypatch, world) -> None:
    access = use_access(monkeypatch, default="allow")
    world.redis.setex(BUDGET, 900, 3)

    response = await world.login()

    assert response.status_code == 200
    assert SESSION_COOKIE_NAME in response.headers["set-cookie"]
    assert access.count("u-1", "second") == 2
    assert world.sweep.call_args.kwargs["host_profile"] == "second"
    assert not world.redis.exists(BUDGET)
    world.workspace.assert_not_awaited()
    world.prepare.assert_awaited_once_with("u-1", host_profile="second")


# --- the terms document ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_default_terms_row_on_another_profile(monkeypatch, world) -> None:
    use_access(monkeypatch, default="allow")
    monkeypatch.setattr(get_settings(), "terms_version", VERSION)
    record = AsyncMock()
    monkeypatch.setattr(
        auth_routes, "TermsService", MagicMock(return_value=MagicMock(record=record))
    )

    await world.login(accepted_terms=VERSION)
    record.assert_not_awaited()

    await world.login(DEFAULT_HOST, accepted_terms=VERSION)
    record.assert_awaited_once()
    assert record.await_args.kwargs["version"] == VERSION


@pytest.mark.asyncio
async def test_a_spent_budget_is_answered_before_the_decision(monkeypatch, world) -> None:
    access = use_access(monkeypatch, default="refuse")
    world.redis.setex(BUDGET, 900, 99)

    with pytest.raises(HTTPException) as locked:
        await world.login()

    assert locked.value.status_code == 429
    assert access.calls == []
