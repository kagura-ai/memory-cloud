"""What the sign-in routes answer, record and send to Redis with no host profile (#3389).

With ``HOST_PROFILES`` empty the host profile access decision must change
nothing. ``EXPECTED`` holds, per case, what a route did before the decision
was wired into it: its answer (or what it raised), whether it set the session
cookie, the sign-in records it wrote and the commands of the session store's
Redis client, in order. The literals were taken before that change and are not
edited to follow it. The paths that run SQL are pinned in
``tests/integration/test_sign_in_route_pins_db.py``.

Every case also runs with the read of the access rows made to fail and
asserts that it was never entered.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, Response
from fastapi.testclient import TestClient

from api.main import app
from api.routes import auth as auth_routes
from api.routes import me_account, me_oauth
from api.routes import passkeys as pk
from auth import oauth_browser
from auth.session import SESSION_COOKIE_NAME, SessionManager
from config.settings import get_settings
from tests.api._profile_requests import (
    DEFAULT_HOST,
    SECOND_HOST,
    call_route,
    in_index_order,
    profile_request,
    raised,
    record_rows,
)
from tests.api.test_session_mfa_gate import RecordingRedis
from tests.auth._host_profiles import no_access_read
from tests.auth._mfa_policy import set_password_login, set_policy, set_providers
from tests.oauth_browser_helpers import BOUND_NONCE, bind_browser
from utils.exceptions import MemoryCloudException

VERSION = "2026-09"
TTL = 3600
_RANDOM = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])")
_DIGEST = re.compile(r"\b[0-9a-f]{64}\b")

ONE = {"sub": "u-one", "user_id": "u-one", "email": "one@example.test", "role": "user"}
TWO = {"sub": "u-two", "user_id": "u-two", "email": "two@example.test", "role": "user"}


class PinRedis(RecordingRedis):
    """Records the lifetime and the value of each ``SETEX`` as well."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[tuple[str, int, str]] = []

    def setex(self, key: str, ttl: int, value: str) -> Any:
        self.commands.append(("setex", key))
        self.writes.append((key, ttl, value))
        return self.fake.setex(key, ttl, value)


class Seen(NamedTuple):
    """What one case did.

    ``answer`` is the status and the ``Location``, a body, or what was raised.
    ``records`` holds the action, the method, the reason and whether the row
    names an account. ``commands`` holds ``(command, key)``, or
    ``(key, lifetime, value)`` per ``SETEX`` for a start.
    """

    answer: Any
    session_cookie: bool
    records: list[tuple[str, str, str | None, bool]]
    commands: list[tuple[Any, ...]]


class World(NamedTuple):
    mp: Any
    redis: PinRedis
    manager: SessionManager
    sink: Any


def _named(value: str) -> str:
    return _DIGEST.sub("<digest>", _RANDOM.sub("<random>", value))


async def _drive(world: World, call: Awaitable[Any], *, writes: bool = False) -> Seen:
    """Run one route call and collect what it did, from here on."""
    world.redis.commands.clear()
    world.redis.writes.clear()
    before = len(world.sink.rows)
    cookie = False
    try:
        response = await call
    except (HTTPException, MemoryCloudException) as exc:
        answer: Any = raised(exc)
    else:
        if isinstance(response, Response):
            answer = (response.status_code, response.headers.get("location"))
            cookie = f"{SESSION_COOKIE_NAME}=" in response.headers.get("set-cookie", "")
        elif isinstance(response, dict):
            answer = response
        else:
            answer = (type(response).__name__, sorted(type(response).model_fields))
    records = record_rows(world.sink.rows[before:])
    if writes:
        seen = [(_named(key), ttl, _named(value)) for key, ttl, value in world.redis.writes]
    else:
        seen = [(command, _named(key)) for command, key in world.redis.commands]
    return Seen(answer, cookie, records, seen)


