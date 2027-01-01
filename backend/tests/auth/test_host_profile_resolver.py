"""The host profile of a request and of a stored record (#3374)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
from starlette.requests import Request

from auth.host_profile import (
    record_profile_id,
    request_host_is,
    request_profile_id,
    stored_profile,
)
from config.host_profiles import parse_host_profiles
from config.settings import get_settings
from tests.auth._host_profiles import LISTED, SECOND, THIRD, http_scope, use_profiles

_SOURCE = Path(__file__).resolve().parents[2] / "src" / "auth" / "host_profile.py"


class _Untouchable:
    """Fails the test on any attribute or item access."""

    def __getattribute__(self, name: str) -> Any:
        raise AssertionError(f"attribute {name} was read")

    def __getitem__(self, key: object) -> Any:
        raise AssertionError(f"item {key} was read")

    def __iter__(self) -> Any:
        raise AssertionError("iterated")

    def __len__(self) -> int:
        raise AssertionError("measured")


def test_no_profile_configured_is_the_default_and_reads_nothing(monkeypatch):
    # The real setting is empty in the test environment.
    assert get_settings().host_profile_list == ()
    assert request_profile_id(_Untouchable()) == "default"  # type: ignore[arg-type]
    use_profiles(monkeypatch)
    assert request_profile_id(_Untouchable()) == "default"  # type: ignore[arg-type]


def test_a_listed_not_enabled_profile_reads_nothing(monkeypatch):
    use_profiles(monkeypatch, LISTED)
    assert request_profile_id(_Untouchable()) == "default"  # type: ignore[arg-type]
    parsed = parse_host_profiles(
        json.dumps(
            [
                {
                    "id": "listed",
                    "hosts": ["listed.example.org"],
                    "base_url": "https://listed.example.org",
                    "enabled": False,
                }
            ]
        )
    )
    assert parsed == (LISTED,)
    use_profiles(monkeypatch, *parsed)
    assert request_profile_id(_Untouchable()) == "default"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("host", "profile"),
    [
        (b"second.example.org", "second"),
        (b"SECOND.example.org:443", "second"),
        (b"second.example.org.", "second"),
        (b"www.second.example.org", "second"),
        (b"third.example.net", "third"),
    ],
)
def test_an_enabled_host_resolves_to_its_profile(monkeypatch, host, profile):
    use_profiles(monkeypatch, SECOND, THIRD)
    assert request_profile_id(http_scope(host)) == profile


@pytest.mark.parametrize(
    "scope",
    [
        http_scope(b"app.example.com"),
        http_scope(b"api:8080"),
        http_scope(b"10.0.0.5:8080"),
        http_scope(b"[::1]:8080"),
        http_scope(b""),
        http_scope(b"x.second.example.org"),
        http_scope(),
        {"type": "http"},
    ],
    ids=[
        "app",
        "service",
        "ipv4",
        "ipv6",
        "empty",
        "under-a-profile-host",
        "no-host",
        "no-headers",
    ],
)
def test_any_other_host_is_the_default(monkeypatch, scope):
    use_profiles(monkeypatch, SECOND)
    assert request_profile_id(scope) == "default"


def test_a_not_enabled_host_is_never_resolved(monkeypatch):
    use_profiles(monkeypatch, SECOND, LISTED)
    assert request_profile_id(http_scope(b"listed.example.org")) == "default"


@pytest.mark.parametrize(
    "hosts",
    [
        (b"second.example.org", b"second.example.org"),
        (b"second.example.org", b"app.example.com"),
        (b"app.example.com", b"second.example.org"),
    ],
)
def test_two_host_headers_are_the_default(monkeypatch, hosts):
    use_profiles(monkeypatch, SECOND)
    assert request_profile_id(http_scope(*hosts)) == "default"


def test_forwarded_headers_are_not_read(monkeypatch):
    use_profiles(monkeypatch, SECOND)
    scope = http_scope(
        b"app.example.com",
        extra=[
            (b"x-forwarded-host", b"second.example.org"),
            (b"forwarded", b"host=second.example.org"),
        ],
    )
    assert request_profile_id(scope) == "default"


@pytest.mark.parametrize(
    ("host", "profile"), [(b"second.example.org", "second"), (b"app.example.com", "default")]
)
def test_a_request_and_its_scope_resolve_alike(monkeypatch, host, profile):
    use_profiles(monkeypatch, SECOND)
    scope = http_scope(host)
    assert request_profile_id(scope) == profile
    assert request_profile_id(Request(scope)) == profile


@pytest.mark.parametrize(
    ("value", "expected"), [(None, "default"), ("second", "second"), ("default", "default")]
)
def test_record_profile_id(value, expected):
    assert record_profile_id(value) == expected


@pytest.mark.parametrize("value", ["", 0, ["second"], {"id": "second"}])
def test_an_unreadable_record_value_is_no_profile(value):
    assert record_profile_id(value) not in {"default", "second"}


@pytest.mark.parametrize(
    ("value", "expected"), [(None, None), ("default", None), ("second", "second")]
)
def test_stored_profile(value, expected):
    assert stored_profile(value) == expected


@pytest.mark.parametrize("value", ["", 7])
def test_stored_profile_refuses_what_is_no_id(value):
    with pytest.raises(ValueError, match="Invalid host profile id"):
        stored_profile(value)


def test_the_module_reads_only_the_host_header():
    tree = ast.parse(_SOURCE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    header_names: set[bytes] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
        elif isinstance(node, ast.Constant) and isinstance(node.value, bytes):
            header_names.add(node.value)
    banned = ("utils.logger", "logging", "structlog", "db", "redis", "sqlalchemy", "models")
    for module in imported:
        assert not any(module == b or module.startswith(b + ".") for b in banned), module
    assert header_names == {b"host"}


# --- the host of an origin (#3411) -----------------------------------------------------

_ORIGIN = "https://second.example.org"


@pytest.mark.parametrize(
    ("hosts", "origin", "answer"),
    [
        ((b"second.example.org",), _ORIGIN, True),
        ((b"SECOND.example.org.:8443",), _ORIGIN, True),
        # The port is not compared.
        ((b"second.example.org",), f"{_ORIGIN}:8443", True),
        ((b"www.second.example.org",), _ORIGIN, False),
        ((b"x.second.example.org",), _ORIGIN, False),
        ((b"second.example.org.example.net",), _ORIGIN, False),
        ((b"",), _ORIGIN, False),
        ((), _ORIGIN, False),
        ((b"second.example.org", b"second.example.org"), _ORIGIN, False),
    ],
)
def test_the_host_of_an_origin(hosts, origin, answer):
    scope = http_scope(*hosts)
    assert request_host_is(scope, origin) is answer
    assert request_host_is(Request(scope), origin) is answer


def test_the_host_of_an_origin_is_not_a_forwarded_one():
    scope = http_scope(b"app.example.com", extra=[(b"x-forwarded-host", b"second.example.org")])
    assert request_host_is(scope, _ORIGIN) is False
