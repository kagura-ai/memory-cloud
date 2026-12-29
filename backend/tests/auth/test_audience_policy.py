"""The audience verdict of a route (#3375).

``auth.audience_policy.verdict`` is one table over route family, kind of host
profile and class of the stored audience. ``TABLE`` below is that table,
written out; it is the specification and is not derived from the module.

The rows of the default profile are today's results. Two tests hold them
against the code that decides today: the real ``authenticate_mcp_request``
(only the token lookups are stubbed) and the real REST dependency over a
session double. The rows of an additional profile are declared: no additional
host is served, so nothing is accepted there.

Nothing under ``src`` uses the module yet; the last class pins that.
"""

from __future__ import annotations

import ast
import itertools
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import mcp_server.auth as mcp_auth
from auth import audience_policy, mcp_resource, oauth_usage_observation
from auth.audience_policy import (
    ACCEPT,
    AUDIENCE_CLASSES,
    PROFILE_KINDS,
    REFUSE,
    ROUTES,
    verdict,
)
from auth.mcp_resource import SURFACE_RESOURCE_PATH, audience_class
from config.host_profiles import DEFAULT_PROFILE_ID
from mcp_server.auth import OAuthGrant, authenticate_mcp_request
from tests.auth.test_oauth_usage_rest_hook import _app, _SpyDb, _token
from utils.exceptions import InvalidTokenError

ORIGIN = "https://memory.example.com"
MCP = f"{ORIGIN}/mcp"
SURFACE = f"{ORIGIN}{SURFACE_RESOURCE_PATH}"

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"


@pytest.fixture(autouse=True)
def _origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


# (route, profile, audience, verdict). Rows 1 to 8: today. Rows 9 to 16: declared.
TABLE: list[tuple[str, str, str, str]] = [
    ("rest", "default", "none", ACCEPT),
    ("rest", "default", "mcp", ACCEPT),
    ("rest", "default", "surface", ACCEPT),
    ("rest", "default", "other", ACCEPT),
    ("mcp", "default", "none", ACCEPT),
    ("mcp", "default", "mcp", ACCEPT),
    ("mcp", "default", "surface", ACCEPT),
    ("mcp", "default", "other", REFUSE),
    ("rest", "additional", "none", REFUSE),
    ("rest", "additional", "mcp", REFUSE),
    ("rest", "additional", "surface", REFUSE),
    ("rest", "additional", "other", REFUSE),
    ("mcp", "additional", "none", REFUSE),
    ("mcp", "additional", "mcp", REFUSE),
    ("mcp", "additional", "surface", REFUSE),
    ("mcp", "additional", "other", REFUSE),
]

# Stored audiences: the accepted and the refused values of
# ``tests/mcp_server/test_transport_oauth.py``, and three more.
STORED: list[str | None] = [
    None,
    "",
    f"{ORIGIN}/mcp",
    f"{ORIGIN}/mcp/",
    f"{ORIGIN}/mcp/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b",
    f"{ORIGIN}/mcp?profile=core",
    "https://memory.example.com:443/mcp",
    "https://Memory.Example.COM/mcp",
    SURFACE,
    f"https://memory.example.com:443{SURFACE_RESOURCE_PATH}",
    f"https://Memory.Example.COM{SURFACE_RESOURCE_PATH}",
    "https://other.example.com/mcp",
    f"{ORIGIN}/api/v1",
    f"{ORIGIN}/mcpx",
    f"{ORIGIN}/mcp/../api",
    "http://memory.example.com/mcp",
    "https://memory.example.com:8443/mcp",
    "https://user@memory.example.com/mcp",
    f"{SURFACE}?profile=core",
    f"{SURFACE}#fragment",
    f"{SURFACE}/",
    f"{SURFACE}/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b",
    f"{SURFACE}x",
    f"{ORIGIN}/resource",
    f"https://other.example.com{SURFACE_RESOURCE_PATH}",
    f"http://memory.example.com{SURFACE_RESOURCE_PATH}",
    f"https://memory.example.com:8443{SURFACE_RESOURCE_PATH}",
    f"https://user@memory.example.com{SURFACE_RESOURCE_PATH}",
    f" {SURFACE}",
    " ",
    "not a url",
    ORIGIN,
]

