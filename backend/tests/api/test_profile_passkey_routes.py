"""Passkeys belong to the default host profile (#3389).

Every route of the prefix answers like an unknown path on another profile. On
the default one the passkey sign-in decides the account's access while its
rows are locked, and the passkey second step of a password sign-in decides
before the attempt is reserved: a refusal there consumes nothing, and one at
the session write rolls back before it is recorded.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.main import http_exception_handler, memory_cloud_exception_handler
from api.routes import auth as auth_routes
from api.routes import passkeys as pk
from auth.session import SessionManager
from db.base import get_db
from services.password_account_service import credential_fingerprint
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request, record_rows
from tests.auth._host_profiles import SECOND, use_access, use_profiles
from tests.auth._mfa_policy import set_password_login
from utils.exceptions import (
    AuthenticationError,
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    MemoryCloudException,
)

ROUTES = [(method, route.path) for route in pk.router.routes for method in sorted(route.methods)]
KEY_ID = "00000000-0000-0000-0000-000000000001"
TOKEN = "tok-1"
CHALLENGE = "c" * 16
BUDGET = "login_attempts:user:u-1"


# --- the prefix ------------------------------------------------------------------------


@pytest.fixture
def anonymous(monkeypatch) -> SimpleNamespace:
    """The router alone, with a database dependency that must not be reached."""
    app = FastAPI()
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.include_router(pk.router)
    opened: list[str] = []

    async def no_database():
        opened.append("database")
        raise AssertionError("no database session expected")
        yield

    app.dependency_overrides[get_db] = no_database
    use_profiles(monkeypatch, SECOND)

    def client(host: bytes) -> TestClient:
        return TestClient(app, base_url=f"http://{host.decode()}", raise_server_exceptions=False)

    return SimpleNamespace(client=client, opened=opened)


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_passkey_route_is_a_404_on_another_profile(anonymous, method, path) -> None:
    client = anonymous.client(SECOND_HOST)
    unknown = client.request(method, "/auth/no-such-path", json={})

    answer = client.request(method, path.replace("{key_id}", KEY_ID), json={})

    assert answer.status_code == unknown.status_code == 404
    assert answer.json() == unknown.json()
    assert anonymous.opened == []


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_a_body_that_is_not_json_is_malformed_before_the_404(anonymous, method, path) -> None:
    """The body is parsed before the profile is checked (``docs/deployment.md``
    says so). A route without a body model does not read it: 404."""
    answer = anonymous.client(SECOND_HOST).request(
        method,
        path.replace("{key_id}", KEY_ID),
        content=b"{not json",
        headers={"content-type": "application/json"},
    )

    without_body = {
        "/auth/passkeys",
        "/auth/passkeys/proof/options",
        "/auth/passkeys/authenticate/options",
    }
    assert answer.status_code == (404 if path in without_body else 422), path
    assert anonymous.opened == []


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_the_default_profile_reaches_the_routes(anonymous, monkeypatch, method, path) -> None:
    monkeypatch.setattr(pk, "increment_counter", AsyncMock(return_value=1))
    monkeypatch.setattr(
        pk, "get_redis_client", lambda: MagicMock(get=AsyncMock(), setex=AsyncMock())
    )

    answer = anonymous.client(DEFAULT_HOST).request(
        method, path.replace("{key_id}", KEY_ID), json={}
    )

    assert answer.status_code != 404


# --- the sign-in and the second step ------------------------------------------------------


class World(SimpleNamespace):
    """The two session-issuing routes over a fake Redis, with an accepted assertion."""

    def records(self) -> list[tuple[str, str, str | None, bool]]:
        return record_rows(self.sink.rows)

    async def sign_in(self) -> Any:
        return await pk.authenticate_verify(
            pk.SignIn(challenge=CHALLENGE, credential={}),
            profile_request(DEFAULT_HOST, cookies={pk._BROWSER_COOKIE: "binding"}),
            self.response,
            None,
            self.db,
        )

    def pend(self) -> dict[str, str]:
        """The keys a password sign-in leaves for its second step; their values."""
        keys = {
            f"mfa_pending:{TOKEN}": "u-1",
            f"mfa_pending_cred:{TOKEN}": self.fingerprint,
            f"mfa_pending_terms:{TOKEN}": "2026-09",
        }
        for key, value in keys.items():
            self.redis.setex(key, 300, value)
        return keys

    def pending(self) -> dict[str, str]:
        return {key: self.redis.get(key) for key in self.redis.scan_iter(f"mfa_pending*:{TOKEN}")}

    async def options(self, host: bytes = DEFAULT_HOST) -> Any:
        return await pk.second_step_options(
            pk.MfaOptions(mfa_session_token=TOKEN), profile_request(host), self.db
        )

    async def second_step(self, host: bytes = DEFAULT_HOST) -> Any:
        return await pk.second_step_verify(
            pk.MfaPasskeyVerify(mfa_session_token=TOKEN, challenge=CHALLENGE, credential={}),
            profile_request(host),
            self.response,
            None,
            self.db,
        )


@pytest.fixture
def world(monkeypatch, sign_in_sink) -> World:
    redis = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: redis)
    )
    monkeypatch.setattr(auth_routes, "_session_manager", SessionManager(redis_url="redis://f:1"))
    use_profiles(monkeypatch, SECOND)
    set_password_login(monkeypatch, True)

    log: list[Any] = []

    def logged(name: str, result: Any = None) -> AsyncMock:
        async def call(*_args: Any, **_kw: Any) -> Any:
            log.append(name)
            return result

        return AsyncMock(side_effect=call)

    account = SimpleNamespace(
        user_id="u-1",
        email="person@example.test",
        name=None,
        role="user",
        picture=None,
        password_hash="hash",
        mfa_generation=None,
    )
    db = MagicMock(commit=logged("commit"), rollback=logged("rollback"))
    complete = logged("completion", True)
    reserve = MagicMock(wraps=auth_routes._reserve_login_attempt)
    counter = AsyncMock(return_value=1)
    consume = logged("challenge", b"challenge")
    assertion = logged("assertion", (account, None))
    monkeypatch.setattr(pk, "_consume", consume)
    monkeypatch.setattr(pk, "_assertion", assertion)
    monkeypatch.setattr(pk, "increment_counter", counter)
    monkeypatch.setattr(pk, "note_browser_sign_in", AsyncMock())
    monkeypatch.setattr(auth_routes, "_complete_password_sign_in", complete)
    monkeypatch.setattr(auth_routes, "_reserve_login_attempt", reserve)

    record = pk.sign_in_records.record_failure

    async def record_failure(*args: Any, **kw: Any) -> None:
        log.append("record")
        await record(*args, **kw)

    monkeypatch.setattr(pk.sign_in_records, "record_failure", record_failure)
    return World(
        redis=redis,
        log=log,
        db=db,
        complete=complete,
        reserve=reserve,
        counter=counter,
        consume=consume,
        assertion=assertion,
        response=Response(),
        sink=sign_in_sink,
        fingerprint=credential_fingerprint("hash", None),
    )


def _opened_nothing(world: World) -> None:
    assert not list(world.redis.scan_iter("session:*"))
    assert "set-cookie" not in world.response.headers
    world.db.commit.assert_not_awaited()
    world.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_passkey_sign_in_rolls_back_then_records(monkeypatch, world) -> None:
    access = use_access(monkeypatch, default="refuse", log=world.log)

    with pytest.raises(HostProfileAccessRefusedError):
        await world.sign_in()

    assert world.log == [
        "challenge",
        "assertion",
        ("access", "u-1", "default"),
        "rollback",
        "record",
    ]
    assert access.sessions == [world.db]
    assert world.records() == [("sign_in_failed", "passkey", "profile_not_allowed", True)]
    assert world.sink.rows[0].user_id == "u-1"
    _opened_nothing(world)


@pytest.mark.asyncio
async def test_an_unavailable_decision_rolls_back_without_a_record(monkeypatch, world) -> None:
    use_access(monkeypatch, default="unavailable", log=world.log)

    with pytest.raises(HostProfileAccessUnavailableError) as failed:
        await world.sign_in()

    assert (failed.value.error_code, failed.value.status_code) == ("AUTH-304", 503)
    assert world.log[-2:] == [("access", "u-1", "default"), "rollback"]
    assert world.records() == []
    _opened_nothing(world)


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["options", "second_step"])
async def test_the_passkey_second_step_compares_the_profile_first(monkeypatch, world, step) -> None:
    access = use_access(monkeypatch, default="allow")
    world.pend()
    world.redis.setex(f"mfa_pending_profile:{TOKEN}", 360, "second")
    before = world.pending()

    with pytest.raises(AuthenticationError) as refused:
        await getattr(world, step)()

    assert refused.value.message == "Invalid or expired MFA session"
    assert (refused.value.error_code, refused.value.status_code) == ("AUTH-001", 401)
    assert world.pending() == before
    assert access.calls == []
    world.reserve.assert_not_called()
    world.consume.assert_not_awaited()
    assert world.records() == []
    # The options route counts the client address first, and nothing per step.
    keys = [call.args[0] for call in world.counter.await_args_list]
    assert keys == (["webauthn_options:203.0.113.7"] if step == "options" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["refuse", "unavailable"])
async def test_a_refusal_at_the_passkey_second_step_consumes_nothing(
    monkeypatch, world, outcome
) -> None:
    access = use_access(monkeypatch, default=outcome)
    pending = world.pend()

    with pytest.raises((HostProfileAccessRefusedError, HostProfileAccessUnavailableError)) as error:
        await world.second_step()

    if outcome == "refuse":
        assert (error.value.error_code, error.value.status_code) == ("AUTH-315", 403)
        assert world.records() == [
            ("sign_in_failed", "password_passkey", "profile_not_allowed", True)
        ]
        assert world.sink.rows[0].user_id == "u-1"
    else:
        assert (error.value.error_code, error.value.status_code) == ("AUTH-304", 503)
        assert world.records() == []
    assert access.calls == [("u-1", "default")]
    assert access.sessions == [None]
    assert world.pending() == pending
    assert not world.redis.exists(BUDGET)
    world.reserve.assert_not_called()
    world.consume.assert_not_awaited()
    world.assertion.assert_not_awaited()
    world.db.rollback.assert_not_awaited()
    _opened_nothing(world)


@pytest.mark.asyncio
async def test_a_refused_second_step_rolls_back_then_records(monkeypatch, world) -> None:
    access = use_access(monkeypatch, {("u-1", "default"): ["allow", "refuse"]}, log=world.log)
    world.pend()

    with pytest.raises(HostProfileAccessRefusedError):
        await world.second_step()

    assert world.log == [
        ("access", "u-1", "default"),
        "challenge",
        "assertion",
        ("access", "u-1", "default"),
        "rollback",
        "record",
    ]
    assert access.sessions == [None, world.db]
    assert world.records() == [("sign_in_failed", "password_passkey", "profile_not_allowed", True)]
    assert world.sink.rows[0].user_id == "u-1"
    _opened_nothing(world)


@pytest.mark.asyncio
async def test_an_unavailable_grant_at_the_second_step_rolls_back(monkeypatch, world) -> None:
    use_access(monkeypatch, {("u-1", "default"): ["allow", "unavailable"]}, log=world.log)
    world.pend()

    with pytest.raises(HostProfileAccessUnavailableError):
        await world.second_step()

    assert world.log[-2:] == [("access", "u-1", "default"), "rollback"]
    assert world.records() == []
    _opened_nothing(world)