def _world(mp: Any, sink: Any) -> World:
    # Failures are coalesced per window: each case starts without one.
    sink.rows.clear()
    sink.redis.clear()
    redis = PinRedis()
    mp.setattr(SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: redis))
    manager = SessionManager(redis_url="redis://fake:6379", session_ttl=TTL)
    mp.setattr(auth_routes, "_session_manager", manager)
    set_policy(mp, "off")
    set_password_login(mp, True)
    set_providers(mp, "google", "github")
    mp.setattr(get_settings(), "terms_version", "")
    google = MagicMock()
    google.get_authorization_url_web.return_value = "https://idp.example.test/auth"
    google.get_user_info_web.return_value = {
        "sub": "108",
        "email": "n@example.test",
        "email_verified": True,
    }
    mp.setattr(auth_routes, "_oauth2_manager", google)
    mp.setenv("GOOGLE_REDIRECT_URI", "http://localhost:8080/cb")
    mp.setenv("GITHUB_REDIRECT_URI", "http://localhost:8080/gh")
    mp.setattr(auth_routes, "_github_exchange_code", AsyncMock(return_value="at"))
    mp.setattr(
        auth_routes,
        "_github_get_user_info",
        AsyncMock(
            return_value={
                "sub": "583231",
                "email": "n@example.test",
                "email_verified": True,
                "login": "octo",
            }
        ),
    )
    return World(mp, redis, manager, sink)


Case = Callable[[World], Awaitable[Seen]]


# --- the starts -----------------------------------------------------------------------

_START_VARIANTS: dict[str, dict[str, Any]] = {
    "plain": {},
    "return_to": {"return_to": "http://localhost:3000/device?c=1"},
    "add_account": {"add_account": True},
    "accepted_terms": {"accepted_terms": VERSION},
}


def _login_start(provider: str, variant: str) -> Case:
    async def case(world: World) -> Seen:
        cookies = {}
        if variant == "add_account":
            cookies = {SESSION_COOKIE_NAME: "sess-1"}
        if variant == "accepted_terms":
            world.mp.setattr(get_settings(), "terms_version", VERSION)
        route = auth_routes.google_login if provider == "google" else auth_routes.github_login
        call = call_route(
            route,
            request=profile_request(DEFAULT_HOST, cookies=cookies, method="GET"),
            response=Response(),
            **_START_VARIANTS[variant],
        )
        seen = await _drive(world, call, writes=True)
        if isinstance(seen.answer, tuple) and isinstance(seen.answer[1], str):
            # GitHub's address carries the state; the target host is the pin.
            seen = seen._replace(answer=(seen.answer[0], seen.answer[1].split("?", 1)[0]))
        return seen

    return case


async def _refresh_start(world: World) -> Seen:
    row = MagicMock()
    row.scalar_one_or_none.return_value = SimpleNamespace(
        auth_method="oauth", auth_provider="google"
    )
    world.mp.setattr(me_oauth, "increment_counter", AsyncMock(return_value=1))
    call = call_route(
        me_oauth.refresh_oauth,
        payload=me_oauth.RefreshOAuthRequest(),
        request=profile_request(DEFAULT_HOST),
        user=dict(ONE),
        db=MagicMock(execute=AsyncMock(return_value=row)),
    )
    return await _drive(world, call, writes=True)


async def _link_start(world: World) -> Seen:
    world.mp.setattr(me_account, "_owner", AsyncMock(return_value=SimpleNamespace(**ONE)))
    world.mp.setattr(me_account, "_prove", AsyncMock())
    call = call_route(
        me_account.link_provider,
        body=me_account.LinkProviderRequest(provider="github"),
        request=profile_request(DEFAULT_HOST, cookies={SESSION_COOKIE_NAME: "sess-1"}),
        user=dict(ONE),
        db=MagicMock(),
    )
    return await _drive(world, call, writes=True)


# --- the callbacks --------------------------------------------------------------------


def _callback(provider: str, **query: Any) -> Case:
    async def case(world: World) -> Seen:
        return await _drive(world, _call_callback(provider, {}, **query))

    return case


def _call_callback(provider: str, cookies: dict[str, str], **query: Any) -> Awaitable[Any]:
    route = auth_routes.google_callback if provider == "google" else auth_routes.github_callback
    values = {"code": "c", "state": "st1", "error": None, "error_description": None, **query}
    return call_route(
        route, request=profile_request(DEFAULT_HOST, cookies=cookies, method="GET"), **values
    )


def _add_account_callback(provider: str) -> Case:
    """The intent names a session this browser does not hold."""

    async def case(world: World) -> Seen:
        redis = world.redis
        redis.fake.setex("oauth2_state:st1", 300, "pending")
        redis.fake.setex("oauth2_add_to_session:st1", 300, "another-session")
        bind_browser(redis.fake, "st1")
        world.mp.setattr(auth_routes, "check_signup_access", AsyncMock(return_value=None))
        ensure_user = AsyncMock(return_value=MagicMock(value="user"))
        world.mp.setattr(
            auth_routes, "get_role_manager", lambda: SimpleNamespace(ensure_user=ensure_user)
        )
        owner = auth_routes.SessionOwner("u-one", "one@example.test")
        world.mp.setattr(auth_routes, "_session_owner", AsyncMock(return_value=owner))
        cookies = {SESSION_COOKIE_NAME: "sess-1", oauth_browser.cookie_name(): BOUND_NONCE}
        seen = await _drive(world, _call_callback(provider, cookies))
        ensure_user.assert_awaited_once()
        return seen

    return case


