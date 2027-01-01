"""The OAuth settings of a host profile (#3405), ``auth.oauth_profile``.

The settings parser enables no additional profile, so an additional one is put
in place with ``use_profiles``. Every host is a placeholder.
"""

from __future__ import annotations

import ast
import asyncio
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from auth import oauth_profile as module
from auth.mcp_resource import mcp_resource_identifier, profile_mcp_resource_identifier
from auth.oauth_profile import (
    AUTHORIZATION_CODE,
    DEVICE_CODE,
    REFRESH_TOKEN,
    OAuthProfile,
    oauth_profile,
    profile_origins,
)
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from utils.public_base_url import frontend_base_url

ORIGIN = "https://memory.example.test"
#: The entry ``second`` with an issuer on another of its hosts.
OWN_ISSUER = replace(SECOND, oauth_issuer="https://www.second.example.org")
#: What no request can have as its profile.
NO_PROFILE = ["listed", "unknown", "", None, 7]

_SOURCE = Path(module.__file__).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", f"{ORIGIN}/")
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


@pytest.mark.parametrize("profiles", [(), (LISTED,), (SECOND,)])
def test_the_default_profile_is_what_the_code_builds_today(monkeypatch, profiles) -> None:
    from api.routes.well_known import oauth_authorization_server

    use_profiles(monkeypatch, *profiles)
    found = oauth_profile("default")
    origin = frontend_base_url(strip_trailing_slash=True)
    assert origin == ORIGIN
    assert found == OAuthProfile(
        profile_id="default",
        issuer=origin,
        mcp_resource=mcp_resource_identifier(),
        authorization_origin=origin,
        grant_types=(AUTHORIZATION_CODE, REFRESH_TOKEN, DEVICE_CODE),
    )
    document = asyncio.run(oauth_authorization_server(MagicMock()))
    assert document["issuer"] == found.issuer
    assert tuple(document["grant_types_supported"]) == found.grant_types


def test_an_enabled_entry(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    assert oauth_profile("second") == OAuthProfile(
        profile_id="second",
        issuer="https://second.example.org",
        mcp_resource="https://second.example.org/mcp",
        authorization_origin="https://second.example.org",
        grant_types=(AUTHORIZATION_CODE, REFRESH_TOKEN),
    )


def test_an_entry_with_an_issuer_of_its_own(monkeypatch) -> None:
    use_profiles(monkeypatch, OWN_ISSUER)
    assert oauth_profile("second") == OAuthProfile(
        profile_id="second",
        issuer="https://www.second.example.org",
        mcp_resource="https://www.second.example.org/mcp",
        authorization_origin="https://second.example.org",
        grant_types=(AUTHORIZATION_CODE, REFRESH_TOKEN),
    )


def test_the_mcp_path_setting_is_followed(monkeypatch) -> None:
    monkeypatch.setenv("MCP_BASE_PATH", "/m")
    use_profiles(monkeypatch, SECOND)
    found = {name: oauth_profile(name) for name in ("default", "second")}
    assert {name: value.mcp_resource for name, value in found.items() if value} == {
        "default": f"{ORIGIN}/m",
        "second": "https://second.example.org/m",
    }


@pytest.mark.parametrize("value", NO_PROFILE)
def test_no_profile_for_what_no_request_can_have(monkeypatch, value) -> None:
    use_profiles(monkeypatch, LISTED, SECOND)
    assert oauth_profile(value) is None
    assert profile_mcp_resource_identifier(value) is None


@pytest.mark.parametrize(
    ("entry", "origins"),
    [
        (SECOND, {"https://second.example.org"}),
        (OWN_ISSUER, {"https://second.example.org", "https://www.second.example.org"}),
        (
            replace(
                SECOND,
                base_url="https://second.example.org:8443",
                oauth_issuer="https://www.second.example.org:9443",
            ),
            {"https://second.example.org:8443", "https://www.second.example.org:9443"},
        ),
    ],
    ids=["one", "two", "two-ports"],
)
def test_the_origins_of_an_entry(monkeypatch, entry, origins) -> None:
    use_profiles(monkeypatch, entry)
    assert profile_origins("second") == frozenset(origins)
    assert profile_origins("default") == frozenset()


@pytest.mark.parametrize("value", NO_PROFILE)
def test_no_origins_for_what_no_request_can_have(monkeypatch, value) -> None:
    use_profiles(monkeypatch, LISTED, SECOND)
    assert profile_origins(value) == frozenset()


@pytest.mark.parametrize("base_path", [None, "/m", "/"])
@pytest.mark.parametrize(
    ("profiles", "name"),
    [
        ((), "default"),
        ((LISTED,), "default"),
        ((SECOND,), "default"),
        ((SECOND,), "second"),
        ((OWN_ISSUER,), "second"),
    ],
)
def test_the_resource_is_the_profile_form(monkeypatch, profiles, name, base_path) -> None:
    if base_path is not None:
        monkeypatch.setenv("MCP_BASE_PATH", base_path)
    use_profiles(monkeypatch, *profiles)
    found = oauth_profile(name)
    assert found is not None
    assert found.mcp_resource == profile_mcp_resource_identifier(name)


def test_the_settings_are_immutable(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    found = oauth_profile("second")
    assert found is not None
    with pytest.raises(FrozenInstanceError):
        found.issuer = ORIGIN  # type: ignore[misc]


def test_the_public_origin_is_read_once() -> None:
    calls = [
        ast.unparse(node)
        for node in ast.walk(ast.parse(_SOURCE))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "frontend_base_url"
    ]
    assert calls == ["frontend_base_url(strip_trailing_slash=True)"]


def test_the_three_grant_type_names() -> None:
    from auth import oauth2_server

    assert (AUTHORIZATION_CODE, REFRESH_TOKEN, DEVICE_CODE) == (
        "authorization_code",
        "refresh_token",
        "urn:ietf:params:oauth:grant-type:device_code",
    )
    assert (AUTHORIZATION_CODE, REFRESH_TOKEN, DEVICE_CODE) == (
        oauth2_server.AuthorizationCodeGrant.GRANT_TYPE,
        oauth2_server.RefreshTokenGrant.GRANT_TYPE,
        oauth2_server.DeviceAuthorizationGrant.GRANT_TYPE,
    )


def test_the_module_reads_settings_only() -> None:
    imported: set[str] = set()
    for node in ast.walk(ast.parse(_SOURCE)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported == {
        "__future__",
        "dataclasses",
        "typing",
        "auth.host_profile",
        "auth.mcp_resource",
        "config.host_profiles",
        "utils.public_base_url",
    }
