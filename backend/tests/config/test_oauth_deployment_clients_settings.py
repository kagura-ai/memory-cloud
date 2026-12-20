"""OAUTH_DEPLOYMENT_CLIENTS (#3262): strict parsing, refused at startup.

Every case uses placeholders: ``https://client.example/callback`` and digests
of generated secrets. A refusal names the entry by position and the key by
name and never repeats a value.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any

import pytest
from pydantic import ValidationError

from auth.mcp_scopes import DCR_DEFAULT_SCOPE
from config.oauth_deployment_clients import DeploymentClient, parse_deployment_clients
from config.settings import Settings

ENV = "OAUTH_DEPLOYMENT_CLIENTS"
CALLBACK = "https://client.example/callback"
DIGEST = hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest()


def _entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "client_id": "example-connector",
        "client_name": "Example Connector",
        "redirect_uris": [CALLBACK],
        "client_secret_sha256": DIGEST,
    }
    for key, value in overrides.items():
        if value is _DROP:
            entry.pop(key, None)
        else:
            entry[key] = value
    return entry


_DROP = object()


def _parse(*entries: Any) -> tuple[DeploymentClient, ...]:
    return parse_deployment_clients(json.dumps(list(entries)))


def _refused(*entries: Any) -> str:
    with pytest.raises(ValueError) as excinfo:
        _parse(*entries)
    return str(excinfo.value)


# ---------------------------------------------------------------- accepted


@pytest.mark.parametrize("raw", ["", "   ", None])
def test_blank_defines_no_client(raw):
    assert parse_deployment_clients(raw) == ()


def test_default_setting_defines_no_client(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    assert Settings(_env_file=None).oauth_deployment_client_list == ()


def test_one_entry_with_defaults():
    (client,) = _parse(_entry())
    assert client == DeploymentClient(
        client_id="example-connector",
        client_name="Example Connector",
        redirect_uris=(CALLBACK,),
        token_endpoint_auth_method="client_secret_post",
        client_secret_sha256=DIGEST,
        scope=DCR_DEFAULT_SCOPE,
    )
    assert "memory:admin" not in client.scope.split()


def test_several_entries_with_every_key(monkeypatch):
    other = hashlib.sha256(b"another generated secret").hexdigest()
    raw = json.dumps(
        [
            _entry(),
            _entry(
                client_id="Second.Client_2",
                client_name="  Second Client  ",
                redirect_uris=[
                    "https://client.example/callback?app=2",
                    "https://client.example:8443/cb",
                ],
                token_endpoint_auth_method="client_secret_basic",
                client_secret_sha256=other,
                scope="memory:read  offline_access",
            ),
        ]
    )
    monkeypatch.setenv(ENV, raw)
    first, second = Settings(_env_file=None).oauth_deployment_client_list
    assert first.client_id == "example-connector"
    assert second.client_id == "Second.Client_2"
    assert second.client_name == "Second Client"
    assert second.redirect_uris == (
        "https://client.example/callback?app=2",
        "https://client.example:8443/cb",
    )
    assert second.token_endpoint_auth_method == "client_secret_basic"
    assert second.client_secret_sha256 == other
    assert second.scope == "memory:read offline_access"


def test_memory_admin_only_when_written():
    (client,) = _parse(_entry(scope="memory:read memory:admin"))
    assert client.scope == "memory:read memory:admin"


def test_the_digest_is_not_in_the_repr():
    (client,) = _parse(_entry())
    assert DIGEST not in repr(client)
    assert DIGEST not in str(client)


# ---------------------------------------------------------------- refused: shape


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("not json", "is not valid JSON"),
        ('[{"client_id": ', "is not valid JSON"),
        ('{"client_id": "x"}', "must be a JSON array"),
        ('"text"', "must be a JSON array"),
        ("[1]", "entry 1 is not a JSON object"),
        ('[["client_id"]]', "entry 1 is not a JSON object"),
    ],
)
def test_malformed_values_are_refused(raw, expected):
    with pytest.raises(ValueError, match=expected):
        parse_deployment_clients(raw)


@pytest.mark.parametrize(
    "missing", ["client_id", "client_name", "redirect_uris", "client_secret_sha256"]
)
def test_a_half_defined_client_is_refused(missing):
    message = _refused(_entry(**{missing: _DROP}))
    assert "entry 1 is missing required key(s)" in message
    assert missing in message


def test_a_clear_secret_is_refused_by_key_name_and_not_echoed():
    clear = secrets.token_urlsafe(32)
    message = _refused(_entry(client_secret=clear))
    assert "has unknown key(s): client_secret" in message
    assert clear not in message


def test_an_odd_unknown_key_is_not_echoed():
    odd = "s3cr3t value pasted as a key"
    message = _refused(_entry(**{odd: 1}))
    assert "unknown key(s): an unnamed key" in message
    assert odd not in message


# ---------------------------------------------------------------- refused: client_id


@pytest.mark.parametrize(
    "client_id",
    [
        "ab",
        "a" * 49,
        "-starts-with-dash",
        ".dot",
        "has space",
        "slash/id",
        "colon:id",
        "ünicode",
        "oauth_generated",
        "OAUTH_generated",
        "",
        12345,
        None,
    ],
)
def test_bad_client_ids_are_refused(client_id):
    assert "invalid 'client_id'" in _refused(_entry(client_id=client_id))


@pytest.mark.parametrize("second", ["example-connector", "Example-Connector"])
def test_a_duplicate_client_id_is_refused(second):
    message = _refused(_entry(), _entry(client_id=second))
    assert "entry 2 has the same 'client_id' as entry 1" in message


# ---------------------------------------------------------------- refused: client_name


@pytest.mark.parametrize("name", ["", "   ", "x" * 101, "tab\tname", "nul\x00", "rtl‮", 7])
def test_bad_client_names_are_refused(name):
    assert "invalid 'client_name'" in _refused(_entry(client_name=name))


# ---------------------------------------------------------------- refused: redirect_uris


@pytest.mark.parametrize(
    "uris",
    [
        [],
        CALLBACK,
        [f"https://client.example/cb{i}" for i in range(11)],
        ["http://client.example/callback"],
        ["HTTPS://client.example/callback"],
        ["https://"],
        ["https:///callback"],
        ["https://:443/callback"],
        ["https://user@client.example/callback"],
        ["https://user:pw@client.example/callback"],
        ["https://client.example/callback#frag"],
        ["https://client.example/callback#"],
        ["*"],
        ["https://client.example/*"],
        ["https://*.client.example/callback"],
        ["https://client.example/call back"],
        [" https://client.example/callback"],
        ["https://client.example/callback\n"],
        ["https://client.example/café"],
        ["https://client.example\\callback"],
        ["https://client.example/" + "a" * 512],
        ["https://client.example:notaport/cb"],
        ["https://client.example:99999/cb"],
        ["https://client.example:0/cb"],
        [CALLBACK, CALLBACK],
        [None],
        [42],
    ],
)
def test_bad_redirect_uris_are_refused(uris):
    assert "invalid 'redirect_uris'" in _refused(_entry(redirect_uris=uris))


def test_a_redirect_uri_error_names_the_item_not_the_value():
    hidden = "https://client.example/hidden-path-value#x"
    message = _refused(_entry(redirect_uris=[CALLBACK, hidden]))
    assert "entry 1 has an invalid 'redirect_uris' item 2" in message
    assert "hidden-path-value" not in message


# ---------------------------------------------------------------- refused: method


@pytest.mark.parametrize(
    "method", ["none", "private_key_jwt", "client_secret_jwt", "CLIENT_SECRET_POST", "", None]
)
def test_other_auth_methods_are_refused(method):
    message = _refused(_entry(token_endpoint_auth_method=method))
    assert "invalid 'token_endpoint_auth_method'" in message


# ---------------------------------------------------------------- refused: digest


@pytest.mark.parametrize(
    "digest",
    [
        DIGEST[:-1],
        DIGEST + "0",
        DIGEST.upper(),
        "g" * 64,
        hashlib.sha256(b"").hexdigest(),
        "",
        None,
        64,
    ],
)
def test_bad_digests_are_refused(digest):
    assert "invalid 'client_secret_sha256'" in _refused(_entry(client_secret_sha256=digest))


def test_a_secret_pasted_as_the_digest_is_not_echoed():
    clear = secrets.token_urlsafe(32)
    message = _refused(_entry(client_secret_sha256=clear))
    assert "invalid 'client_secret_sha256'" in message
    assert clear not in message


# ---------------------------------------------------------------- refused: scope


@pytest.mark.parametrize(
    "scope",
    [
        "",
        "   ",
        "memory:read profile",
        "openid offline_access",
        "memory:read memory:read",
        "MEMORY:READ",
        ["memory:read"],
    ],
)
def test_bad_scopes_are_refused(scope):
    assert "invalid 'scope'" in _refused(_entry(scope=scope))


# ---------------------------------------------------------------- through Settings


def test_settings_refuse_through_the_environment_without_echoing(monkeypatch):
    clear = secrets.token_urlsafe(32)
    monkeypatch.setenv(ENV, json.dumps([_entry(), _entry(client_id="other-client", x=clear)]))
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    message = str(excinfo.value)
    assert "oauth_deployment_clients" in message
    assert "entry 2 has unknown key(s): x" in message
    assert clear not in message
    assert DIGEST not in message


def test_settings_refuse_a_half_defined_client(monkeypatch):
    monkeypatch.setenv(ENV, json.dumps([_entry(client_secret_sha256=_DROP)]))
    with pytest.raises(ValidationError, match="missing required key"):
        Settings(_env_file=None)
