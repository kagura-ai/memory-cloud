"""The four starts of a provider round trip on a host profile (#3389).

``/auth/google/login``, ``/auth/github/login``, ``/me/refresh-oauth`` and
``/me/account/link-provider`` do not exist where provider sign-in is not
offered. Where it is, the flow remembers its profile beside the state.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Response

from api.routes import auth as auth_routes
from api.routes import me_account, me_oauth
from auth.flow_profile import FLOW_PROFILE_TTL_MARGIN
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from tests.api._profile_requests import (
    DEFAULT_HOST,
    SECOND_HOST,
    open_provider_surface,
    profile_request,
)
from tests.api.test_sign_in_route_pins import PinRedis
from tests.auth._host_profiles import SECOND, use_profiles
from utils.exceptions import SurfaceSwitchedOffError

VERSION = "2026-09"
USER = {"sub": "u-one", "user_id": "u-one", "email": "one@example.test", "role": "user"}
COOKIES = {SESSION_COOKIE_NAME: "sess-1"}


def _db() -> MagicMock:
    row = MagicMock()
    row.scalar_one_or_none.return_value = SimpleNamespace(
        auth_method="oauth", auth_provider="google"
    )
    return MagicMock(execute=AsyncMock(return_value=row))


def _google(host: bytes, **query: Any) -> Awaitable[Any]:
    request = profile_request(host, cookies=COOKIES, method="GET")
    return auth_routes.google_login(request, Response(), **query)


def _github(host: bytes, **query: Any) -> Awaitable[Any]:
    request = profile_request(host, cookies=COOKIES, method="GET")
    return auth_routes.github_login(request, Response(), **query)


def _refresh(host: bytes) -> Awaitable[Any]:
    return me_oauth.refresh_oauth(
        payload=me_oauth.RefreshOAuthRequest(),
        request=profile_request(host, cookies=COOKIES),
        user=dict(USER),
        db=_db(),
    )


def _link(host: bytes) -> Awaitable[Any]:
    return me_account.link_provider(
        body=me_account.LinkProviderRequest(provider="github"),
        request=profile_request(host, cookies=COOKIES),
        user=dict(USER),
        db=_db(),
    )


STARTS: dict[str, Callable[..., Awaitable[Any]]] = {
    "google": _google,
    "github": _github,
    "refresh": _refresh,
    "link": _link,
}


@pytest.fixture
def redis(monkeypatch) -> PinRedis:
    """Every start configured, with the store's client recorded."""
    use_profiles(monkeypatch, SECOND)
    client = PinRedis()
    monkeypatch.setattr(auth_routes, "_session_manager", MagicMock(_redis=client))
    google = MagicMock()
    google.get_authorization_url_web.return_value = "https://idp.example.test/auth"
    monkeypatch.setattr(auth_routes, "_oauth2_manager", google)
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "http://localhost:8080/cb")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "client-id")
    monkeypatch.setattr(get_settings(), "terms_version", "")
    monkeypatch.setattr(me_oauth, "increment_counter", AsyncMock(return_value=1))
    monkeypatch.setattr(me_account, "_owner", AsyncMock(return_value=SimpleNamespace(**USER)))
    monkeypatch.setattr(me_account, "_prove", AsyncMock())
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize("start", STARTS)
async def test_a_start_is_a_404_where_the_surface_is_not_offered(
    monkeypatch, redis, start, configured
) -> None:
    if not configured:
        # The 500 of a server without the managers would come next.
        monkeypatch.setattr(auth_routes, "_session_manager", None)
        monkeypatch.setattr(auth_routes, "_oauth2_manager", None)

    with pytest.raises(SurfaceSwitchedOffError) as refused:
        await STARTS[start](SECOND_HOST)

    assert refused.value.status_code == 404
    assert redis.commands == []
    me_oauth.increment_counter.assert_not_awaited()
    me_account._prove.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["google", "github"])
async def test_add_account_is_a_404_off_the_default_profile(monkeypatch, redis, start) -> None:
    open_provider_surface(monkeypatch)

    with pytest.raises(SurfaceSwitchedOffError):
        await STARTS[start](SECOND_HOST, add_account=True)
    assert redis.commands == []

    await STARTS[start](SECOND_HOST)
    assert not [key for key, _ttl, _value in redis.writes if "add_to_session" in key]

    redis.writes.clear()
    await STARTS[start](DEFAULT_HOST, add_account=True)
    assert [value for key, _ttl, value in redis.writes if "add_to_session" in key] == ["sess-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("start", STARTS)
async def test_the_state_carries_the_profile(monkeypatch, redis, start) -> None:
    open_provider_surface(monkeypatch)

    answer = await STARTS[start](SECOND_HOST)

    first, second = redis.writes[:2]
    assert first == (
        f"oauth2_state_profile:{answer.state}",
        300 + FLOW_PROFILE_TTL_MARGIN,
        "second",
    )
    assert second == (f"oauth2_state:{answer.state}", 300, "pending")
    others = [key.split(":", 1)[0] for key, _ttl, _value in redis.writes[2:]]

    redis.commands.clear()
    redis.writes.clear()
    answer = await STARTS[start](DEFAULT_HOST)

    # Without the first write: what the default profile has always sent.
    assert redis.writes[0] == (f"oauth2_state:{answer.state}", 300, "pending")
    assert [key.split(":", 1)[0] for key, _ttl, _value in redis.writes[1:]] == others
    assert not [key for _command, key in redis.commands if "oauth2_state_profile" in key]


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["google", "github"])
@pytest.mark.parametrize(
    ("host", "asked", "default_version", "kept"),
    [
        (SECOND_HOST, VERSION, "", True),
        (SECOND_HOST, "", VERSION, False),
        (DEFAULT_HOST, VERSION, "", False),
        (DEFAULT_HOST, "", VERSION, True),
    ],
)
async def test_the_terms_carrier_follows_the_profile(
    monkeypatch, redis, start, host, asked, default_version, kept
) -> None:
    open_provider_surface(monkeypatch)
    use_profiles(monkeypatch, replace(SECOND, terms_version=asked))
    monkeypatch.setattr(get_settings(), "terms_version", default_version)

    await STARTS[start](host, accepted_terms=VERSION)

    carried = [value for key, _ttl, value in redis.writes if "accepted_terms" in key]
    assert carried == ([VERSION] if kept else [])