# What the MCP endpoint accepts of ``STORED`` today, written out: the accepted
# values of ``tests/mcp_server/test_transport_oauth.py``. It refuses the rest.
MCP_ACCEPTED_TODAY: list[str | None] = [
    None,
    "",
    f"{ORIGIN}/mcp",
    f"{ORIGIN}/mcp/",
    f"{ORIGIN}/mcp/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b",
    f"{ORIGIN}/mcp?profile=core",
    "https://memory.example.com:443/mcp",
    "https://Memory.Example.COM/mcp",
    SURFACE,
    f"https://memory.example.com:443{SURFACE_RESOURCE_PATH}",
    f"https://Memory.Example.COM{SURFACE_RESOURCE_PATH}",
]

# One stored audience or more of every class, for the REST API.
REST_STORED: list[str | None] = [
    None,
    "",
    MCP,
    f"{MCP}/w/3f1c?profile=core",
    SURFACE,
    f"{SURFACE}/",
    "https://other.example/api",
]


class TestTheTable:
    def test_the_values_of_each_argument(self) -> None:
        assert ROUTES == ("rest", "mcp")
        assert PROFILE_KINDS == ("default", "additional")
        assert AUDIENCE_CLASSES == ("none", "mcp", "surface", "other")
        assert (ACCEPT, REFUSE) == ("accept", "refuse")

    def test_the_values_are_the_ones_the_code_already_uses(self) -> None:
        assert ROUTES == oauth_usage_observation.ROUTE_FAMILIES
        assert AUDIENCE_CLASSES == mcp_resource.AUDIENCE_CLASSES
        assert PROFILE_KINDS[0] == DEFAULT_PROFILE_ID

    def test_the_table_has_every_combination_once(self) -> None:
        rows = [row[:3] for row in TABLE]
        assert len(rows) == len(set(rows)) == 16
        assert set(rows) == set(itertools.product(ROUTES, PROFILE_KINDS, AUDIENCE_CLASSES))

    @pytest.mark.parametrize(("route", "profile", "audience", "expected"), TABLE)
    def test_verdict(self, route: str, profile: str, audience: str, expected: str) -> None:
        assert verdict(route, profile, audience) == expected

    def test_an_additional_profile_accepts_nothing(self) -> None:
        for route, audience in itertools.product(ROUTES, AUDIENCE_CLASSES):
            assert verdict(route, "additional", audience) == REFUSE

    @pytest.mark.parametrize(
        ("arguments", "name"),
        [
            (("oidc", "default", "none"), "route"),
            (("MCP", "default", "none"), "route"),
            ((None, "default", "none"), "route"),
            (("mcp", "second", "none"), "profile"),
            (("mcp", "", "none"), "profile"),
            (("mcp", None, "none"), "profile"),
            (("mcp", "default", None), "audience"),
            (("mcp", "default", ""), "audience"),
            (("mcp", "default", "Other"), "audience"),
            (("mcp", "default", f"{ORIGIN}/mcp"), "audience"),
            (("mcp", "default", True), "audience"),
            (("mcp", "default", ["none"]), "audience"),
        ],
    )
    def test_a_value_outside_the_table_is_an_error(self, arguments: tuple, name: str) -> None:
        with pytest.raises(ValueError) as caught:
            verdict(*arguments)
        message = str(caught.value)
        assert message.startswith(f"{name} must be one of: ")
        # The message never repeats what was passed (a stored audience could be passed by mistake).
        for given in ("oidc", "MCP", "second", "Other", "example.com"):
            assert given not in message


