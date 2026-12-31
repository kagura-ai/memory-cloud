"""The key ``host_profile`` of an ``OAUTH_DEPLOYMENT_CLIENTS`` entry (#3406).

The parser checks the shape of the value; ``Settings``, which sees
``HOST_PROFILES`` as well, checks that a profile with that id is configured. A
refusal names the entry by position and the key by name and never repeats a
value.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import replace
from typing import Any

import pytest
from pydantic import ValidationError

from config import host_profiles, oauth_deployment_clients
from config.oauth_deployment_clients import DeploymentClient, parse_deployment_clients
from config.settings import Settings
from services.oauth_deployment_clients import _desired

ENV = "OAUTH_DEPLOYMENT_CLIENTS"
DIGEST = hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest()
LISTED = {
    "id": "listed",
    "hosts": ["listed.example.org"],
    "base_url": "https://listed.example.org",
    "enabled": False,
}
INVALID = "has an invalid 'host_profile' (the id of a HOST_PROFILES entry or 'default' is required)"
NOT_CONFIGURED = (
    "has a 'host_profile' that no HOST_PROFILES entry has "
    "(the id of an entry or 'default' is required)"
)


def _entry(**overrides: Any) -> dict[str, Any]:
    return {
        "client_id": "example-connector",
        "client_name": "Example Connector",
        "redirect_uris": ["https://client.example/callback"],
        "client_secret_sha256": DIGEST,
        **overrides,
    }


def _parse(*entries: Any) -> tuple[DeploymentClient, ...]:
    return parse_deployment_clients(json.dumps(list(entries)))


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch):
    """Read the settings from the environment with these clients and profiles."""
    for key in (
        "MCP_PUBLIC_DOMAINS_ENABLED",
        "MCP_PUBLIC_DOMAINS_ROUTING_TARGET",
        "MCP_PUBLIC_DOMAINS_APP_HOSTS",
        "MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES",
        "MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE",
        "FRONTEND_URL",
        "OIDC_ISSUER",
        "KMC_MCP_URL",
        "API_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    def read(*entries: dict[str, Any], profiles: tuple[dict[str, Any], ...] = ()) -> Settings:
        monkeypatch.setenv(ENV, json.dumps(list(entries)))
        monkeypatch.setenv("HOST_PROFILES", json.dumps(list(profiles)))
        return Settings(_env_file=None)

    return read


# --- accepted --------------------------------------------------------------------------------


def test_without_the_key_a_client_belongs_to_the_default_profile(start) -> None:
    (client,) = _parse(_entry())
    assert client.host_profile == "default"
    assert start(_entry()).oauth_deployment_client_list == (client,)


@pytest.mark.parametrize("profiles", [(), (LISTED,)], ids=["empty", "listed"])
def test_the_default_profile_can_be_named(start, profiles) -> None:
    (client,) = start(
        _entry(host_profile="default"), profiles=profiles
    ).oauth_deployment_client_list
    assert client == _parse(_entry())[0]


def test_a_listed_profile_can_be_named(start) -> None:
    (client,) = start(
        _entry(host_profile="listed"), profiles=(LISTED,)
    ).oauth_deployment_client_list
    assert client.host_profile == "listed"


def test_the_other_keys_are_read_as_before() -> None:
    entry = _entry(token_endpoint_auth_method="client_secret_basic", scope="memory:read")
    (without,) = _parse(entry)
    (named,) = _parse({**entry, "host_profile": "listed"})
    assert named == replace(without, host_profile="listed")

    with pytest.raises(ValueError, match=r"entry 1 has unknown key\(s\): host_profiles$"):
        _parse({**entry, "host_profile": "listed", "host_profiles": "listed"})


# --- refused ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", [7, None, "", "Second", " second", "second\n", "a" * 65, ["second"], {"id": "second"}]
)
def test_a_value_that_is_no_id_is_refused(value: Any) -> None:
    with pytest.raises(ValueError) as refused:
        _parse(_entry(), _entry(client_id="other-connector", host_profile=value))
    assert str(refused.value) == f"{ENV}: entry 2 {INVALID}"


@pytest.mark.parametrize("profiles", [(), (LISTED,)], ids=["empty", "listed"])
@pytest.mark.parametrize("position", [1, 2])
def test_a_profile_that_is_not_configured_stops_the_start(start, position, profiles) -> None:
    entries = [_entry(), _entry(client_id="other-connector")]
    entries[position - 1]["host_profile"] = "absent-profile"
    with pytest.raises(ValidationError) as refused:
        start(*entries, profiles=profiles)
    (error,) = refused.value.errors()
    assert error["msg"] == f"Value error, {ENV}: entry {position} {NOT_CONFIGURED}"
    assert "absent-profile" not in error["msg"]


def test_the_id_pattern_is_the_one_of_a_profile_entry() -> None:
    assert oauth_deployment_clients._PROFILE_ID_RE.pattern == host_profiles._ID_RE.pattern
    assert oauth_deployment_clients._PROFILE_ID_RE.flags == host_profiles._ID_RE.flags


# --- the row the start-up sync writes -----------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "stored"),
    [({}, None), ({"host_profile": "default"}, None), ({"host_profile": "listed"}, "listed")],
)
def test_the_row_stores_the_profile_as_its_last_column(fields, stored) -> None:
    (client,) = _parse(_entry(**fields))
    assert list(_desired(client).items())[-1] == ("host_profile", stored)
