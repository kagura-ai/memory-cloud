"""Turnstile on the three public forms (#3243).

``POST /auth/login`` (action ``login``), ``POST /auth/password/reset-request``
(``password_reset``) and ``POST /auth/signup/email/request``
(``email_signup``):

- settings unset: the request is handled as before, a ``turnstile_token`` in
  the body is ignored and nothing is called;
- settings set: no token, a rejected one or one solved for another form is
  403 ``AUTH-314`` before the handler's own work, and a valid one lets the
  existing logic run;
- the check sits after the route's own cheap limit, so a limited caller makes
  no siteverify call; sign-in counts no client address, so a flood of refused
  sign-ins never answers 429 and never blocks a later valid token;
- a ``turnstile_token`` that is not a string is never a 422: ignored while
  off, 403 while on;
- the reset and sign-up refusals depend on the token alone, never on the
  address.

``GET /auth/config`` publishes the site key while Turnstile is on.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException
from fastapi.testclient import TestClient

from api.main import app
from api.routes import auth as auth_routes
from api.routes import email_signup as signup_routes
from api.routes import password as password_routes
from auth.password import hash_password
from config.settings import get_settings
from services.email_signup_service import process_signup_request
from services.password_account_service import process_reset_request
from tests.api._sign_in_plan import totp_only_plan
from tests.api.test_password_login_email import FakeRedis
from tests.auth._turnstile import (
    SECRET_KEY,
    SITE_KEY,
    TOKEN,
    Siteverify,
    passing,
    turn_off,
    turn_on,
)
from utils.exceptions import (
    InvalidCredentialsError,
    RateLimitError,
    TurnstileVerificationError,
)

IP = "192.0.2.10"
PASSWORD = "Correct-Horse-1!"


def _request(ip: str = IP) -> SimpleNamespace:
    return SimpleNamespace(
        cookies={}, headers={"user-agent": "pytest"}, client=SimpleNamespace(host=ip)
    )


@pytest.fixture
def off(monkeypatch) -> Siteverify:
    turn_off(monkeypatch)
    return Siteverify().install(monkeypatch)


@pytest.fixture
def on(monkeypatch) -> Siteverify:
    turn_on(monkeypatch)
    return Siteverify().install(monkeypatch)


# JSON values a client may put under ``turnstile_token`` that are no token.
NOT_A_STRING = [5, True, ["t"], {"t": 1}]


def _scheduled(tasks: BackgroundTasks) -> list[tuple[object, dict]]:
    return [(task.func, dict(task.kwargs)) for task in tasks.tasks]


def _assert_refused(error: TurnstileVerificationError) -> None:
    assert error.status_code == 403
    assert error.error_code == "AUTH-314"


# --- POST /auth/login ---------------------------------------------------------------


@pytest.fixture
def redis(monkeypatch) -> FakeRedis:
    manager = MagicMock()
    manager._redis = FakeRedis()
    monkeypatch.setattr(auth_routes, "_session_manager", manager)
    return manager._redis


@pytest.fixture
def resolver(monkeypatch) -> AsyncMock:
    async def _fake_db():
        yield MagicMock()

    monkeypatch.setattr(auth_routes, "get_db", _fake_db)
    monkeypatch.setattr(auth_routes, "_second_factor_plan", totp_only_plan)
    monkeypatch.setattr(auth_routes, "_create_password_session", AsyncMock(return_value="sess-1"))
    monkeypatch.setattr(auth_routes, "_complete_password_sign_in", AsyncMock())
    monkeypatch.setattr(auth_routes, "_record_terms_acceptance", AsyncMock())
    monkeypatch.setattr(auth_routes, "_password_still_current", AsyncMock(return_value=True))
    user = SimpleNamespace(
        id=1,
        user_id="u-email",
        email="person@example.test",
        name="Person",
        role="user",
        password_hash=hash_password(PASSWORD),
        totp_enabled=False,
        totp_secret=None,
    )
    mock = AsyncMock(return_value=user)
    monkeypatch.setattr(auth_routes, "resolve_password_login_user", mock)
    return mock


def _login_body(password: str = PASSWORD, **extra: Any) -> auth_routes.PasswordLoginRequest:
    return auth_routes.PasswordLoginRequest(
        login_id="person@example.test", password=password, **extra
    )


def _no_password_work(monkeypatch) -> None:
    def _boom(*_a, **_k):
        raise AssertionError("no password work before the Turnstile check")

    monkeypatch.setattr(auth_routes, "verify_password", _boom)


class TestLogin:
    async def test_off_signs_in_without_a_token(self, off, redis, resolver) -> None:
        response = await auth_routes.password_login(_login_body(), _request(), return_to=None)

        assert response.status_code == 200
        assert off.forms == []

    async def test_off_ignores_a_token_in_the_body(self, off, redis, resolver) -> None:
        response = await auth_routes.password_login(
            _login_body(turnstile_token="t" * 5000), _request(), return_to=None
        )

        assert response.status_code == 200
        assert off.forms == []

    async def test_off_a_wrong_password_is_the_same_401(self, off, redis, resolver) -> None:
        with pytest.raises(InvalidCredentialsError):
            await auth_routes.password_login(_login_body("wrong"), _request(), return_to=None)

        assert redis.store == {"login_attempts:user:u-email": 1}

    @pytest.mark.parametrize("token", NOT_A_STRING)
    def test_off_a_token_that_is_not_a_string_is_ignored_over_http(
        self, off, redis, resolver, token
    ) -> None:
        resp = TestClient(app).post(
            "/api/v1/auth/login",
            json={"login_id": "person@example.test", "password": "wrong", "turnstile_token": token},
        )

        # The wrong password's answer, as before the field existed: no 422.
        assert resp.status_code == 401

    @pytest.mark.parametrize("token", ["5", "true", '["t"]', '{"t": 1}', '"\\ud800"'])
    def test_on_a_token_that_is_no_usable_string_is_403_over_http(
        self, on, redis, resolver, token
    ) -> None:
        # Raw JSON: the escape "\\ud800" reaches the model as a lone surrogate.
        resp = TestClient(app).post(
            "/api/v1/auth/login",
            content=(
                '{"login_id": "person@example.test", "password": "'
                + PASSWORD
                + '", "turnstile_token": '
                + token
                + "}"
            ),
            headers={"content-type": "application/json"},
        )

        assert resp.status_code == 403
        assert resp.json()["error"] == "AUTH-314"
        assert on.forms == []

    async def test_on_a_flood_of_refusals_is_never_a_429(
        self, on, redis, resolver, monkeypatch
    ) -> None:
        # No per-client-address counter (see ``_login_rate_key``): where a
        # proxy forwards no address, one client's refusals would otherwise
        # lock password sign-in for everybody behind it.
        _no_password_work(monkeypatch)

        answers = []
        for token in ["x", None, "t" * 5000] * 40:
            with pytest.raises(TurnstileVerificationError) as raised:
                await auth_routes.password_login(
                    _login_body(turnstile_token=token), _request(), return_to=None
                )
            answers.append(raised.value.status_code)

        assert answers == [403] * 120
        # Only the well-formed tokens reached siteverify.
        assert len(on.forms) == 40
        # No counter of any kind was written: not the identifier's, no address's.
        assert redis.store == {}

    async def test_on_a_valid_token_signs_in_after_a_flood_of_refusals(
        self, on, redis, resolver
    ) -> None:
        for _ in range(100):
            with pytest.raises(TurnstileVerificationError):
                await auth_routes.password_login(
                    _login_body(turnstile_token="x"), _request(), return_to=None
                )

        # Same client address, and siteverify is back: the next token passes.
        on.answers(passing("login"))
        response = await auth_routes.password_login(
            _login_body(turnstile_token=TOKEN), _request(), return_to=None
        )

        assert response.status_code == 200

    async def test_on_a_siteverify_outage_is_403_and_recovers_at_once(
        self, on, redis, resolver
    ) -> None:
        on.raises(lambda request: httpx.ConnectError("down", request=request))
        for _ in range(60):
            with pytest.raises(TurnstileVerificationError):
                await auth_routes.password_login(
                    _login_body(turnstile_token=TOKEN), _request(), return_to=None
                )

        on.answers(passing("login"))
        response = await auth_routes.password_login(
            _login_body(turnstile_token=TOKEN), _request(), return_to=None
        )

        assert response.status_code == 200
        assert redis.store == {}

    @pytest.mark.parametrize("token", [None, ""])
    async def test_on_without_a_token_is_refused_before_the_password(
        self, on, redis, resolver, monkeypatch, token
    ) -> None:
        _no_password_work(monkeypatch)

        with pytest.raises(TurnstileVerificationError) as raised:
            await auth_routes.password_login(
                _login_body(turnstile_token=token), _request(), return_to=None
            )

        _assert_refused(raised.value)
        assert on.forms == []
        # A refusal is not a password failure: no attempt is counted.
        assert redis.store == {}
        auth_routes._create_password_session.assert_not_awaited()

    async def test_on_a_rejected_token_is_refused(self, on, redis, resolver, monkeypatch) -> None:
        _no_password_work(monkeypatch)

        with pytest.raises(TurnstileVerificationError):
            await auth_routes.password_login(
                _login_body(turnstile_token=TOKEN), _request(), return_to=None
            )

        assert on.forms == [{"secret": SECRET_KEY, "response": TOKEN, "remoteip": IP}]
        assert redis.store == {}

    async def test_on_a_token_for_another_form_is_refused(
        self, on, redis, resolver, monkeypatch
    ) -> None:
        _no_password_work(monkeypatch)
        on.answers(passing("password_reset"))

        with pytest.raises(TurnstileVerificationError):
            await auth_routes.password_login(
                _login_body(turnstile_token=TOKEN), _request(), return_to=None
            )

    async def test_on_same_refusal_for_an_unknown_identifier(
        self, on, redis, resolver, monkeypatch
    ) -> None:
        _no_password_work(monkeypatch)
        resolver.return_value = None

        with pytest.raises(TurnstileVerificationError):
            await auth_routes.password_login(_login_body(), _request(), return_to=None)

    async def test_on_with_a_valid_token_signs_in(self, on, redis, resolver) -> None:
        on.answers(passing("login"))

        response = await auth_routes.password_login(
            _login_body(turnstile_token=TOKEN), _request(), return_to=None
        )

        assert response.status_code == 200
        assert on.forms == [{"secret": SECRET_KEY, "response": TOKEN, "remoteip": IP}]
        auth_routes._create_password_session.assert_awaited_once()

    async def test_on_with_a_valid_token_a_wrong_password_is_still_401(
        self, on, redis, resolver
    ) -> None:
        on.answers(passing("login"))

        with pytest.raises(InvalidCredentialsError):
            await auth_routes.password_login(
                _login_body("wrong", turnstile_token=TOKEN), _request(), return_to=None
            )

        assert redis.store["login_attempts:user:u-email"] == 1

    async def test_on_a_locked_identifier_is_429_without_a_siteverify_call(
        self, on, redis, resolver
    ) -> None:
        on.answers(passing("login"))
        redis.store["login_attempts:user:u-email"] = auth_routes._MAX_LOGIN_ATTEMPTS

        with pytest.raises(HTTPException) as raised:
            await auth_routes.password_login(
                _login_body(turnstile_token=TOKEN), _request(), return_to=None
            )

        assert raised.value.status_code == 429
        assert on.forms == []

    def test_on_the_refusal_over_http(self, on, redis, resolver) -> None:
        resp = TestClient(app).post(
            "/api/v1/auth/login",
            json={"login_id": "person@example.test", "password": PASSWORD},
        )

        assert resp.status_code == 403
        body = resp.json()
        assert body["error"] == "AUTH-314"
        assert SECRET_KEY not in resp.text


# --- POST /auth/password/reset-request ----------------------------------------------


@pytest.fixture
def reset_counters(monkeypatch) -> dict[str, int]:
    store: dict[str, int] = {}

    async def _incr(key: str, ttl: int | None = None) -> int:
        store[key] = store.get(key, 0) + 1
        return store[key]

    monkeypatch.setattr(password_routes, "increment_counter", _incr)
    return store


async def _ask_reset(email: str = "somebody@example.test", **extra: Any):
    tasks = BackgroundTasks()
    answer = await password_routes.request_password_reset(
        password_routes.PasswordResetRequestBody(email=email, **extra), _request(), tasks
    )
    return answer, _scheduled(tasks)


class TestPasswordResetRequest:
    async def test_off_schedules_the_same_task_as_before(self, off, reset_counters) -> None:
        answer, tasks = await _ask_reset(" Somebody@Example.test ")

        assert answer.model_dump() == password_routes.PasswordEmailAcceptedResponse().model_dump()
        assert tasks == [
            (
                process_reset_request,
                {"email": "somebody@example.test", "ip_address": IP, "user_agent": "pytest"},
            )
        ]
        assert off.forms == []

    async def test_off_ignores_a_token_in_the_body(self, off, reset_counters) -> None:
        _answer, tasks = await _ask_reset(turnstile_token=TOKEN)

        assert len(tasks) == 1
        assert off.forms == []

    @pytest.mark.parametrize("token", NOT_A_STRING)
    async def test_a_token_that_is_not_a_string_is_never_a_422(
        self, monkeypatch, reset_counters, token
    ) -> None:
        turn_off(monkeypatch)
        _answer, tasks = await _ask_reset(turnstile_token=token)
        assert len(tasks) == 1

        turn_on(monkeypatch)
        siteverify = Siteverify().install(monkeypatch)
        with pytest.raises(TurnstileVerificationError):
            await _ask_reset(turnstile_token=token)
        assert siteverify.forms == []

    @pytest.mark.parametrize("email", ["somebody@example.test", "nobody@example.test"])
    async def test_on_without_a_token_is_refused_for_every_address(
        self, on, reset_counters, email
    ) -> None:
        tasks = BackgroundTasks()

        with pytest.raises(TurnstileVerificationError) as raised:
            await password_routes.request_password_reset(
                password_routes.PasswordResetRequestBody(email=email), _request(), tasks
            )

        _assert_refused(raised.value)
        assert tasks.tasks == []
        assert on.forms == []
        # Only the per-client counter moved: nobody's per-address budget is used.
        assert list(reset_counters) == [f"pw_reset_ip:{IP}"]

    async def test_on_a_rejected_token_is_refused(self, on, reset_counters) -> None:
        with pytest.raises(TurnstileVerificationError):
            await _ask_reset(turnstile_token=TOKEN)

        assert on.forms == [{"secret": SECRET_KEY, "response": TOKEN, "remoteip": IP}]

    async def test_on_a_token_for_another_form_is_refused(self, on, reset_counters) -> None:
        on.answers(passing("login"))

        with pytest.raises(TurnstileVerificationError):
            await _ask_reset(turnstile_token=TOKEN)

    async def test_on_with_a_valid_token_schedules_the_task(self, on, reset_counters) -> None:
        on.answers(passing("password_reset"))

        answer, tasks = await _ask_reset(turnstile_token=TOKEN)

        assert answer.model_dump() == password_routes.PasswordEmailAcceptedResponse().model_dump()
        assert tasks == [
            (
                process_reset_request,
                {"email": "somebody@example.test", "ip_address": IP, "user_agent": "pytest"},
            )
        ]

    async def test_on_a_limited_client_is_429_without_a_siteverify_call(
        self, on, reset_counters
    ) -> None:
        on.answers(passing("password_reset"))
        reset_counters[f"pw_reset_ip:{IP}"] = password_routes._RESET_REQUESTS_PER_IP

        with pytest.raises(RateLimitError):
            await _ask_reset(turnstile_token=TOKEN)

        assert on.forms == []

    def test_on_the_refusal_over_http(self, on, reset_counters) -> None:
        resp = TestClient(app).post(
            "/api/v1/auth/password/reset-request", json={"email": "somebody@example.test"}
        )

        assert resp.status_code == 403
        assert resp.json()["error"] == "AUTH-314"


# --- POST /auth/signup/email/request ------------------------------------------------


@pytest.fixture
def signup_counters(monkeypatch) -> dict[str, int]:
    monkeypatch.setattr(get_settings(), "enable_email_signup", True)
    store: dict[str, int] = {}

    async def _incr(key: str, ttl: int | None = None) -> int:
        store[key] = store.get(key, 0) + 1
        return store[key]

    monkeypatch.setattr(signup_routes, "increment_counter", _incr)
    return store


async def _ask_signup(email: str = "new@example.test", **extra: Any):
    tasks = BackgroundTasks()
    answer = await signup_routes.request_email_signup(
        signup_routes.EmailSignupRequestBody(
            email=email, locale="ja", timezone="Asia/Tokyo", **extra
        ),
        _request(),
        tasks,
    )
    return answer, _scheduled(tasks)


_SIGNUP_TASK = (
    process_signup_request,
    {
        "email": "new@example.test",
        "beta_invite_token_hash": None,
        "locale": "ja",
        "timezone": "Asia/Tokyo",
    },
)


class TestEmailSignupRequest:
    async def test_off_schedules_the_same_task_as_before(self, off, signup_counters) -> None:
        answer, tasks = await _ask_signup()

        assert answer.model_dump() == signup_routes.EmailSignupAcceptedResponse().model_dump()
        assert tasks == [_SIGNUP_TASK]
        assert off.forms == []

    @pytest.mark.parametrize("token", NOT_A_STRING)
    async def test_a_token_that_is_not_a_string_is_never_a_422(
        self, monkeypatch, signup_counters, token
    ) -> None:
        turn_off(monkeypatch)
        _answer, tasks = await _ask_signup(turnstile_token=token)
        assert len(tasks) == 1

        turn_on(monkeypatch)
        siteverify = Siteverify().install(monkeypatch)
        with pytest.raises(TurnstileVerificationError):
            await _ask_signup(turnstile_token=token)
        assert siteverify.forms == []

    async def test_off_ignores_a_token_in_the_body(self, off, signup_counters) -> None:
        _answer, tasks = await _ask_signup(turnstile_token=TOKEN)

        assert tasks == [_SIGNUP_TASK]
        assert off.forms == []

    @pytest.mark.parametrize("email", ["new@example.test", "taken@example.test"])
    async def test_on_without_a_token_is_refused_for_every_address(
        self, on, signup_counters, email
    ) -> None:
        tasks = BackgroundTasks()

        with pytest.raises(TurnstileVerificationError) as raised:
            await signup_routes.request_email_signup(
                signup_routes.EmailSignupRequestBody(email=email), _request(), tasks
            )

        _assert_refused(raised.value)
        assert tasks.tasks == []
        assert on.forms == []
        assert list(signup_counters) == [f"email_signup_ip:{IP}"]

    async def test_on_a_rejected_token_is_refused(self, on, signup_counters) -> None:
        with pytest.raises(TurnstileVerificationError):
            await _ask_signup(turnstile_token=TOKEN)

        assert on.forms == [{"secret": SECRET_KEY, "response": TOKEN, "remoteip": IP}]

    async def test_on_a_token_for_another_form_is_refused(self, on, signup_counters) -> None:
        on.answers(passing("login"))

        with pytest.raises(TurnstileVerificationError):
            await _ask_signup(turnstile_token=TOKEN)

    async def test_on_with_a_valid_token_schedules_the_task(self, on, signup_counters) -> None:
        on.answers(passing("email_signup"))

        answer, tasks = await _ask_signup(turnstile_token=TOKEN)

        assert answer.model_dump() == signup_routes.EmailSignupAcceptedResponse().model_dump()
        assert tasks == [_SIGNUP_TASK]

    async def test_on_a_limited_client_is_429_without_a_siteverify_call(
        self, on, signup_counters
    ) -> None:
        on.answers(passing("email_signup"))
        signup_counters[f"email_signup_ip:{IP}"] = signup_routes._REQUESTS_PER_IP

        with pytest.raises(RateLimitError):
            await _ask_signup(turnstile_token=TOKEN)

        assert on.forms == []

    def test_on_the_refusal_over_http(self, on, signup_counters) -> None:
        resp = TestClient(app).post(
            "/api/v1/auth/signup/email/request", json={"email": "new@example.test"}
        )

        assert resp.status_code == 403
        assert resp.json()["error"] == "AUTH-314"

    def test_on_the_kill_switch_still_answers_404_first(self, on, monkeypatch) -> None:
        monkeypatch.setattr(get_settings(), "enable_email_signup", False)

        resp = TestClient(app).post(
            "/api/v1/auth/signup/email/request", json={"email": "new@example.test"}
        )

        assert resp.status_code == 404
        assert on.forms == []


# --- GET /auth/config ---------------------------------------------------------------


class TestAuthConfig:
    async def test_off_publishes_no_site_key(self, off) -> None:
        config = await auth_routes.get_auth_config(object())

        assert config.turnstile_site_key is None

    async def test_on_publishes_the_site_key_and_never_the_secret(self, on) -> None:
        config = await auth_routes.get_auth_config(object())

        assert config.turnstile_site_key == SITE_KEY
        assert SECRET_KEY not in config.model_dump_json()

    def test_over_http(self, on) -> None:
        resp = TestClient(app).get("/api/v1/auth/config")

        assert resp.status_code == 200
        assert resp.json()["turnstile_site_key"] == SITE_KEY
        assert SECRET_KEY not in resp.text