async def _mcp_bearer_check(monkeypatch: pytest.MonkeyPatch, resource: str | None) -> str:
    """What the MCP endpoint does today with an active token of this audience."""

    async def _unreachable(token: str) -> None:
        raise AssertionError("an OAuth token was looked up as an API key")

    async def _grant(token: str) -> OAuthGrant:
        return OAuthGrant("user-1", "memory:read", resource)

    monkeypatch.setattr(mcp_auth, "_verify_api_key", _unreachable)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", _grant)
    try:
        answer = await authenticate_mcp_request("Bearer tok")
    except InvalidTokenError as refused:
        assert "different resource" in str(refused)
        return REFUSE
    assert answer == ("user-1", None, None)
    return ACCEPT


class TestTheDefaultProfileIsTodaysMcpCheck:
    def test_the_stored_values_cover_every_class(self) -> None:
        assert {audience_class(value) for value in STORED} == set(AUDIENCE_CLASSES)
        assert len(MCP_ACCEPTED_TODAY) == 11
        assert set(MCP_ACCEPTED_TODAY) < set(STORED)

    @pytest.mark.parametrize("resource", STORED, ids=repr)
    async def test_same_result_as_the_mcp_endpoint(
        self, monkeypatch: pytest.MonkeyPatch, resource: str | None
    ) -> None:
        expected = ACCEPT if resource in MCP_ACCEPTED_TODAY else REFUSE
        today = await _mcp_bearer_check(monkeypatch, resource)
        assert today == expected
        assert verdict("mcp", "default", audience_class(resource)) == expected

    @pytest.mark.parametrize(
        ("resource", "expected"),
        [
            (None, ACCEPT),
            (MCP, ACCEPT),
            (SURFACE, ACCEPT),
            (f"{SURFACE}/", ACCEPT),
            (f"{ORIGIN}/api/v1", ACCEPT),
            ("https://other.example.com/mcp", REFUSE),
        ],
        ids=repr,
    )
    async def test_same_result_when_the_endpoint_is_at_the_root(
        self, monkeypatch: pytest.MonkeyPatch, resource: str | None, expected: str
    ) -> None:
        """``MCP_BASE_PATH=/``: no surface class; every path of the origin is the MCP resource."""
        monkeypatch.setenv("MCP_BASE_PATH", "/")
        today = await _mcp_bearer_check(monkeypatch, resource)
        assert today == expected
        assert verdict("mcp", "default", audience_class(resource)) == expected


class TestTheDefaultProfileIsTodaysRestApi:
    def test_the_stored_values_cover_every_class(self) -> None:
        assert {audience_class(value) for value in REST_STORED} == set(AUDIENCE_CLASSES)

    @pytest.mark.parametrize("resource", REST_STORED, ids=repr)
    def test_the_rest_api_accepts_every_class(self, resource: str | None) -> None:
        client = TestClient(_app(_SpyDb(_token(resource=resource))), raise_server_exceptions=False)
        response = client.get("/_t/read", headers={"Authorization": "Bearer opaque-oauth-token"})
        assert response.status_code == 200
        assert verdict("rest", "default", audience_class(resource)) == ACCEPT


class TestNothingElseIsRead:
    def test_the_verdicts_do_not_follow_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = [verdict(*row[:3]) for row in TABLE]
        monkeypatch.setenv("FRONTEND_URL", "https://elsewhere.example.org")
        monkeypatch.setenv("MCP_BASE_PATH", "/")
        monkeypatch.setenv("HOST_PROFILES", "not json")
        assert [verdict(*row[:3]) for row in TABLE] == before

    def test_the_module_imports_nothing_but_annotations(self) -> None:
        tree = ast.parse(Path(audience_policy.__file__).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
        assert imported == {"__future__"}


class TestNothingUsesItYet:
    def test_no_module_under_src_names_the_policy(self) -> None:
        """Wiring a route to ``verdict`` is a later change; it replaces this test."""
        own = Path(audience_policy.__file__).resolve()
        assert own == _BACKEND_SRC / "auth" / "audience_policy.py"
        found = [
            str(path.relative_to(_BACKEND_SRC))
            for path in sorted(_BACKEND_SRC.rglob("*.py"))
            if path.resolve() != own and "audience_policy" in path.read_text(encoding="utf-8")
        ]
        assert found == []
