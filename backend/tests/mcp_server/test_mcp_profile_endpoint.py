"""The MCP endpoint of an additional host profile: origins, challenge, credentials (#3420).

``mcp_asgi_app`` is called directly; the ``Host`` header selects the profile.
``SECOND`` has one origin for everything, ``SPLIT`` an issuer origin of its own.
What is served on which host is in ``tests/api/test_mcp_profile_routes.py``.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

import pytest

import mcp_server.auth as mcp_auth
import mcp_server.transport as transport
from auth.mcp_resource import mcp_resource_identifier, profile_mcp_resource_identifier
from auth.oauth_profile import oauth_profile, profile_origins
from config.host_profiles import HostProfile
from mcp_server.auth import OAuthGrant, authenticate_mcp_request, get_mcp_profile_credential
from tests.auth._host_profiles import SECOND, use_profiles
from tests.auth.test_oauth_surface_table import SPLIT
from tests.mcp_server.test_mcp_host_profile_pins import (
    ACCOUNT,
    DEFAULT_HOST,
    DEFAULT_ORIGINS,
    ERAS,
    FRONTEND,
    INITIALIZE,
    JSON_TYPE,
    KEY,
    ORIGIN_REFUSED,
    TOKEN,
    Answer,
    Endpoint,
    bearer,
    era,
    make_endpoint,
    replace_stores,
)
from tests.mcp_server.test_mcp_profile_default_pins import send_pairs
from utils.exceptions import InvalidTokenError

BASE = "https://second.example.org"
WWW = "https://www.second.example.org"
MISMATCH_LINE = "MCP auth failed: method=oauth2, reason=audience_mismatch"
PROFILES = pytest.mark.parametrize(
    ("profile", "issuer"), [(SECOND, BASE), (SPLIT, WWW)], ids=["one-host", "two-hosts"]
)


def _host(origin: str) -> bytes:
    return origin.removeprefix("https://").encode()


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Endpoint:
    """The real authentication; every key and every token is known, without an audience."""
    monkeypatch.setenv("FRONTEND_URL", FRONTEND)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    endpoint = make_endpoint(monkeypatch, DEFAULT_HOST)
    replace_stores(monkeypatch, endpoint)
    return endpoint


# --------------------------------------------------------------------- origins


@pytest.mark.usefixtures("endpoint")
def test_the_origins_of_a_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)
    assert transport._allowed_origins(host_profile="second") == {BASE}
    assert transport._allowed_origins(host_profile="unknown") == set()
    use_profiles(monkeypatch, SPLIT)
    assert transport._allowed_origins(host_profile="second") == {BASE, WWW}
    assert transport._allowed_origins() == set(DEFAULT_ORIGINS)


@pytest.mark.parametrize("profile", [SECOND, SPLIT], ids=["one-host", "two-hosts"])
def test_the_origins_are_those_cors_allows(
    monkeypatch: pytest.MonkeyPatch, profile: HostProfile
) -> None:
    use_profiles(monkeypatch, profile)
    assert transport._allowed_origins(host_profile="second") == profile_origins("second")


@pytest.mark.asyncio
async def test_an_origin_is_served_on_its_own_side_only(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_profiles(monkeypatch, SPLIT)
    refused = Answer(403, [JSON_TYPE], ORIGIN_REFUSED)
    for origin in DEFAULT_ORIGINS:
        headers = {b"origin": origin.encode()}
        assert await endpoint.call(INITIALIZE, headers, host=_host(WWW)) == refused
        assert (await endpoint.call(INITIALIZE, headers)).status == 401
    for origin in (BASE, WWW):
        headers = {b"origin": origin.encode()}
        assert (await endpoint.call(INITIALIZE, headers, host=_host(WWW))).status == 401
        assert await endpoint.call(INITIALIZE, headers) == refused
    assert endpoint.lookups == []


# ------------------------------------------------------------------- challenge


@pytest.mark.parametrize(
    ("name", "realm"),
    [
        ("Second Notes", "Second Notes"),
        ("Second's Notes", "Second's Notes"),
        ("", "second.example.org"),
        ("Zweite Übersicht", "second.example.org"),
        ('The "second" one', "second.example.org"),
        ("Second\\", "second.example.org"),
    ],
)
@pytest.mark.parametrize("attributes", [{}, {"error": "invalid_token"}], ids=["plain", "error"])
def test_the_realm_is_the_name_of_the_profile(
    monkeypatch: pytest.MonkeyPatch, attributes: dict[str, str], name: str, realm: str
) -> None:
    use_profiles(monkeypatch, replace(SPLIT, display_name=name))
    challenge = transport._bearer_challenge(host_profile="second", **attributes)
    error = ', error="invalid_token"' if attributes else ""
    assert challenge.decode("ascii") == (
        f'Bearer realm="{realm}"{error}, '
        f'resource_metadata="{WWW}/.well-known/oauth-protected-resource/mcp"'
    )


@PROFILES
@pytest.mark.parametrize(
    ("base_path", "document"),
    [
        (None, "/.well-known/oauth-protected-resource/mcp"),
        ("/mcp", "/.well-known/oauth-protected-resource/mcp"),
        # Only the ``/mcp`` form is served beside the root one.
        ("/m", "/.well-known/oauth-protected-resource"),
    ],
)
def test_the_metadata_document_is_named_at_the_issuer(
    monkeypatch: pytest.MonkeyPatch,
    profile: HostProfile,
    issuer: str,
    base_path: str | None,
    document: str,
) -> None:
    use_profiles(monkeypatch, profile)
    if base_path is None:
        monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    else:
        monkeypatch.setenv("MCP_BASE_PATH", base_path)
    challenge = transport._bearer_challenge(host_profile="second")
    assert challenge.endswith(f', resource_metadata="{issuer}{document}"'.encode())


def test_an_unknown_profile_names_no_document(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)
    assert transport._bearer_challenge(host_profile="unknown") == (
        b'Bearer realm="Kagura Memory Cloud"'
    )


# --------------------------------------------------- two Authorization headers


@pytest.mark.asyncio
@ERAS
@pytest.mark.parametrize(
    ("first", "last"), [(KEY, TOKEN), (TOKEN, KEY), (TOKEN, TOKEN)], ids=lambda value: value[:6]
)
async def test_two_authorization_headers_are_refused_on_a_profile(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch, era_name: str, first: str, last: str
) -> None:
    use_profiles(monkeypatch, SECOND)
    body, headers = era(era_name)
    pairs = [*headers.items(), *bearer(first).items(), *bearer(last).items()]
    text = "Malformed Authorization header: more than one was sent"
    challenge = (
        f'Bearer realm="second.example.org", error="invalid_request", error_description="{text}", '
        f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"'
    )
    assert await send_pairs(_host(BASE), body, pairs) == Answer(
        401,
        [JSON_TYPE, [b"www-authenticate", challenge.encode()]],
        f'{{"error": "invalid_request", "error_description": "{text}"}}'.encode(),
    )
    assert endpoint.lookups == []


# ---------------------------------------------------------- the exact audience


def _forms(resource: str) -> list[str]:
    """Other spellings of ``resource``, and values beneath it."""
    host = resource.removeprefix("https://").removesuffix("/mcp")
    return [
        f"{resource}/",
        f"{resource}/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b",
        f"{resource}?a=b",
        f"https://{host.upper()}/mcp",
        f"https://{host}:443/mcp",
    ]


def _bound_to(monkeypatch: pytest.MonkeyPatch, resource: str, host_profile: str) -> None:
    async def grant(_token: str, *, host_profile: str) -> OAuthGrant:
        return OAuthGrant(
            ACCOUNT, "memory:read", resource, client_id="client-1", host_profile=host_profile
        )

    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", grant)


async def _authenticate(host_profile: str) -> Any:
    return await authenticate_mcp_request(f"Bearer {TOKEN}", host_profile=host_profile)


@pytest.mark.asyncio
@pytest.mark.usefixtures("endpoint")
@PROFILES
async def test_a_profile_accepts_its_exact_identifier(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    profile: HostProfile,
    issuer: str,
) -> None:
    use_profiles(monkeypatch, profile)
    settings = oauth_profile("second")
    assert settings is not None
    assert settings.mcp_resource == profile_mcp_resource_identifier("second") == f"{issuer}/mcp"

    _bound_to(monkeypatch, settings.mcp_resource, "second")
    assert await _authenticate("second") == (ACCOUNT, None, None)
    credential = get_mcp_profile_credential()
    assert credential is not None
    assert (credential.host_profile, credential.client_id) == ("second", "client-1")

    for resource in _forms(settings.mcp_resource):
        _bound_to(monkeypatch, resource, "second")
        caplog.clear()
        with pytest.raises(InvalidTokenError, match="different resource"):
            await _authenticate("second")
        assert get_mcp_profile_credential() is None
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
            MISMATCH_LINE
        ], resource


@pytest.mark.asyncio
@pytest.mark.usefixtures("endpoint")
async def test_the_default_profile_accepts_every_form_of_its_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SPLIT)
    resource = mcp_resource_identifier()
    assert resource == f"{FRONTEND}/mcp"
    for form in (resource, *_forms(resource)):
        _bound_to(monkeypatch, form, "default")
        assert await _authenticate("default") == (ACCOUNT, None, None), form
