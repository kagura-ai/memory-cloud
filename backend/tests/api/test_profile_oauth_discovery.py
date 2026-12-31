"""The OAuth discovery documents of an additional host profile (#3411).

Each document is compared whole. ``second`` is asked with one origin for
everything and with an issuer origin of its own. The authorization endpoint is
named on the origin the browser meets, everything else on the issuer.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import pytest

from auth.oauth_profile import oauth_profile
from auth.profile_surfaces import OAUTH_SURFACE
from tests.api._profile_requests import DEFAULT_HOST
from tests.api.test_oauth_discovery_default_pins import EXPECTED_BYTES, REDIRECT
from tests.api.test_profile_oauth_surface import surface
from tests.auth._host_profiles import SECOND, use_profiles
from tests.auth.test_oauth_surface_table import SPLIT

#: Shared fixture.
__all__ = ["surface"]

BASE = "https://second.example.org"
WWW = "https://www.second.example.org"
RESOURCE = "/.well-known/oauth-protected-resource"
SERVER = "/.well-known/oauth-authorization-server"
OPENID = "/.well-known/openid-configuration"

SCOPES = [
    "openid",
    "memory:read",
    "memory:write",
    "memory:admin",
    "memory:delete",
    "offline_access",
]
#: What the operations of the MCP endpoint need (#3420).
TOOL_SCOPES = ["memory:read", "memory:write"]
SECRET_METHODS = ["client_secret_post", "client_secret_basic"]
_COMMON = {
    "authorization_endpoint": "https://second.example.org/api/v1/oauth/authorize",
    "scopes_supported": SCOPES,
    "response_types_supported": ["code"],
    "grant_types_supported": ["authorization_code", "refresh_token"],
    "code_challenge_methods_supported": ["S256"],
    "token_endpoint_auth_methods_supported": SECRET_METHODS,
    "revocation_endpoint_auth_methods_supported": SECRET_METHODS,
    "introspection_endpoint_auth_methods_supported": SECRET_METHODS,
}
_ONE_HOST = {
    **_COMMON,
    "issuer": "https://second.example.org",
    "token_endpoint": "https://second.example.org/api/v1/oauth/token",
    "revocation_endpoint": "https://second.example.org/api/v1/oauth/revoke",
    "introspection_endpoint": "https://second.example.org/api/v1/oauth/introspect",
}
_TWO_HOSTS = {
    **_COMMON,
    "issuer": "https://www.second.example.org",
    "token_endpoint": "https://www.second.example.org/api/v1/oauth/token",
    "revocation_endpoint": "https://www.second.example.org/api/v1/oauth/revoke",
    "introspection_endpoint": "https://www.second.example.org/api/v1/oauth/introspect",
}
_OPENID_KEYS = {"response_modes_supported": ["query"], "subject_types_supported": ["public"]}

#: Issuer origin -> path -> the whole document.
DOCUMENTS: dict[str, dict[str, dict[str, Any]]] = {
    BASE: {
        RESOURCE: {
            "resource": "https://second.example.org/mcp",
            "authorization_servers": ["https://second.example.org"],
            "scopes_supported": TOOL_SCOPES,
            "bearer_methods_supported": ["header"],
            "mcp_endpoint": "https://second.example.org/mcp",
        },
        SERVER: _ONE_HOST,
        OPENID: {**_ONE_HOST, **_OPENID_KEYS},
    },
    WWW: {
        RESOURCE: {
            "resource": "https://www.second.example.org/mcp",
            "authorization_servers": ["https://www.second.example.org"],
            "scopes_supported": TOOL_SCOPES,
            "bearer_methods_supported": ["header"],
            "mcp_endpoint": "https://www.second.example.org/mcp",
        },
        SERVER: _TWO_HOSTS,
        OPENID: {**_TWO_HOSTS, **_OPENID_KEYS},
    },
}
#: Every endpoint the documents name is a row of the table.
NOT_SERVED_YET: set[tuple[str, str]] = set()

PATHS = pytest.mark.parametrize("path", [RESOURCE, SERVER, OPENID])


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", "https://memory.example.test/")
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


@pytest.fixture(params=[(SECOND, BASE), (SPLIT, WWW)], ids=["one-host", "two-hosts"])
def issuer(request: pytest.FixtureRequest, surface: Any, monkeypatch: pytest.MonkeyPatch) -> str:  # noqa: F811
    """The issuer origin of the one enabled profile."""
    profile, origin = request.param
    use_profiles(monkeypatch, profile)
    return origin


def _get(surface: Any, origin: str, path: str, **kwargs: Any) -> Any:  # noqa: F811
    return surface.send(str(urlsplit(origin).hostname).encode(), "GET", path, **kwargs)


@PATHS
def test_a_document_of_an_additional_profile(surface, issuer: str, path: str) -> None:  # noqa: F811
    answer = _get(surface, issuer, path)
    assert answer.status_code == 200
    assert answer.json() == DOCUMENTS[issuer][path]
    assert answer.headers["content-type"] == "application/json"
    assert answer.headers["vary"] == "Host"
    assert "cache-control" not in answer.headers
    assert surface.touched() == []


def test_the_documents_agree_with_the_address_they_are_found_under(surface, issuer: str) -> None:  # noqa: F811
    settings = oauth_profile("second")
    assert settings is not None and settings.issuer == issuer
    for path in (SERVER, OPENID):
        document = _get(surface, issuer, path).json()
        assert document["issuer"] == issuer
        assert document["grant_types_supported"] == list(settings.grant_types)

    protected = _get(surface, issuer, RESOURCE)
    assert protected.json()["resource"] == settings.mcp_resource == f"{issuer}/mcp"
    assert protected.json()["authorization_servers"] == [issuer]

    redirect = _get(surface, issuer, REDIRECT)
    assert (redirect.status_code, redirect.content) == (301, b"")
    assert set(redirect.headers) == {"content-length", "location"}
    assert _get(surface, issuer, redirect.headers["location"]).content == protected.content


def _values(value: Any) -> list[Any]:
    if isinstance(value, dict):
        return [found for item in value.values() for found in _values(item)]
    if isinstance(value, list):
        return [found for item in value for found in _values(item)]
    return [value]


@PATHS
def test_what_the_profile_does_not_offer_is_left_out(surface, issuer: str, path: str) -> None:  # noqa: F811
    document = _get(surface, issuer, path).json()
    for name in (
        "registration_endpoint",
        "device_authorization_endpoint",
        "resource_documentation",
    ):
        assert name not in document
    for value in _values(document):
        assert value is not None
        assert "memory.example.test" not in value


@pytest.mark.parametrize("path", [SERVER, OPENID])
def test_every_named_endpoint_is_served_where_it_is_named(surface, issuer: str, path: str) -> None:  # noqa: F811
    settings = oauth_profile("second")
    assert settings is not None
    document = _get(surface, issuer, path).json()
    not_served = set()
    for name, url in document.items():
        if not name.endswith("_endpoint"):
            continue
        method = "GET" if name == "authorization_endpoint" else "POST"
        address = urlsplit(url)
        row = OAUTH_SURFACE.get((method, address.path))
        if row is None:
            not_served.add((method, address.path))
            continue
        origin = settings.issuer if row == "issuer" else settings.authorization_origin
        assert f"{address.scheme}://{address.netloc}" == origin
    assert not_served == NOT_SERVED_YET


def test_the_base_path_moves_the_resource(surface, issuer: str, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("MCP_BASE_PATH", "/m")
    assert _get(surface, issuer, RESOURCE).json() == {
        **DOCUMENTS[issuer][RESOURCE],
        "resource": f"{issuer}/m",
        "mcp_endpoint": f"{issuer}/m",
    }


@pytest.mark.parametrize("path", [RESOURCE, SERVER, OPENID, REDIRECT])
def test_forwarded_headers_change_nothing(surface, issuer: str, path: str) -> None:  # noqa: F811
    plain = _get(surface, issuer, path)
    forged = _get(
        surface,
        issuer,
        path,
        headers={
            "x-forwarded-host": "third.example.net",
            "x-forwarded-proto": "http",
            "forwarded": "host=third.example.net;proto=http",
        },
    )
    assert (forged.status_code, forged.content) == (plain.status_code, plain.content)
    assert forged.headers == plain.headers


@PATHS
def test_the_default_host_keeps_its_documents(surface, issuer: str, path: str) -> None:  # noqa: F811
    answer = surface.send(DEFAULT_HOST, "GET", path)
    assert answer.content == EXPECTED_BYTES[path]
    assert set(answer.headers) == {"content-length", "content-type"}
