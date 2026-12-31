"""The OAuth discovery documents of the default host profile, byte for byte (#3411).

Three JSON documents and one redirect, asked on the default host with no host
profile configured, with an entry that is not enabled and with an enabled one.
The literals are never edited to follow a change.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.main import (
    http_exception_handler,
    memory_cloud_exception_handler,
    request_validation_exception_handler,
)
from api.routes import well_known
from tests.api._profile_requests import DEFAULT_HOST
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from utils.exceptions import MemoryCloudException

REDIRECT = "/.well-known/oauth-protected-resource/mcp"
#: Path -> the whole body, with ``FRONTEND_URL=https://memory.example.test/``.
EXPECTED_BYTES: dict[str, bytes] = {
    "/.well-known/oauth-protected-resource": (
        b'{"resource":"https://memory.example.test/mcp",'
        b'"authorization_servers":["https://memory.example.test"],'
        b'"scopes_supported":["openid","memory:read","memory:write","memory:admin","memory:delete","offline_access"],'
        b'"bearer_methods_supported":["header"],'
        b'"resource_documentation":"https://memory.example.test/redoc",'
        b'"mcp_endpoint":"https://memory.example.test/mcp"}'
    ),
    "/.well-known/openid-configuration": (
        b'{"issuer":"https://memory.example.test",'
        b'"authorization_endpoint":"https://memory.example.test/api/v1/oauth/authorize",'
        b'"token_endpoint":"https://memory.example.test/api/v1/oauth/token",'
        b'"revocation_endpoint":"https://memory.example.test/api/v1/oauth/revoke",'
        b'"introspection_endpoint":"https://memory.example.test/api/v1/oauth/introspect",'
        b'"registration_endpoint":"https://memory.example.test/api/v1/oauth/register",'
        b'"device_authorization_endpoint":"https://memory.example.test/api/v1/oauth/device/authorize",'
        b'"code_challenge_methods_supported":["S256"],'
        b'"scopes_supported":["openid","memory:read","memory:write","memory:admin","memory:delete","offline_access"],'
        b'"response_types_supported":["code"],'
        b'"grant_types_supported":["authorization_code","refresh_token","urn:ietf:params:oauth:grant-type:device_code"],'
        b'"token_endpoint_auth_methods_supported":["none","client_secret_post","client_secret_basic"],'
        b'"revocation_endpoint_auth_methods_supported":["none","client_secret_post","client_secret_basic"],'
        b'"introspection_endpoint_auth_methods_supported":["client_secret_post","client_secret_basic"],'
        b'"response_modes_supported":["query"],'
        b'"subject_types_supported":["public"]}'
    ),
    "/.well-known/oauth-authorization-server": (
        b'{"issuer":"https://memory.example.test",'
        b'"authorization_endpoint":"https://memory.example.test/api/v1/oauth/authorize",'
        b'"token_endpoint":"https://memory.example.test/api/v1/oauth/token",'
        b'"revocation_endpoint":"https://memory.example.test/api/v1/oauth/revoke",'
        b'"introspection_endpoint":"https://memory.example.test/api/v1/oauth/introspect",'
        b'"registration_endpoint":"https://memory.example.test/api/v1/oauth/register",'
        b'"device_authorization_endpoint":"https://memory.example.test/api/v1/oauth/device/authorize",'
        b'"scopes_supported":["openid","memory:read","memory:write","memory:admin","memory:delete","offline_access"],'
        b'"response_types_supported":["code"],'
        b'"grant_types_supported":["authorization_code","refresh_token","urn:ietf:params:oauth:grant-type:device_code"],'
        b'"code_challenge_methods_supported":["S256"],'
        b'"token_endpoint_auth_methods_supported":["none","client_secret_post","client_secret_basic"],'
        b'"revocation_endpoint_auth_methods_supported":["none","client_secret_post","client_secret_basic"],'
        b'"introspection_endpoint_auth_methods_supported":["client_secret_post","client_secret_basic"]}'
    ),
}
PROFILES = pytest.mark.parametrize(
    "profiles", [(), (LISTED,), (SECOND,)], ids=["none", "listed", "enabled"]
)

Get = Callable[[str], Any]


@pytest.fixture
def get(monkeypatch: pytest.MonkeyPatch) -> Get:
    """A GET on the default host of an application that holds the discovery router alone."""
    monkeypatch.setenv("FRONTEND_URL", "https://memory.example.test/")
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    app = FastAPI()
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)  # type: ignore[arg-type]
    app.include_router(well_known.router, prefix="/.well-known")
    client = TestClient(app, base_url=f"http://{DEFAULT_HOST.decode()}")
    return lambda path: client.get(path, follow_redirects=False)


@PROFILES
@pytest.mark.parametrize("path", sorted(EXPECTED_BYTES))
def test_a_document_of_the_default_profile(get: Get, monkeypatch, path: str, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    answer = get(path)
    assert answer.status_code == 200
    assert answer.content == EXPECTED_BYTES[path]
    # No ``cache-control`` and no ``vary``.
    assert set(answer.headers) == {"content-length", "content-type"}
    assert answer.headers["content-type"] == "application/json"


@PROFILES
def test_the_redirect_of_the_default_profile(get: Get, monkeypatch, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    answer = get(REDIRECT)
    assert (answer.status_code, answer.content) == (301, b"")
    assert dict(answer.headers) == {
        "content-length": "0",
        "location": "/.well-known/oauth-protected-resource",
    }


def test_the_base_path_moves_the_resource(get: Get, monkeypatch) -> None:
    monkeypatch.setenv("MCP_BASE_PATH", "/m")
    path = "/.well-known/oauth-protected-resource"
    assert get(path).content == EXPECTED_BYTES[path].replace(
        b"https://memory.example.test/mcp", b"https://memory.example.test/m"
    )