# --- the account switch ---------------------------------------------------------------


def _switch(target: str, *, cookie: bool = True) -> Case:
    async def case(world: World) -> Seen:
        sid = world.manager.create_session(ONE, amr="oauth")
        assert world.manager.add_account(sid, TWO, amr="pwd")
        call = call_route(
            auth_routes.switch_active_account,
            body=auth_routes.AccountSwitchRequest(user_id=target),
            request=profile_request(
                DEFAULT_HOST, cookies={SESSION_COOKIE_NAME: sid} if cookie else {}
            ),
            user=dict(TWO),
        )
        seen = await _drive(world, call)
        active = json.loads(world.redis.fake.get(f"session:{sid}"))["active"]
        renewed = world.redis.fake.ttl(f"session:{sid}") > TTL - 60
        assert renewed
        named = [(command, key.replace(sid, "<sid>")) for command, key in world.redis.commands]
        return seen._replace(answer=(seen.answer, active), commands=in_index_order(named))

    return case


# --- a pending second step nobody issued ------------------------------------------------


async def _unknown_step_totp(world: World) -> Seen:
    body = auth_routes.MfaVerifyRequest(mfa_session_token="tok-1", totp_code="123456")
    return await _drive(
        world,
        call_route(auth_routes.mfa_verify, body=body, request=profile_request(DEFAULT_HOST)),
    )


async def _unknown_step_options(world: World) -> Seen:
    world.mp.setattr(pk, "increment_counter", AsyncMock(return_value=1))
    return await _drive(
        world,
        call_route(
            pk.second_step_options,
            body=pk.MfaOptions(mfa_session_token="tok-1"),
            request=profile_request(DEFAULT_HOST),
            db=MagicMock(),
        ),
    )


async def _unknown_step_passkey(world: World) -> Seen:
    body = pk.MfaPasskeyVerify(mfa_session_token="tok-1", challenge="c" * 16, credential={})
    return await _drive(
        world,
        call_route(
            pk.second_step_verify,
            body=body,
            request=profile_request(DEFAULT_HOST),
            response=Response(),
            db=MagicMock(),
        ),
    )


# --- the passkey routes, through the application ------------------------------------------


def _passkey_routes(host: bytes) -> Case:
    async def case(world: World) -> Seen:
        redis = SimpleNamespace(get=AsyncMock(return_value=None), setex=AsyncMock())
        world.mp.setattr(pk, "increment_counter", AsyncMock(return_value=1))
        world.mp.setattr(pk, "get_redis_client", lambda: redis)
        client = TestClient(app, base_url=f"http://{host.decode()}", raise_server_exceptions=False)
        key_id = "00000000-0000-0000-0000-000000000001"
        statuses = {
            f"{method} {route.path.removeprefix('/auth/passkeys') or '/'}": client.request(
                method, f"/api/v1{route.path.replace('{key_id}', key_id)}", json={}
            ).status_code
            for route in pk.router.routes
            for method in sorted(route.methods)
        }
        return Seen(statuses, False, [], [])

    return case


# --- the auth config answer ---------------------------------------------------------------


def _auth_config(*providers: str) -> Case:
    async def case(world: World) -> Seen:
        set_providers(world.mp, *providers)
        world.redis.commands.clear()
        body = await call_route(auth_routes.get_auth_config, request=profile_request(DEFAULT_HOST))
        return Seen(body.model_dump(), False, [], list(world.redis.commands))

    return case


