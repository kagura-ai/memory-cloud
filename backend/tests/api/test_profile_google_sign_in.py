"""The Google sign-in of an additional host profile: its client, its routes, its addresses.

A profile offers it with a client of its own (``HOST_PROFILE_GOOGLE_CLIENTS``) and
answers as an unknown path without one. Google is never asked: the exchange runs on
a stand-in. The whole way on PostgreSQL is ``tests/integration/test_profile_google_sign_in_db.py``.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import fakeredis
import pytest
from fastapi import Response
from fastapi.responses import RedirectResponse
from google.oauth2.credentials import Credentials
from sqlalchemy.exc import SQLAlchemyError
from structlog.testing import capture_logs

from api.routes import auth as auth_routes
from auth import oauth_browser, profile_surfaces
from auth.oauth2 import OAuth2Manager
from auth.profile_google import google_callback_url, profile_google_client
from auth.profile_routes import route_served
from auth.roles import Role, SignInTarget
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from services.profile_start import PROFILE_START_COOKIE
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request, record_rows
from tests.api.test_profile_closed_routes import (  # noqa: F401
    UNKNOWN,
    _ask,
    answering,
    client,
    manager,
    stack,
    storage_spies,
)
from tests.auth._host_profiles import (
    LISTED,
    SECOND,
    SECOND_GOOGLE,
    THIRD,
    THIRD_GOOGLE,
    http_scope,
    use_access,
    use_google_clients,
    use_profiles,
)
from tests.auth._mfa_policy import set_password_login, set_providers
from tests.oauth_browser_helpers import BOUND_NONCE, bind_browser
from utils.exceptions import (
    ConflictError,
    ProviderLinkConfirmable,
    SurfaceSwitchedOffError,
    UnlinkedProviderSignInError,
)

LOGIN = "/api/v1/auth/google/login"
CALLBACK = "/api/v1/auth/google/callback"
HERE = "https://second.example.org"
OWNER = "u-owner"
MAIN = SECOND_HOST.decode()


@pytest.fixture(autouse=True)
def _default_client(monkeypatch) -> None:
    """The default host has a client of its own; it is never the one of a profile."""
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "default-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "default-client-secret")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://app.example.com/api/v1/auth/google/callback")


# --- which profile offers it -----------------------------------------------------------------


def test_the_client_of_a_profile(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND, THIRD, LISTED)
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    assert profile_google_client("second") is SECOND_GOOGLE
    assert google_callback_url("second") == f"{HERE}{CALLBACK}"
    for other in ("default", "third", "listed", "unknown", ""):
        assert profile_google_client(other) is None
    assert profile_surfaces.google_sign_in_offered("default") is True
    assert profile_surfaces.google_sign_in_offered("second") is True
    assert profile_surfaces.google_sign_in_offered("third") is False
    # GitHub and the starts of a signed-in session stay closed.
    assert profile_surfaces.provider_sign_in_offered("second") is False


def test_a_client_takes_effect_through_an_enabled_entry_only(monkeypatch) -> None:
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    for profiles in ((), (LISTED,)):
        use_profiles(monkeypatch, *profiles)
        assert profile_google_client("second") is None
        with pytest.raises(ValueError):
            google_callback_url("second")


@pytest.mark.parametrize("path", [LOGIN, CALLBACK])
def test_the_two_routes_are_served_with_a_client_only(monkeypatch, path) -> None:
    use_profiles(monkeypatch, SECOND)

    def served(host: bytes, method: str) -> bool:
        return route_served("second", {**http_scope(host), "method": method, "path": path})

    use_google_clients(monkeypatch)
    assert not served(SECOND_HOST, "GET") and not served(SECOND_HOST, "OPTIONS")
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    assert served(SECOND_HOST, "GET") and served(SECOND_HOST, "OPTIONS")
    assert not served(SECOND_HOST, "POST")
    # Another name of the entry, which is the host of no origin.
    assert not served(b"www.second.example.org", "GET")


@pytest.mark.parametrize(
    "query", ["", "?code=c&state=s", "?error=access_denied", "?add_account=not-a-bool"]
)
def test_without_a_client_both_are_an_unknown_path(monkeypatch, client, query) -> None:  # noqa: F811
    use_google_clients(monkeypatch)
    unknown = _ask(client, MAIN, "GET", "/no-such-path")
    for path in (LOGIN, CALLBACK):
        for method in ("GET", "OPTIONS"):
            answer = _ask(client, MAIN, method, path + query)
            assert (answer.status_code, answer.content) == (404, UNKNOWN)
            assert set(answer.headers) == set(unknown.headers)


def test_with_a_client_github_stays_an_unknown_path(monkeypatch, client) -> None:  # noqa: F811
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    assert _ask(client, MAIN, "GET", CALLBACK).status_code == 303
    for method, path in (
        ("GET", "/api/v1/auth/github/login"),
        ("GET", "/api/v1/auth/github/callback"),
        ("GET", "/api/v1/auth/providers"),
        ("POST", "/api/v1/me/refresh-oauth"),
        ("POST", "/api/v1/me/account/link-provider"),
        ("POST", "/api/v1/auth/link-confirm/complete"),
    ):
        answer = _ask(client, MAIN, method, path)
        assert (answer.status_code, answer.content) == (404, UNKNOWN), path


@pytest.mark.asyncio
@pytest.mark.parametrize("env", [("google", "github"), ()])
async def test_the_config_says_what_the_profile_offers(monkeypatch, env) -> None:
    use_profiles(monkeypatch, SECOND)
    set_providers(monkeypatch, *env)

    async def flags(host: bytes) -> tuple[bool, bool]:
        answer = await auth_routes.get_auth_config(profile_request(host, method="GET"))
        return answer.google_oauth_enabled, answer.github_oauth_enabled

    use_google_clients(monkeypatch)
    assert await flags(SECOND_HOST) == (False, False)
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    assert await flags(SECOND_HOST) == (True, False)
    assert await flags(DEFAULT_HOST) == (bool(env), bool(env))


# --- the client in use -----------------------------------------------------------------------


class Google(OAuth2Manager):
    """The manager without its files; the exchange runs on a stand-in of the flow."""

    def __init__(self) -> None:
        self.provider = "google"


@pytest.fixture
def exchanged(monkeypatch) -> list[dict[str, Any]]:
    """What each exchange was made with."""
    made: list[dict[str, Any]] = []

    def flow(config: dict[str, Any], *, scopes: Any, redirect_uri: str) -> Any:
        made.append({**config["web"], "redirect_uri": redirect_uri})
        return SimpleNamespace(fetch_token=MagicMock(), credentials=Credentials(token="t"))

    monkeypatch.setattr("auth.oauth2.Flow.from_client_config", flow)
    return made


@pytest.mark.parametrize("client_of", [None, SECOND_GOOGLE])
def test_the_exchange_carries_the_client(exchanged, client_of) -> None:
    Google().exchange_code_web("c", "https://x.example.org/cb", client_of)
    (made,) = exchanged
    assert (made["client_id"], made["client_secret"]) == (
        ("default-client-id", "default-client-secret")
        if client_of is None
        else (SECOND_GOOGLE.client_id, SECOND_GOOGLE.client_secret)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", [True, False])
@pytest.mark.parametrize(
    ("host", "own"), [(SECOND_HOST, SECOND_GOOGLE), (b"third.example.net", THIRD_GOOGLE)]
)
async def test_a_start_asks_google_with_the_client_of_the_profile(
    monkeypatch, host, own, environment
) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)
    use_google_clients(monkeypatch, SECOND_GOOGLE, THIRD_GOOGLE)
    if not environment:
        for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI"):
            monkeypatch.delenv(name)
    redis = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(auth_routes, "_session_manager", MagicMock(_redis=redis))
    monkeypatch.setattr(auth_routes, "_oauth2_manager", Google())

    answer = await auth_routes.google_login(
        profile_request(host, method="GET"),
        Response(),
        redirect_uri="https://elsewhere.example.org/cb",
        return_to="/notes",
        link_proof=True,
    )

    assert answer.status_code == 303
    asked = parse_qs(urlsplit(answer.headers["location"]).query)
    assert asked["client_id"] == [own.client_id]
    assert asked["redirect_uri"] == [f"https://{host.decode()}{CALLBACK}"]
    # No identity is linked on a profile, so nothing asks for a proof.
    assert "claims" not in asked
    (state,) = asked["state"]
    assert redis.get(f"oauth2_state_profile:{state}") == own.host_profile
    assert redis.get(f"oauth2_link_proof:{state}") is None
    assert own.client_secret not in answer.headers["location"]


@pytest.mark.asyncio
async def test_an_invite_is_not_sent_to_the_page_of_the_default_host(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    monkeypatch.setattr(get_settings(), "terms_version", "2026-09")
    monkeypatch.setattr(get_settings(), "enable_beta_invites", True)
    monkeypatch.setattr(auth_routes, "_session_manager", None)
    monkeypatch.setattr(auth_routes, "_oauth2_manager", Google())

    async def location(host: bytes) -> str:
        answer = await auth_routes.google_login(
            profile_request(host, method="GET"), Response(), return_to="/", invite="i" * 43
        )
        return urlsplit(answer.headers["location"]).path

    assert (await location(DEFAULT_HOST)).startswith("/join/")
    assert not (await location(SECOND_HOST)).startswith("/join/")


@pytest.mark.parametrize("default_host_has_one", [True, False])
def test_the_default_host_never_uses_the_manager_of_the_profiles(
    monkeypatch, default_host_has_one
) -> None:
    own, of_profiles = Google() if default_host_has_one else None, Google()
    monkeypatch.setattr(auth_routes, "_oauth2_manager", own)
    monkeypatch.setattr(auth_routes, "_profile_oauth2_manager", of_profiles)
    assert auth_routes._google_manager("default") is own
    assert auth_routes._google_manager("second") is (own or of_profiles)


# --- where a callback sends the browser -------------------------------------------------------


class Callback:
    """A Google callback on the profile whose collaborators are replaced."""

    def __init__(self, mp: Any, sink: Any) -> None:
        self.mp = mp
        self.sink = sink
        self.redis = fakeredis.FakeRedis(decode_responses=True)
        self.manager = MagicMock(session_ttl=3600, _redis=self.redis)
        self.manager.create_session.return_value = "sess-new"
        self.manager.delete_user_sessions.return_value = 0
        mp.setattr(auth_routes, "_session_manager", self.manager)
        self.google = MagicMock()
        self.identity = {"sub": "108", "email": "n@example.test", "email_verified": True}
        self.google.get_user_info_web.return_value = self.identity
        mp.setattr(auth_routes, "_oauth2_manager", self.google)
        self.target = AsyncMock(return_value=SignInTarget("account", OWNER))
        self.ensure_user = AsyncMock(return_value=Role.USER)
        roles = SimpleNamespace(ensure_user=self.ensure_user, provider_sign_in_target=self.target)
        mp.setattr(auth_routes, "get_role_manager", lambda: roles)
        self.gate = AsyncMock(return_value=None)
        mp.setattr(auth_routes, "check_signup_access", self.gate)
        mp.setattr(auth_routes, "_terms_refusal", AsyncMock(return_value=None))
        mp.setattr(auth_routes, "_note_provider_sign_in", AsyncMock())
        mp.setattr(auth_routes, "_account_exists", AsyncMock(return_value=True))
        owner = auth_routes.SessionOwner(OWNER, "owner@example.test")
        mp.setattr(auth_routes, "_session_owner", AsyncMock(return_value=owner))
        self.workspace = AsyncMock()
        mp.setattr(auth_routes, "_prepare_profile_workspace", self.workspace)
        self.access = use_access(mp, default="allow")
        self.query: dict[str, Any] = {"code": "a-code", "state": "st1", "error": None}
        self.cookies = {oauth_browser.cookie_name(): BOUND_NONCE}
        self.redis.setex("oauth2_state:st1", 300, "pending")
        self.redis.setex("oauth2_state_profile:st1", 360, "second")
        bind_browser(self.redis, "st1")

    def return_to(self, value: str) -> None:
        self.redis.setex("oauth2_return_to:st1", 300, value)

    async def run(self) -> Any:
        request = profile_request(SECOND_HOST, cookies=self.cookies, method="GET")
        return await auth_routes.google_callback(request, error_description=None, **self.query)


@pytest.fixture
def callback(monkeypatch, sign_in_sink) -> Callback:
    use_profiles(monkeypatch, SECOND)
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    return Callback(monkeypatch, sign_in_sink)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("return_to", "target"),
    [
        (None, f"{HERE}/"),
        ("/notes?tab=1", "/notes?tab=1"),
        (f"{HERE}/notes", f"{HERE}/notes"),
        ("https://app.example.com/workspace/dashboard", f"{HERE}/"),
        ("http://localhost:3000/x", f"{HERE}/"),
        ("https://www.second.example.org/x", f"{HERE}/"),
        ("//other.example.net/x", f"{HERE}/"),
        ("/\\other.example.net", f"{HERE}/"),
        ("javascript:alert(1)", f"{HERE}/"),
    ],
)
async def test_a_sign_in_stays_on_the_origin_of_the_profile(callback, return_to, target) -> None:
    if return_to:
        callback.return_to(return_to)
    answer = await callback.run()

    assert (answer.status_code, answer.headers["location"]) == (303, target)
    assert f"{SESSION_COOKIE_NAME}=sess-new" in answer.headers["set-cookie"]
    exchange = callback.google.exchange_code_web
    exchange.assert_called_once_with("a-code", f"{HERE}{CALLBACK}", SECOND_GOOGLE)
    # After the session: a workspace that cannot be prepared never undoes it.
    callback.workspace.assert_awaited_once_with(OWNER, host_profile="second")


def _raises(error: Exception) -> Any:
    """``ensure_user`` ends with ``error``."""
    return lambda callback: setattr(callback.ensure_user, "side_effect", error)


def _query(**values: Any) -> Any:
    return lambda callback: callback.query.update(values)


def _blocked(callback: Callback) -> None:
    callback.gate.return_value = RedirectResponse(
        "http://localhost:3000/signup-blocked?provider=google", status_code=303
    )


def _holder(confirmable: bool) -> Any:
    error: ConflictError = (
        ProviderLinkConfirmable(account_user_id="email:abc", account_stamp="s")
        if confirmable
        else ConflictError("in use")
    )
    return _raises(error)


FAILURES: dict[str, tuple[Any, str, str]] = {
    "cancelled": (
        _query(code=None, error="access_denied"),
        "cancelled=1&provider=google&reason=access_denied",
        "cancelled",
    ),
    "no code": (_query(code=""), "error=oauth_failed&provider=google", "oauth_failed"),
    "no managers": (
        lambda c: c.mp.setattr(auth_routes, "_oauth2_manager", None),
        "error=oauth_failed&provider=google",
        "oauth_failed",
    ),
    "unknown state": (
        _query(state="another"),
        "error=oauth_expired&provider=google",
        "oauth_expired",
    ),
    "state of the default host": (
        lambda c: c.redis.delete("oauth2_state_profile:st1"),
        "error=oauth_expired&provider=google",
        "oauth_expired",
    ),
    "state of another profile": (
        lambda c: c.redis.setex("oauth2_state_profile:st1", 300, "third"),
        "error=oauth_expired&provider=google",
        "oauth_expired",
    ),
    "another browser": (
        lambda c: c.cookies.clear(),
        "error=oauth_other_browser&provider=google",
        "oauth_other_browser",
    ),
    "exchange": (
        lambda c: setattr(c.google.exchange_code_web, "side_effect", RuntimeError("x")),
        "error=oauth_failed&provider=google",
        "oauth_failed",
    ),
    "userinfo": (
        lambda c: setattr(c.google.get_user_info_web, "side_effect", RuntimeError("x")),
        "error=oauth_failed&provider=google",
        "oauth_failed",
    ),
    "no access": (
        lambda c: use_access(c.mp, default="refuse"),
        "error=profile_not_allowed&provider=google",
        "profile_not_allowed",
    ),
    "access not readable": (
        lambda c: use_access(c.mp, default="unavailable"),
        "error=oauth_failed&provider=google",
        "oauth_failed",
    ),
    "sign-up gate": (
        _blocked,
        "error=registration_disabled&provider=google",
        "registration_disabled",
    ),
    "address in use": (
        _holder(False),
        "error=email_in_use&link_hint=true",
        "email_in_use",
    ),
    "address that could be confirmed": (
        _holder(True),
        "error=email_in_use&link_hint=true",
        "email_in_use",
    ),
    "unlinked": (
        _raises(UnlinkedProviderSignInError()),
        "error=provider_unlinked&provider=google",
        "provider_unlinked",
    ),
    "database": (
        _raises(SQLAlchemyError("x")),
        "error=oauth_failed&provider=google",
        "oauth_failed",
    ),
    "add account": (
        lambda c: c.redis.setex("oauth2_add_to_session:st1", 300, "sess-1"),
        "error=oauth_failed&provider=google",
        "oauth_failed",
    ),
    "session store": (
        lambda c: setattr(c.manager.create_session, "side_effect", RuntimeError("x")),
        "error=oauth_failed&provider=google",
        "oauth_failed",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", FAILURES)
async def test_a_failure_ends_on_the_sign_in_page_of_the_profile(
    monkeypatch, callback, case
) -> None:
    offer = MagicMock()
    monkeypatch.setattr(auth_routes, "spawn_link_offer", offer)
    arrange, query, reason = FAILURES[case]
    arrange(callback)

    answer = await callback.run()

    assert (answer.status_code, answer.headers["location"]) == (303, f"{HERE}/login?{query}")
    assert SESSION_COOKIE_NAME not in answer.headers.get("set-cookie", "")
    assert record_rows(callback.sink.rows) == [("sign_in_failed", "google", reason, False)]
    callback.workspace.assert_not_awaited()
    # No mail: the page it would name belongs to the default host.
    offer.assert_not_called()
    if case in ("state of the default host", "state of another profile"):
        callback.google.exchange_code_web.assert_not_called()
        assert callback.redis.get("oauth2_state:st1") == "pending"


def test_every_answer_of_the_callback_names_the_profile() -> None:
    """In the source: a new branch cannot send the browser to the default host."""
    helpers = {
        "_oauth_error_redirect",
        "_oauth_cancel_redirect",
        "_email_in_use_redirect",
        "_other_browser_refusal",
        "_offer_link_confirmation",
        "_terms_refusal",
        "_safe_redirect_url",
    }
    source = textwrap.dedent(inspect.getsource(auth_routes.google_callback))
    seen = set()
    for node in ast.walk(ast.parse(source)):
        name = getattr(getattr(node, "func", None), "id", "")
        if isinstance(node, ast.Call) and name in helpers:
            seen.add(name)
            given = {k.arg: ast.unparse(k.value) for k in node.keywords}
            assert given.get("host_profile") == "host_profile", ast.unparse(node)
    assert seen == helpers


@pytest.mark.asyncio
async def test_a_start_ticket_that_cannot_be_stored(monkeypatch, callback) -> None:
    use_access(monkeypatch, default="start")
    account = SimpleNamespace(id=7, user_id=OWNER)
    monkeypatch.setattr(auth_routes, "_linked_account", AsyncMock(return_value=account))
    monkeypatch.setattr(
        auth_routes, "issue_start_ticket", AsyncMock(side_effect=RuntimeError("the store"))
    )
    answer = await callback.run()
    assert answer.headers["location"] == f"{HERE}/login?error=oauth_failed&provider=google"
    assert "set-cookie" not in answer.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("return_to", "carried"),
    [(None, None), ("/notes?a=1&b=2", "/notes?a=1&b=2"), ("https://app.example.com/x", None)],
)
async def test_an_account_that_may_start_gets_a_ticket_and_nothing_else(
    monkeypatch, callback, return_to, carried
) -> None:
    access = use_access(monkeypatch, default="start")
    account = SimpleNamespace(id=7, user_id=OWNER)
    monkeypatch.setattr(auth_routes, "_linked_account", AsyncMock(return_value=account))
    issue = AsyncMock(return_value="t" * 43)
    monkeypatch.setattr(auth_routes, "issue_start_ticket", issue)
    if return_to:
        callback.return_to(return_to)

    with capture_logs() as logs:
        answer = await callback.run()

    page = urlsplit(answer.headers["location"])
    assert f"{page.scheme}://{page.netloc}{page.path}" == f"{HERE}/login"
    assert parse_qs(page.query) == {
        "profile_start_required": ["1"],
        "provider": ["google"],
        **({"return_to": [carried]} if carried else {}),
    }
    cookie = answer.headers["set-cookie"]
    assert cookie.startswith(f"{PROFILE_START_COOKIE}=") and "HttpOnly" in cookie
    issue.assert_awaited_once_with(
        account, amr="oauth", method="google", host_profile="second", return_to=carried
    )
    assert access.calls == [(OWNER, "second")]
    auth_routes._terms_refusal.assert_not_awaited()
    callback.gate.assert_not_awaited()
    callback.ensure_user.assert_not_awaited()
    callback.manager.create_session.assert_not_called()
    callback.manager.delete_user_sessions.assert_not_called()
    assert callback.sink.rows == []
    assert callback.redis.keys("oauth2_return_to*") == []
    for secret in ("a-code", "st1", "t" * 43, "n@example.test", "108"):
        assert secret not in repr(logs)


@pytest.mark.asyncio
async def test_the_ticket_is_given_everything_it_can_hold(monkeypatch, callback) -> None:
    """A keyword ``issue_start_ticket`` takes, one with a default included, is passed here.

    A value that is left out would be missing at the confirmation without an error.
    """
    keywords = {
        name
        for name, parameter in inspect.signature(auth_routes.issue_start_ticket).parameters.items()
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY
    }
    use_access(monkeypatch, default="start")
    account = SimpleNamespace(id=7, user_id=OWNER)
    monkeypatch.setattr(auth_routes, "_linked_account", AsyncMock(return_value=account))
    issue = AsyncMock(return_value="t" * 43)
    monkeypatch.setattr(auth_routes, "issue_start_ticket", issue)
    callback.return_to("/notes?a=1&b=2")
    await callback.run()
    assert set(issue.await_args.kwargs) == keywords


@pytest.mark.asyncio
async def test_a_holder_of_the_address_gets_no_ticket(monkeypatch, callback) -> None:
    """An address match alone never leads to a start."""
    callback.target.return_value = SignInTarget("holder")
    use_access(monkeypatch, default="start")
    answer = await callback.run()
    assert "error=profile_not_allowed" in answer.headers["location"]
    assert "set-cookie" not in answer.headers


@pytest.mark.asyncio
async def test_the_routes_check_for_themselves(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    use_google_clients(monkeypatch)
    request = profile_request(SECOND_HOST, method="GET")
    with pytest.raises(SurfaceSwitchedOffError):
        await auth_routes.google_login(request, Response())
    with pytest.raises(SurfaceSwitchedOffError):
        await auth_routes.google_callback(request, code="c", state="s", error=None)


def test_password_sign_in_is_not_needed_here(monkeypatch) -> None:
    """The switch of the password sign-in does not close the Google one."""
    set_password_login(monkeypatch, False)
    use_profiles(monkeypatch, SECOND)
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    assert profile_surfaces.google_sign_in_offered("second") is True
