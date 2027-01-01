"""The MCP resource of a host profile (#3405), ``auth.mcp_resource``.

``profile_mcp_resource_identifier`` and ``is_profile_mcp_resource`` are the two
existing functions with the profile as an argument. The settings parser enables
no additional profile, so one is put in place with ``use_profiles``.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest

from auth import mcp_resource
from auth.mcp_resource import (
    is_profile_mcp_resource,
    is_same_mcp_resource,
    mcp_resource_identifier,
    profile_mcp_resource_identifier,
)
from tests.auth import test_surface_resource as surface
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles

ORIGIN = surface.ORIGIN
MCP = "https://second.example.org/mcp"

#: The strings of the two tables of ``tests/auth/test_surface_resource.py``.
_CLASSIFIED = surface.TestAudienceClass.test_class_of_a_stored_audience.pytestmark[0].args[1]
VALUES = [
    *(value for value, _ in _CLASSIFIED if isinstance(value, str)),
    *surface._NOT_SURFACE,
    MCP,
]


@pytest.fixture(autouse=True)
def _base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


def test_the_table_names_the_resource_and_other_values() -> None:
    assert len(VALUES) > 50
    assert {is_same_mcp_resource(value) for value in VALUES} == {True, False}


@pytest.mark.parametrize("profiles", [(), (LISTED,), (SECOND,)])
def test_the_default_profile_is_the_existing_function(monkeypatch, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    assert profile_mcp_resource_identifier("default") == mcp_resource_identifier()
    for value in VALUES:
        assert is_profile_mcp_resource(value, "default") is is_same_mcp_resource(value), value


@pytest.mark.parametrize(
    ("value", "names_it"),
    [
        (MCP, True),
        (f"{MCP}/", True),
        (f"{MCP}/w/3f2b8c1e", True),
        (f"{MCP}?profile=core", True),
        ("HTTPS://Second.Example.ORG/mcp", True),
        ("https://second.example.org:443/mcp", True),
        ("https://second.example.org./mcp", True),
        # Another host of the same entry.
        ("https://www.second.example.org/mcp", False),
        ("http://second.example.org/mcp", False),
        ("https://second.example.org:8443/mcp", False),
        ("https://user@second.example.org/mcp", False),
        (f"{MCP}/../x", False),
        (f"{MCP}/%2e%2e/x", False),
        (f"{MCP}x", False),
        ("https://second.example.org", False),
        ("https://second.example.org:port/mcp", False),
        ("http://[::1", False),
        ("", False),
    ],
)
def test_an_enabled_entry(monkeypatch, value, names_it) -> None:
    use_profiles(monkeypatch, SECOND)
    assert profile_mcp_resource_identifier("second") == MCP
    assert is_profile_mcp_resource(value, "second") is names_it


def test_an_entry_with_an_issuer_of_its_own(monkeypatch) -> None:
    use_profiles(monkeypatch, replace(SECOND, oauth_issuer="https://www.second.example.org"))
    identifier = "https://www.second.example.org/mcp"
    assert profile_mcp_resource_identifier("second") == identifier
    assert is_profile_mcp_resource(identifier, "second") is True
    assert is_profile_mcp_resource(MCP, "second") is False


def test_the_profiles_do_not_name_each_other(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)
    names = ("default", "second", "third")
    for owner in names:
        identifier = profile_mcp_resource_identifier(owner)
        assert identifier is not None
        named_by = [name for name in names if is_profile_mcp_resource(identifier, name)]
        assert named_by == [owner]


@pytest.mark.parametrize("name", ["listed", "unknown", ""])
def test_no_resource_for_what_no_request_can_have(monkeypatch, name) -> None:
    use_profiles(monkeypatch, LISTED, SECOND)
    assert profile_mcp_resource_identifier(name) is None
    for value in [*VALUES, "https://listed.example.org/mcp"]:
        assert is_profile_mcp_resource(value, name) is False, value


def test_the_surface_value_has_no_profile_form() -> None:
    tree = ast.parse(Path(mcp_resource.__file__).read_text(encoding="utf-8"))
    with_a_profile = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and "profile" in node.name
    ]
    assert with_a_profile == ["profile_mcp_resource_identifier", "is_profile_mcp_resource"]
