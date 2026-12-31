"""The class of a stored audience for a request of a host profile (#3408).

``request_audience_class`` is ``audience_class`` while no profile is
configured. Beside a configured one it knows two more classes; the tables
below are its specification, one per kind of request.
"""

from __future__ import annotations

import itertools

import pytest

from auth.mcp_resource import (
    AUDIENCE_CLASSES,
    PROFILE_AUDIENCE_CLASSES,
    SURFACE_RESOURCE_PATH,
    audience_class,
    request_audience_class,
)
from auth.oauth_usage_observation import classify_audience
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles
from tests.auth.test_oauth_bearer_audience_pins import CLASS_OF

ORIGIN = "https://memory.example.com"
MCP = f"{ORIGIN}/mcp"
SURFACE = f"{ORIGIN}{SURFACE_RESOURCE_PATH}"
IDS = ["default", "second", "third", "listed", "unknown", ""]


@pytest.fixture(autouse=True)
def _origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


#: The same for the default profile whatever is configured.
UNCHANGED = [
    (None, "none"),
    ("", "none"),
    (MCP, "mcp"),
    (f"{MCP}/w/3f2b8c1e?profile=core", "mcp"),
    (SURFACE, "surface"),
    (f"{SURFACE}/", "other"),
    (f"{ORIGIN}/api/v1", "other"),
    ("https://x.listed.example.org/", "other"),
    ("https://other.example/api", "other"),
    ("not a url", "other"),
    ("https://a..example/", "other"),
    ("http://[::1", "other"),
    (12345, "other"),
    (0, "none"),
]
ON_LISTED = [
    "https://listed.example.org/aud",
    "https://LISTED.example.org.:8443/x",
    "http://listed.example.org",
    "https://user@listed.example.org/mcp",
]
ON_SECOND = ["https://www.second.example.org/x", "https://second.example.org/mcp"]

FOR_SECOND = [
    ("https://second.example.org/mcp", "profile_mcp"),
    ("https://second.example.org/mcp/w/3f2b8c1e", "profile_mcp"),
    ("https://second.example.org/mcp?profile=core", "profile_mcp"),
    ("https://SECOND.example.org.:443/mcp", "profile_mcp"),
    ("https://third.example.net/mcp", "other_profile"),
    ("https://listed.example.org/aud", "other_profile"),
    (None, "none"),
    ("", "none"),
    (MCP, "mcp"),
    (SURFACE, "surface"),
    # The profile's own hosts, but not its MCP resource.
    ("https://second.example.org/other", "other"),
    ("https://www.second.example.org/mcp", "other"),
    ("https://other.example/api", "other"),
    (12345, "other"),
]

#: An id that is no enabled entry: a listed one, one no entry has, none.
FOR_NO_ENABLED_ENTRY = [
    ("listed", "https://listed.example.org/aud", "other"),
    ("listed", "https://listed.example.org/mcp", "other"),
    ("listed", "https://second.example.org/mcp", "other_profile"),
    ("unknown", "https://listed.example.org/mcp", "other_profile"),
    ("unknown", "https://second.example.org/mcp", "other_profile"),
    ("", "https://second.example.org/mcp", "other_profile"),
    ("unknown", MCP, "mcp"),
    ("", SURFACE, "surface"),
    ("listed", None, "none"),
]

VALUES = [
    *(value for value, _ in CLASS_OF),
    *(value for value, _ in UNCHANGED),
    *ON_LISTED,
    *ON_SECOND,
    *(value for value, _ in FOR_SECOND),
    *(value for _, value, _ in FOR_NO_ENABLED_ENTRY),
]


def test_the_two_tuples() -> None:
    assert AUDIENCE_CLASSES == ("none", "mcp", "surface", "other")
    assert PROFILE_AUDIENCE_CLASSES == ("profile_mcp", "other_profile")


@pytest.mark.parametrize("host_profile", IDS)
def test_without_a_configured_profile_it_is_audience_class(monkeypatch, host_profile: str) -> None:
    use_profiles(monkeypatch)
    for value in VALUES:
        assert request_audience_class(value, host_profile) == audience_class(value), value
    for value, expected in CLASS_OF:
        assert request_audience_class(value, host_profile) == expected, value  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("value", "expected"),
    [*UNCHANGED, *((value, "other_profile") for value in (*ON_LISTED, *ON_SECOND))],
    ids=repr,
)
def test_a_request_of_the_default_profile(monkeypatch, value, expected: str) -> None:
    use_profiles(monkeypatch, SECOND, LISTED)
    assert request_audience_class(value, "default") == expected


def test_only_the_hosts_of_configured_entries_count(monkeypatch) -> None:
    use_profiles(monkeypatch, LISTED)
    assert {request_audience_class(value, "default") for value in ON_SECOND} == {"other"}
    assert {request_audience_class(value, "default") for value in ON_LISTED} == {"other_profile"}
    use_profiles(monkeypatch, SECOND)
    assert {request_audience_class(value, "default") for value in ON_SECOND} == {"other_profile"}
    assert {request_audience_class(value, "default") for value in ON_LISTED} == {"other"}


@pytest.mark.parametrize(("value", "expected"), FOR_SECOND, ids=repr)
def test_a_request_of_an_additional_profile(monkeypatch, value, expected: str) -> None:
    use_profiles(monkeypatch, SECOND, THIRD, LISTED)
    assert request_audience_class(value, "second") == expected


@pytest.mark.parametrize(("host_profile", "value", "expected"), FOR_NO_ENABLED_ENTRY, ids=repr)
def test_an_id_that_is_no_enabled_entry(
    monkeypatch, host_profile: str, value: str | None, expected: str
) -> None:
    use_profiles(monkeypatch, SECOND, THIRD, LISTED)
    assert request_audience_class(value, host_profile) == expected
    for other in VALUES:
        assert request_audience_class(other, host_profile) != "profile_mcp"  # type: ignore[arg-type]


CONFIGURATIONS = [(), (LISTED,), (SECOND,), (SECOND, THIRD, LISTED)]


@pytest.mark.parametrize("profiles", CONFIGURATIONS, ids=lambda entries: f"{len(entries)}-entries")
def test_every_value_has_one_class_and_the_counters_keep_theirs(monkeypatch, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    known = {*AUDIENCE_CLASSES, *PROFILE_AUDIENCE_CLASSES}
    for value, host_profile in itertools.product(VALUES, IDS):
        assert request_audience_class(value, host_profile) in known  # type: ignore[arg-type]
    for value in VALUES:
        assert classify_audience(value) == audience_class(value)
        assert classify_audience(value) in AUDIENCE_CLASSES
