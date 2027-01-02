"""``HOST_PROFILE_GOOGLE_CLIENTS``: the Google client of an additional host profile.

The parser checks the form, ``Settings`` what needs another setting. A refusal
names the entry by position and the key by name and never repeats a value.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from config import host_profile_google, host_profiles
from config.host_profile_google import ProfileGoogleClient, parse_profile_google_clients
from config.settings import Settings

ENV = "HOST_PROFILE_GOOGLE_CLIENTS"
SECRET = "a-made-up-secret"
ENTRY = {"host_profile": "second", "client_id": "second-client-id", "client_secret": SECRET}


def _profile(name: str) -> dict[str, Any]:
    host = f"{name}.example.org"
    return {"id": name, "hosts": [host], "base_url": f"https://{host}", "enabled": False}


def _parse(*entries: Any) -> tuple[ProfileGoogleClient, ...]:
    return parse_profile_google_clients(json.dumps(list(entries)))


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch):
    for key in ("FRONTEND_URL", "API_URL", "OIDC_ISSUER", "KMC_MCP_URL", "GOOGLE_CLIENT_ID"):
        monkeypatch.delenv(key, raising=False)

    def read(*entries: dict[str, Any], profiles: tuple[str, ...] = ("second",)) -> Settings:
        monkeypatch.setenv(ENV, json.dumps(list(entries)))
        monkeypatch.setenv("HOST_PROFILES", json.dumps([_profile(name) for name in profiles]))
        return Settings(_env_file=None)

    return read


@pytest.mark.parametrize("raw", [None, "", "  ", "[]"])
def test_an_empty_setting_defines_none(raw) -> None:
    assert parse_profile_google_clients(raw) == ()


def test_an_entry(start) -> None:
    (client,) = _parse(ENTRY)
    assert client == ProfileGoogleClient("second", "second-client-id", SECRET)
    settings = start(ENTRY)
    assert settings.host_profile_google_client_list == (client,)
    # Neither the client nor the settings show the secret.
    assert SECRET not in repr(client)
    assert SECRET not in repr(settings)


def _without(key: str) -> dict[str, Any]:
    return {name: value for name, value in ENTRY.items() if name != key}


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ([], "is not a JSON object"),
        (_without("client_secret"), "is missing required key(s): client_secret"),
        (_without("client_id"), "is missing required key(s): client_id"),
        (_without("host_profile"), "is missing required key(s): host_profile"),
        ({**ENTRY, "redirect_uri": "https://x.example.org"}, "has unknown key(s): redirect_uri"),
        ({**ENTRY, SECRET: 1}, "has unknown key(s): an unnamed key"),
        *(
            ({**ENTRY, "host_profile": value}, "has an invalid 'host_profile'")
            for value in ("", "default", "Second", "second\n", 7, None)
        ),
        *(
            ({**ENTRY, "client_id": value}, "has an invalid 'client_id'")
            for value in ("", " ", "two words", "a&b=c", "id\n", "x" * 256, 7, None)
        ),
        *(
            ({**ENTRY, "client_secret": value}, "has an invalid 'client_secret'")
            for value in ("", "  ", f"{SECRET} ", f"{SECRET}\n", "s\u00e9cret", 7, None)
        ),
    ],
)
def test_a_malformed_entry_is_refused(entry, problem) -> None:
    good = {"host_profile": "third", "client_id": "third-client-id", "client_secret": "other"}
    with pytest.raises(ValueError) as refused:
        _parse(good, entry)
    message = str(refused.value)
    assert message.startswith(f"{ENV}: entry 2 {problem}")
    assert SECRET not in message


@pytest.mark.parametrize(
    ("key", "other"),
    [
        ("host_profile", {**ENTRY, "client_id": "another-id"}),
        ("client_id", {**ENTRY, "host_profile": "third"}),
    ],
)
def test_a_value_given_twice_is_refused(key, other) -> None:
    with pytest.raises(ValueError) as refused:
        _parse(ENTRY, other)
    assert str(refused.value) == f"{ENV}: entry 2 has the same '{key}' as entry 1"


@pytest.mark.parametrize("raw", ["{", "[" * 100_000])
def test_a_value_that_is_not_json(raw) -> None:
    with pytest.raises(ValueError, match=rf"^{ENV} is not valid JSON$"):
        parse_profile_google_clients(raw)


@pytest.mark.parametrize("raw", ["{}", "1"])
def test_a_value_that_is_no_array(raw) -> None:
    with pytest.raises(ValueError, match=rf"^{ENV} must be a JSON array of objects$"):
        parse_profile_google_clients(raw)


@pytest.mark.parametrize("profiles", [(), ("other",)])
def test_a_profile_that_is_not_configured_stops_the_start(start, profiles) -> None:
    with pytest.raises(ValidationError) as refused:
        start(ENTRY, profiles=profiles)
    (error,) = refused.value.errors()
    assert error["msg"] == (
        f"Value error, {ENV}: entry 1 has a 'host_profile' that no HOST_PROFILES entry has"
    )


def test_the_client_of_the_default_host_is_refused(start, monkeypatch) -> None:
    monkeypatch.setenv("GOOGLE_CLIENT_ID", ENTRY["client_id"])
    with pytest.raises(ValidationError) as refused:
        start(ENTRY)
    (error,) = refused.value.errors()
    assert error["msg"] == (
        f"Value error, {ENV}: entry 1 has the 'client_id' of GOOGLE_CLIENT_ID "
        "(a client of its own is required)"
    )


def test_the_id_pattern_is_the_one_of_a_profile_entry() -> None:
    assert host_profile_google._PROFILE_ID_RE.pattern == host_profiles._ID_RE.pattern
