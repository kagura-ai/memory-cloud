"""Codes and tokens within a host profile (#3407), ``auth.oauth2_server``.

The first part is about the audience: the default profile answers as before,
and a grant of an additional profile is bound to that profile's own MCP
resource. The settings parser enables no additional profile, so one is put in
place with ``use_profiles``.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from authlib.oauth2.rfc6749.requests import BasicOAuth2Payload

from auth import oauth2_server
from auth.mcp_resource import SURFACE_RESOURCE_PATH, profile_mcp_resource_identifier
from auth.oauth2_server import (
    InvalidTargetError,
    default_surface_audience,
    requested_resource,
    settle_audience,
    validate_authorization_parameters,
)
from config.host_profiles import HostProfile
from config.settings import get_settings
from models.auth import OAuth2Client
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles
from tests.auth._oauth_server_layer import ORIGIN, configure

SRC = Path(oauth2_server.__file__).parents[1]

MCP = f"{ORIGIN}/mcp"
SURFACE = f"{ORIGIN}{SURFACE_RESOURCE_PATH}"
FOREIGN = "https://other.example.net/mcp"
SECOND_MCP = "https://second.example.org/mcp"
THIRD_MCP = "https://third.example.net/mcp"
#: Every form that names the MCP resource of ``second``.
SECOND_FORMS = (
    SECOND_MCP,
    f"{SECOND_MCP}/",
    f"{SECOND_MCP}/w/3f2b8c1e",
    f"{SECOND_MCP}?profile=core",
    "HTTPS://Second.Example.ORG/mcp",
    "https://second.example.org:443/mcp",
)
NOT_OF_SECOND = (MCP, SURFACE, THIRD_MCP, FOREIGN, "https://www.second.example.org/mcp")

UNKNOWN = "Unknown resource. Use the resource published at /.well-known/oauth-protected-resource."
CANNOT_BE_REQUESTED = (
    "This grant is bound to a resource that cannot be requested. "
    "Send the request without a resource."
)
DIFFERS = "The resource differs from the one this grant is bound to."


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    monkeypatch.setattr(get_settings(), "oauth_surface_audience_clients", "listed-client")


def _payload(*resources: str, **params: str) -> BasicOAuth2Payload:
    payload = BasicOAuth2Payload(params)
    payload.datalist["resource"] = list(resources)
    return payload


def _client(client_id: str = "a-client") -> OAuth2Client:
    return OAuth2Client(client_id=client_id, scope="memory:read", provider="custom")


def _answer(call: Callable[[], Any]) -> Any:
    """What ``call`` returns, or the class name and description of what it raises."""
    try:
        return call()
    except InvalidTargetError as error:
        return ("InvalidTargetError", error.description)


# --- the audience ---------------------------------------------------------------------

#: The answers for the default profile.
REQUESTED: list[tuple[tuple[str, ...], Any]] = [
    ((), None),
    (("",), None),
    ((MCP,), MCP),
    ((f"{MCP}/w/3f2b8c1e",), MCP),
    ((MCP, f"{MCP}?profile=core"), MCP),
    ((SURFACE,), ("InvalidTargetError", UNKNOWN)),
    ((FOREIGN,), ("InvalidTargetError", UNKNOWN)),
    ((MCP, FOREIGN), ("InvalidTargetError", UNKNOWN)),
    ((SECOND_MCP,), ("InvalidTargetError", UNKNOWN)),
]
SETTLED: list[tuple[str | None, str | None, Any]] = [
    (None, None, None),
    (None, "", None),
    (MCP, None, MCP),
    (None, MCP, MCP),
    (MCP, f"{MCP}/w/3f2b8c1e", MCP),
    (None, SURFACE, SURFACE),
    (MCP, SURFACE, ("InvalidTargetError", CANNOT_BE_REQUESTED)),
    (None, FOREIGN, FOREIGN),
    (MCP, FOREIGN, ("InvalidTargetError", DIFFERS)),
]
ASSIGNED = [("listed-client", SURFACE), ("a-client", None)]


@pytest.mark.parametrize(
    "profiles",
    [
        pytest.param((), id="empty"),
        pytest.param((LISTED,), id="listed"),
        pytest.param((SECOND,), id="second"),
    ],
)
def test_the_default_profile_answers_as_before(
    monkeypatch: pytest.MonkeyPatch, profiles: tuple[HostProfile, ...]
) -> None:
    use_profiles(monkeypatch, *profiles)
    for resources, expected in REQUESTED:
        payload = _payload(*resources)
        assert _answer(lambda p=payload: requested_resource(p, "default")) == expected, resources
        # The consent check answers the scope, or refuses the same resource.
        page = _payload(*resources, scope="memory:read", code_challenge="c" * 43)
        page.data["code_challenge_method"] = "S256"
        accepted = expected if isinstance(expected, tuple) else "memory:read"
        assert (
            _answer(lambda p=page: validate_authorization_parameters(_client(), p, "default"))
            == accepted
        )
    for requested, bound, expected in SETTLED:
        assert _answer(lambda r=requested, b=bound: settle_audience(r, b, "default")) == expected
    for client_id, expected in ASSIGNED:
        assert default_surface_audience(_client(client_id), "default") == expected


def test_an_additional_profile_accepts_only_its_own_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)
    assert profile_mcp_resource_identifier("second") == SECOND_MCP
    for accepted in ((), ("",), SECOND_FORMS, *((form,) for form in SECOND_FORMS)):
        assert requested_resource(_payload(*accepted), "second") == SECOND_MCP, accepted
    for refused in (*((value,) for value in NOT_OF_SECOND), (SECOND_MCP, FOREIGN)):
        answer = _answer(lambda r=refused: requested_resource(_payload(*r), "second"))
        assert answer == ("InvalidTargetError", UNKNOWN), refused


def test_a_grant_of_an_additional_profile_is_bound_to_its_own_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)
    for bound in SECOND_FORMS:
        for requested in (SECOND_MCP, None):
            assert settle_audience(requested, bound, "second") == SECOND_MCP, bound
    refused = [
        (requested, bound)
        for bound in (None, "", *NOT_OF_SECOND)
        for requested in (SECOND_MCP, None)
    ]
    refused += [(requested, SECOND_MCP) for requested in ("", *NOT_OF_SECOND)]
    for requested, bound in refused:
        answer = _answer(lambda r=requested, b=bound: settle_audience(r, b, "second"))
        assert answer == ("InvalidTargetError", DIFFERS), (requested, bound)


def test_the_surface_value_is_never_assigned_on_an_additional_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    assert default_surface_audience(_client("listed-client"), "default") == SURFACE

    def _no_settings() -> Any:
        raise AssertionError("no setting expected")

    monkeypatch.setattr(oauth2_server, "get_settings", _no_settings)
    assert default_surface_audience(_client("listed-client"), "second") is None


@pytest.mark.parametrize("host_profile", ["listed", "nope"])
def test_an_id_without_a_resource_fails_closed(
    monkeypatch: pytest.MonkeyPatch, host_profile: str
) -> None:
    use_profiles(monkeypatch, LISTED)
    for resource in (None, MCP, "https://listed.example.org/mcp"):
        payload = _payload(*([resource] if resource else []))
        assert _answer(lambda p=payload: requested_resource(p, host_profile)) == (
            "InvalidTargetError",
            UNKNOWN,
        )
        for requested in (None, resource):
            assert _answer(lambda r=requested, b=resource: settle_audience(r, b, host_profile)) == (
                "InvalidTargetError",
                DIFFERS,
            )


def test_the_consent_check_follows_the_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)

    def page(resource: str) -> BasicOAuth2Payload:
        pkce = {"code_challenge": "c" * 43, "code_challenge_method": "S256"}
        return _payload(resource, scope="memory:read", **pkce)

    check = validate_authorization_parameters
    refused = ("InvalidTargetError", UNKNOWN)
    assert check(_client(), page(SECOND_MCP), "second") == "memory:read"
    assert _answer(lambda: check(_client(), page(MCP), "second")) == refused
    assert check(_client(), page(MCP)) == "memory:read"
    assert _answer(lambda: check(_client(), page(SECOND_MCP))) == refused


_AUDIENCE = ("requested_resource", "settle_audience", "default_surface_audience")


def _calls(tree: ast.AST) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)]


def test_the_grants_hand_on_the_profile_of_their_server() -> None:
    tree = ast.parse(Path(oauth2_server.__file__).read_text(encoding="utf-8"))
    in_grants = [
        call
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name.endswith("Grant")
        for call in _calls(node)
        if ast.unparse(call.func) in _AUDIENCE
    ]
    assert len(in_grants) == 9
    for call in in_grants:
        assert ast.unparse(call.args[-1]) == "self.server.host_profile"
        assert not call.keywords

    elsewhere = []
    for path in sorted(SRC.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not any(name in source for name in _AUDIENCE):
            continue
        for call in _calls(ast.parse(source)):
            if ast.unparse(call.func).rsplit(".", 1)[-1] in _AUDIENCE:
                elsewhere.append((path.name, ast.unparse(call)))
    known = {ast.unparse(call) for call in in_grants}
    assert [call for call in elsewhere if call[1] not in known] == [
        ("oauth2_server.py", "requested_resource(payload, host_profile)")
    ]
    assert len(elsewhere) == len(in_grants) + 1
