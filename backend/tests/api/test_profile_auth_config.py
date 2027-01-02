"""``GET /auth/config`` on a host profile (#3389).

A provider is offered on the sign-in page only where its sign-in can start.
The answer of the default profile, and the fields of the answer, do not change.
"""

from __future__ import annotations

import pytest

from api.routes import auth as auth_routes
from auth.session import SessionManager
from tests.api._profile_requests import (
    DEFAULT_HOST,
    SECOND_HOST,
    open_provider_surface,
    profile_request,
)
from tests.api.test_sign_in_route_pins import EXPECTED, PinRedis
from tests.auth._host_profiles import LISTED, SECOND, no_access_read, use_profiles
from tests.auth._mfa_policy import set_password_login, set_providers

PROVIDERS = {
    "config both": ("google", "github"),
    "config google": ("google",),
    "config github": ("github",),
    "config none": (),
}


async def _config(host: bytes) -> dict[str, object]:
    answer = await auth_routes.get_auth_config(profile_request(host, method="GET"))
    return answer.model_dump()


@pytest.fixture(autouse=True)
def _password_login(monkeypatch) -> None:
    set_password_login(monkeypatch, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [SECOND, LISTED], ids=["enabled", "listed"])
@pytest.mark.parametrize("case", PROVIDERS)
async def test_the_default_profile_answers_as_today(monkeypatch, case, profile) -> None:
    use_profiles(monkeypatch, profile)
    set_providers(monkeypatch, *PROVIDERS[case])

    assert await _config(DEFAULT_HOST) == EXPECTED[case].answer


@pytest.mark.asyncio
@pytest.mark.parametrize("password_login", [True, False])
async def test_an_additional_profile_offers_no_provider(monkeypatch, password_login) -> None:
    use_profiles(monkeypatch, SECOND)
    set_providers(monkeypatch, "google", "github")
    set_password_login(monkeypatch, password_login)
    monkeypatch.setattr(auth_routes, "turnstile_site_key", lambda: "site-key")

    on_default = await _config(DEFAULT_HOST)

    assert on_default["google_oauth_enabled"] is on_default["github_oauth_enabled"] is True
    assert on_default["password_login_enabled"] is password_login
    assert on_default["turnstile_site_key"] == "site-key"
    assert await _config(SECOND_HOST) == {
        **on_default,
        "google_oauth_enabled": False,
        "github_oauth_enabled": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("case", PROVIDERS)
async def test_the_flags_follow_the_surface(monkeypatch, case) -> None:
    use_profiles(monkeypatch, SECOND)
    open_provider_surface(monkeypatch)
    set_providers(monkeypatch, *PROVIDERS[case])

    # Google follows the client of the profile, whatever the default host has.
    assert await _config(SECOND_HOST) == {**EXPECTED[case].answer, "google_oauth_enabled": True}


def test_the_answer_has_todays_fields() -> None:
    assert set(auth_routes.AuthConfigResponse.model_fields) == {
        "password_login_enabled",
        "google_oauth_enabled",
        "github_oauth_enabled",
        "turnstile_site_key",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("host", [DEFAULT_HOST, SECOND_HOST])
async def test_nothing_is_read(monkeypatch, host) -> None:
    entered = no_access_read(monkeypatch)
    redis = PinRedis()
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: redis)
    )
    manager = SessionManager(redis_url="redis://fake:6379", session_ttl=3600)
    monkeypatch.setattr(auth_routes, "_session_manager", manager)
    use_profiles(monkeypatch, SECOND)

    await _config(host)

    assert entered == []
    assert redis.commands == []