CASES: dict[str, Case] = {
    **{
        f"start {provider} {variant}": _login_start(provider, variant)
        for provider in ("google", "github")
        for variant in _START_VARIANTS
    },
    "start refresh": _refresh_start,
    "start link": _link_start,
    **{
        f"callback {provider} {name}": _callback(provider, **query)
        for provider in ("google", "github")
        for name, query in {
            "unknown state": {},
            "no code": {"code": None},
            "cancelled": {"code": None, "error": "access_denied"},
        }.items()
    },
    "callback google add account": _add_account_callback("google"),
    "callback github add account": _add_account_callback("github"),
    "switch member": _switch("u-one"),
    "switch non-member": _switch("u-three"),
    "switch no cookie": _switch("u-one", cookie=False),
    "unknown step totp": _unknown_step_totp,
    "unknown step passkey options": _unknown_step_options,
    "unknown step passkey verify": _unknown_step_passkey,
    "passkey routes default host": _passkey_routes(DEFAULT_HOST),
    "passkey routes other host": _passkey_routes(SECOND_HOST),
    "config both": _auth_config("google", "github"),
    "config google": _auth_config("google"),
    "config github": _auth_config("github"),
    "config none": _auth_config(),
}

EXPECTED: dict[str, Seen] = {
    "start google plain": Seen(
        answer=("LoginResponse", ["authorization_url", "state"]),
        session_cookie=False,
        records=[],
        commands=[
            ("oauth2_state:<random>", 300, "pending"),
            ("oauth_browser:<digest>", 1200, "1"),
            ("oauth2_flow:<random>", 300, "<digest>"),
        ],
    ),
    "start google return_to": Seen(
        answer=(303, "https://idp.example.test/auth"),
        session_cookie=False,
        records=[],
        commands=[
            ("oauth2_state:<random>", 300, "pending"),
            ("oauth2_return_to:<random>", 300, "http://localhost:3000/device?c=1"),
            ("oauth_browser:<digest>", 1200, "1"),
            ("oauth2_flow:<random>", 300, "<digest>"),
        ],
    ),
    "start google add_account": Seen(
        answer=("LoginResponse", ["authorization_url", "state"]),
        session_cookie=False,
        records=[],
        commands=[
            ("oauth2_state:<random>", 300, "pending"),
            ("oauth2_add_to_session:<random>", 300, "sess-1"),
            ("oauth_browser:<digest>", 1200, "1"),
            ("oauth2_flow:<random>", 300, "<digest>"),
        ],
    ),
    "start google accepted_terms": Seen(
        answer=("LoginResponse", ["authorization_url", "state"]),
        session_cookie=False,
        records=[],
        commands=[
            ("oauth2_state:<random>", 300, "pending"),
            ("oauth2_accepted_terms:<random>", 300, "2026-09"),
            ("oauth_browser:<digest>", 1200, "1"),
            ("oauth2_flow:<random>", 300, "<digest>"),
        ],
    ),
    "start github plain": Seen(
        answer=("LoginResponse", ["authorization_url", "state"]),
        session_cookie=False,
        records=[],
        commands=[
            ("oauth2_state:<random>", 300, "pending"),
            ("oauth_browser:<digest>", 1200, "1"),
            ("oauth2_flow:<random>", 300, "<digest>"),
        ],
    ),
    "start github return_to": Seen(
        answer=(303, "https://github.com/login/oauth/authorize"),
        session_cookie=False,
        records=[],
        commands=[
            ("oauth2_state:<random>", 300, "pending"),
            ("oauth2_return_to:<random>", 300, "http://localhost:3000/device?c=1"),
            ("oauth_browser:<digest>", 1200, "1"),
            ("oauth2_flow:<random>", 300, "<digest>"),
        ],
    ),
    "start github add_account": Seen(
        answer=("LoginResponse", ["authorization_url", "state"]),
        session_cookie=False,
        records=[],
        commands=[
            ("oauth2_state:<random>", 300, "pending"),
            ("oauth2_add_to_session:<random>", 300, "sess-1"),
            ("oauth_browser:<digest>", 1200, "1"),
            ("oauth2_flow:<random>", 300, "<digest>"),
        ],
    ),
    "start github accepted_terms": Seen(
        answer=("LoginResponse", ["authorization_url", "state"]),
        session_cookie=False,
        records=[],
        commands=[
            ("oauth2_state:<random>", 300, "pending"),
            ("oauth2_accepted_terms:<random>", 300, "2026-09"),
            ("oauth_browser:<digest>", 1200, "1"),
            ("oauth2_flow:<random>", 300, "<digest>"),
        ],
    ),
    "start refresh": Seen(
        answer=("RefreshOAuthResponse", ["authorization_url", "state"]),
        session_cookie=False,
        records=[],
        commands=[
            ("oauth2_state:<random>", 300, "pending"),
            ("oauth2_state_intent:<random>", 300, "refresh"),
            ("oauth2_state_user:<random>", 300, "u-one"),
            ("oauth2_return_to:<random>", 300, "/profile?refreshed=1"),
        ],
    ),
    "start link": Seen(
        answer=("LinkProviderResponse", ["authorization_url", "state"]),
        session_cookie=False,
        records=[],
        commands=[
            ("oauth2_state:<random>", 300, "pending"),
            ("oauth2_state_intent:<random>", 300, "link"),
            ("oauth2_state_user:<random>", 300, "u-one"),
            ("oauth2_state_session:<random>", 300, "sess-1"),
            ("oauth2_return_to:<random>", 300, "/profile?linked=1"),
        ],
    ),
    "callback google unknown state": Seen(
        answer=(303, "http://localhost:3000/login?error=oauth_expired&provider=google"),
        session_cookie=False,
        records=[("sign_in_failed", "google", "oauth_expired", False)],
        commands=[("get", "oauth2_state:st1")],
    ),
    "callback google no code": Seen(
        answer=(303, "http://localhost:3000/login?error=oauth_failed&provider=google"),
        session_cookie=False,
        records=[("sign_in_failed", "google", "oauth_failed", False)],
        commands=[],
    ),
    "callback google cancelled": Seen(
        answer=(
            303,
            "http://localhost:3000/login?cancelled=1&provider=google&reason=access_denied",
        ),
        session_cookie=False,
        records=[("sign_in_failed", "google", "cancelled", False)],
        commands=[],
    ),
    "callback github unknown state": Seen(
        answer=(303, "http://localhost:3000/login?error=oauth_expired&provider=github"),
        session_cookie=False,
        records=[("sign_in_failed", "github", "oauth_expired", False)],
        commands=[("get", "oauth2_state:st1")],
    ),
    "callback github no code": Seen(
        answer=(303, "http://localhost:3000/login?error=oauth_failed&provider=github"),
        session_cookie=False,
        records=[("sign_in_failed", "github", "oauth_failed", False)],
        commands=[],
    ),
    "callback github cancelled": Seen(
        answer=(
            303,
            "http://localhost:3000/login?cancelled=1&provider=github&reason=access_denied",
        ),
        session_cookie=False,
        records=[("sign_in_failed", "github", "cancelled", False)],
        commands=[],
    ),
    "callback google add account": Seen(
        answer=(303, "http://localhost:3000/login?error=oauth_failed&provider=google"),
        session_cookie=False,
        records=[("sign_in_failed", "google", "oauth_failed", False)],
        commands=[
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
        ],
    ),
    "callback github add account": Seen(
        answer=(303, "http://localhost:3000/login?error=oauth_failed&provider=github"),
        session_cookie=False,
        records=[("sign_in_failed", "github", "oauth_failed", False)],
        commands=[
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
        ],
    ),
    "switch member": Seen(
        answer=({"success": True, "active_user_id": "u-one"}, "u-one"),
        session_cookie=False,
        records=[],
        commands=[
            ("get", "session:<sid>"),
            ("set", "session:<sid>"),
            ("sadd", "user_sessions:u-one"),
            ("expire", "user_sessions:u-one"),
            ("sadd", "user_sessions:u-two"),
            ("expire", "user_sessions:u-two"),
        ],
    ),
    "switch non-member": Seen(
        answer=(("HTTPException", 404, "Account not found in this session"), "u-two"),
        session_cookie=False,
        records=[],
        commands=[("get", "session:<sid>")],
    ),
    "switch no cookie": Seen(
        answer=(("HTTPException", 401, "Not authenticated"), "u-two"),
        session_cookie=False,
        records=[],
        commands=[],
    ),
    "unknown step totp": Seen(
        answer=("AuthenticationError", 401, "AUTH-001", "Invalid or expired MFA session"),
        session_cookie=False,
        records=[],
        commands=[("get", "mfa_pending:tok-1")],
    ),
    "unknown step passkey options": Seen(
        answer=("AuthenticationError", 401, "AUTH-001", "Invalid or expired MFA session"),
        session_cookie=False,
        records=[],
        commands=[("get", "mfa_pending:tok-1")],
    ),
    "unknown step passkey verify": Seen(
        answer=("AuthenticationError", 401, "AUTH-001", "Invalid or expired MFA session"),
        session_cookie=False,
        records=[],
        commands=[("get", "mfa_pending:tok-1")],
    ),
    "passkey routes default host": Seen(
        answer={
            "GET /": 401,
            "POST /proof/options": 401,
            "POST /register/options": 401,
            "POST /register/verify": 401,
            "POST /authenticate/options": 200,
            "POST /authenticate/verify": 422,
            "POST /mfa/options": 422,
            "POST /mfa/verify": 422,
            "PATCH /{key_id}": 401,
            "DELETE /{key_id}": 401,
        },
        session_cookie=False,
        records=[],
        commands=[],
    ),
    "passkey routes other host": Seen(
        answer={
            "GET /": 401,
            "POST /proof/options": 401,
            "POST /register/options": 401,
            "POST /register/verify": 401,
            "POST /authenticate/options": 200,
            "POST /authenticate/verify": 422,
            "POST /mfa/options": 422,
            "POST /mfa/verify": 422,
            "PATCH /{key_id}": 401,
            "DELETE /{key_id}": 401,
        },
        session_cookie=False,
        records=[],
        commands=[],
    ),
    "config both": Seen(
        answer={
            "password_login_enabled": True,
            "google_oauth_enabled": True,
            "github_oauth_enabled": True,
            "turnstile_site_key": None,
        },
        session_cookie=False,
        records=[],
        commands=[],
    ),
    "config google": Seen(
        answer={
            "password_login_enabled": True,
            "google_oauth_enabled": True,
            "github_oauth_enabled": False,
            "turnstile_site_key": None,
        },
        session_cookie=False,
        records=[],
        commands=[],
    ),
    "config github": Seen(
        answer={
            "password_login_enabled": True,
            "google_oauth_enabled": False,
            "github_oauth_enabled": True,
            "turnstile_site_key": None,
        },
        session_cookie=False,
        records=[],
        commands=[],
    ),
    "config none": Seen(
        answer={
            "password_login_enabled": True,
            "google_oauth_enabled": False,
            "github_oauth_enabled": False,
            "turnstile_site_key": None,
        },
        session_cookie=False,
        records=[],
        commands=[],
    ),
}


@pytest.fixture(autouse=True)
def _never_entered(monkeypatch):
    """No case reads the access rows."""
    entered = no_access_read(monkeypatch)
    yield
    assert entered == []


async def _check(name: str, monkeypatch, sink) -> None:
    with monkeypatch.context() as mp:
        assert await CASES[name](_world(mp, sink)) == EXPECTED[name], name


def _cases(prefix: str) -> list[str]:
    return [name for name in CASES if name.startswith(prefix)]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [*_cases("start google"), *_cases("start github")])
async def test_the_login_starts_write_todays_keys(monkeypatch, sign_in_sink, name) -> None:
    await _check(name, monkeypatch, sign_in_sink)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["start refresh", "start link"])
async def test_the_profile_starts_write_todays_keys(monkeypatch, sign_in_sink, name) -> None:
    await _check(name, monkeypatch, sign_in_sink)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [n for n in _cases("callback") if "add account" not in n])
async def test_a_callback_without_a_usable_state(monkeypatch, sign_in_sink, name) -> None:
    await _check(name, monkeypatch, sign_in_sink)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [n for n in _cases("callback") if "add account" in n])
async def test_a_callback_that_adds_an_account_that_cannot_be_added(
    monkeypatch, sign_in_sink, name
) -> None:
    await _check(name, monkeypatch, sign_in_sink)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _cases("switch"))
async def test_switching_accounts(monkeypatch, sign_in_sink, name) -> None:
    await _check(name, monkeypatch, sign_in_sink)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _cases("unknown step"))
async def test_an_unknown_pending_step(monkeypatch, sign_in_sink, name) -> None:
    await _check(name, monkeypatch, sign_in_sink)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _cases("passkey routes"))
async def test_the_passkey_routes_answer_on_any_host(monkeypatch, sign_in_sink, name) -> None:
    await _check(name, monkeypatch, sign_in_sink)
    assert 404 not in EXPECTED[name].answer.values()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _cases("config"))
async def test_the_auth_config_answer(monkeypatch, sign_in_sink, name) -> None:
    await _check(name, monkeypatch, sign_in_sink)


@pytest.mark.asyncio
async def test_the_access_read_is_never_entered(monkeypatch, sign_in_sink) -> None:
    entered = no_access_read(monkeypatch)
    assert set(CASES) == set(EXPECTED)
    for name in CASES:
        await _check(name, monkeypatch, sign_in_sink)
    assert entered == []
