"""The deployment-client rule on OAuth2Client's checks (#3262).

A marked system row is checked against its settings entry only; a marked row
without an entry, an entry's id on an unmarked row, and a marked row with an
owner or a workspace fail every check; an ordinary row with nothing
configured keeps today's results.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from types import SimpleNamespace

import pytest
from authlib.oauth2.rfc6749.errors import InvalidGrantError, InvalidScopeError

from auth.deployment_clients import (
    DEPLOYMENT_PROVIDER,
    DEPLOYMENT_SECRET_PLACEHOLDER,
    deployment_check,
    is_deployment_system_row,
)
from auth.oauth2_server import deployment_scope_cap
from auth.oauth_scope import client_registered_scope
from config.settings import get_settings
from models.auth import OAuth2Client

CALLBACK = "https://client.example/callback"
SECRET = secrets.token_urlsafe(32)
CLIENT_ID = "example-connector"


def _configure(monkeypatch, *entries: dict) -> None:
    monkeypatch.setattr(get_settings(), "oauth_deployment_clients", json.dumps(list(entries)))


def _entry(**overrides) -> dict:
    entry = {
        "client_id": CLIENT_ID,
        "client_name": "Example Connector",
        "redirect_uris": [CALLBACK],
        "client_secret_sha256": hashlib.sha256(SECRET.encode()).hexdigest(),
    }
    entry.update(overrides)
    return entry


def _row(**overrides) -> OAuth2Client:
    values = {
        "client_id": CLIENT_ID,
        "client_secret_hash": DEPLOYMENT_SECRET_PLACEHOLDER,
        "client_name": "Example Connector",
        "owner_id": None,
        "workspace_id": None,
        "redirect_uris": [CALLBACK],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "openid memory:read memory:write memory:delete offline_access",
        "token_endpoint_auth_method": "client_secret_post",
        "provider": DEPLOYMENT_PROVIDER,
    }
    values.update(overrides)
    return OAuth2Client(**values)


@pytest.fixture(autouse=True)
def _nothing_configured(monkeypatch):
    _configure(monkeypatch)


# ------------------------------------------------------------- the deployment client


def test_the_right_secret_is_accepted_and_others_are_not(monkeypatch):
    _configure(monkeypatch, _entry())
    row = _row()
    assert row.check_client_secret(SECRET)
    assert not row.check_client_secret("not-the-secret")
    assert not row.check_client_secret("")
    # The placeholder in the row is never a secret's digest, nor a secret.
    assert not row.check_client_secret(DEPLOYMENT_SECRET_PLACEHOLDER)


def test_a_row_hash_cannot_loosen_the_secret_check(monkeypatch):
    """A row whose stored hash were a digest (hand-edited) still answers to the
    settings entry only."""
    _configure(monkeypatch, _entry())
    other = "a-secret-written-into-the-row"
    row = _row(client_secret_hash=hashlib.sha256(other.encode()).hexdigest())
    assert not row.check_client_secret(other)
    assert row.check_client_secret(SECRET)


def test_a_new_digest_takes_effect_without_a_row_change(monkeypatch):
    _configure(monkeypatch, _entry())
    row = _row()
    rotated = secrets.token_urlsafe(32)
    _configure(
        monkeypatch, _entry(client_secret_sha256=hashlib.sha256(rotated.encode()).hexdigest())
    )
    assert row.check_client_secret(rotated)
    assert not row.check_client_secret(SECRET)


def test_the_exact_redirect_uri_is_accepted(monkeypatch):
    _configure(monkeypatch, _entry(redirect_uris=[CALLBACK, "https://client.example/second"]))
    row = _row(redirect_uris=[])
    assert row.check_redirect_uri(CALLBACK)
    assert row.check_redirect_uri("https://client.example/second")
    assert row.get_default_redirect_uri() == CALLBACK


@pytest.mark.parametrize(
    "near_miss",
    [
        CALLBACK + "/",
        CALLBACK + "/extra",
        CALLBACK + "?x=1",
        CALLBACK + "?",
        CALLBACK + "#frag",
        "https://client.example/callbacks",
        "https://client.example/call",
        "https://client.example/Callback",
        "https://CLIENT.example/callback",
        "HTTPS://client.example/callback",
        "http://client.example/callback",
        "https://client.example:443/callback",
        "https://client.example:8443/callback",
        "https://other.example/callback",
        "https://evil.client.example/callback",
        "https://client.example.evil/callback",
        "https://user@client.example/callback",
        "https://client.example/*",
        "*",
        "",
    ],
)
def test_near_miss_redirect_uris_are_refused(monkeypatch, near_miss):
    _configure(monkeypatch, _entry())
    # Even a row whose stored URIs were a wildcard does not widen the match.
    row = _row(redirect_uris=["https://client.example/*", "http://127.0.0.1/cb"])
    assert not row.check_redirect_uri(near_miss)


def test_loopback_relaxation_never_applies(monkeypatch):
    loopback = "https://127.0.0.1/cb"
    _configure(monkeypatch, _entry(redirect_uris=[loopback]))
    row = _row()
    assert row.check_redirect_uri(loopback)
    assert not row.check_redirect_uri("https://127.0.0.1:8123/cb")
    assert not row.check_redirect_uri("http://127.0.0.1/cb")


@pytest.mark.parametrize("configured", ["client_secret_post", "client_secret_basic"])
def test_only_the_configured_method_is_accepted(monkeypatch, configured):
    other = {"client_secret_post": "client_secret_basic"}.get(configured, "client_secret_post")
    _configure(monkeypatch, _entry(token_endpoint_auth_method=configured))
    # The row's copy says something else; the settings decide.
    row = _row(token_endpoint_auth_method="none")
    assert row.check_token_endpoint_auth_method(configured)
    assert not row.check_token_endpoint_auth_method(other)
    assert not row.check_token_endpoint_auth_method("none")
    for endpoint in ("token", "revocation", "introspection"):
        assert row.check_endpoint_auth_method(configured, endpoint)
        assert not row.check_endpoint_auth_method(other, endpoint)
        assert not row.check_endpoint_auth_method("none", endpoint)
    assert not row.is_public_client()


def test_grant_and_response_types_are_fixed(monkeypatch):
    _configure(monkeypatch, _entry())
    row = _row(
        grant_types=["authorization_code", "refresh_token", "client_credentials"],
        response_types=["code", "token"],
    )
    assert row.check_grant_type("authorization_code")
    assert row.check_grant_type("refresh_token")
    assert not row.check_grant_type("client_credentials")
    assert not row.check_grant_type("urn:ietf:params:oauth:grant-type:device_code")
    assert row.check_response_type("code")
    assert not row.check_response_type("token")


def test_the_scope_comes_from_the_settings(monkeypatch):
    _configure(monkeypatch, _entry(scope="memory:read offline_access"))
    row = _row(scope="memory:read memory:write memory:admin")
    assert row.get_allowed_scope("memory:read memory:admin") == "memory:read"
    # The rule the authorize, consent and device paths call reads it too.
    assert client_registered_scope(row) == "memory:read offline_access"
    # Today's rule: no grantable memory scope requested -> the registered one.
    assert row.get_allowed_scope("memory:write memory:admin") == "memory:read offline_access"


def test_a_token_from_a_grant_keeps_only_the_entry_scope(monkeypatch):
    """A code exchange or refresh after the entry narrowed keeps what is left."""
    _configure(monkeypatch, _entry(scope="openid memory:read"))
    row = _row()
    grant = "openid memory:read memory:write memory:delete offline_access"
    assert deployment_scope_cap(row, grant, requested=False) == "openid memory:read"
    assert deployment_scope_cap(row, "memory:read", requested=True) == "memory:read"
    with pytest.raises(InvalidScopeError):
        deployment_scope_cap(row, "memory:write memory:delete", requested=True)
    with pytest.raises(InvalidGrantError):
        deployment_scope_cap(row, "openid memory:write offline_access", requested=False)


@pytest.mark.parametrize("configured", [True, False])
def test_an_ordinary_client_token_scope_is_not_capped(monkeypatch, configured):
    if configured:
        _configure(monkeypatch, _entry(scope="memory:read"))
    row = _ordinary()
    assert deployment_scope_cap(row, "memory:read memory:write", requested=False) is None
    assert deployment_scope_cap(row, "memory:write", requested=True) is None


# ------------------------------------------------------------- refused rows


def _assert_refuses_everything(row: OAuth2Client) -> None:
    gate = deployment_check(row)
    assert gate.governed and gate.entry is None
    assert not row.check_client_secret(SECRET)
    assert not row.check_redirect_uri(CALLBACK)
    assert row.get_default_redirect_uri() is None
    assert not row.check_token_endpoint_auth_method("client_secret_post")
    assert not row.check_endpoint_auth_method("client_secret_post", "revocation")
    assert not row.check_grant_type("authorization_code")
    assert not row.check_grant_type("refresh_token")
    assert not row.check_response_type("code")
    assert row.get_allowed_scope("memory:read") is None
    assert client_registered_scope(row) == ""
    assert not row.is_public_client()


def test_a_marked_row_without_an_entry_fails_every_check(monkeypatch):
    _configure(monkeypatch, _entry(client_id="another-client"))
    _assert_refuses_everything(_row())


def test_a_marked_row_with_nothing_configured_fails_every_check():
    _assert_refuses_everything(_row())


def test_an_unmarked_row_with_a_configured_id_fails_every_check(monkeypatch):
    _configure(monkeypatch, _entry())
    digest = hashlib.sha256(SECRET.encode()).hexdigest()
    for provider in ("custom", "claude", "chatgpt"):
        for method in ("client_secret_post", "none"):
            _assert_refuses_everything(
                _row(
                    provider=provider, client_secret_hash=digest, token_endpoint_auth_method=method
                )
            )


@pytest.mark.parametrize("overrides", [{"owner_id": "user-1"}, {"workspace_id": uuid.uuid4()}])
def test_a_marked_row_with_an_owner_or_workspace_fails_every_check(monkeypatch, overrides):
    _configure(monkeypatch, _entry())
    _assert_refuses_everything(_row(**overrides))


def test_an_entry_matches_by_exact_id(monkeypatch):
    _configure(monkeypatch, _entry())
    _assert_refuses_everything(_row(client_id=CLIENT_ID.upper()))


# ------------------------------------------------------------- ordinary rows unchanged


def _ordinary(**overrides) -> OAuth2Client:
    secret_hash = hashlib.sha256(b"ordinary-secret").hexdigest()
    values = {
        "client_id": "oauth_ordinary",
        "client_secret_hash": secret_hash,
        "client_name": "Ordinary",
        "owner_id": "user-1",
        "redirect_uris": ["https://app.example/cb", "https://app.example/connectors/*"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "memory:read memory:write",
        "token_endpoint_auth_method": "client_secret_basic",
        "provider": "custom",
    }
    values.update(overrides)
    return OAuth2Client(**values)


@pytest.mark.parametrize("configured", [False, True])
def test_an_ordinary_row_keeps_todays_results(monkeypatch, configured):
    """With or without a deployment client configured, an ordinary row
    answers exactly as before."""
    if configured:
        _configure(monkeypatch, _entry())
    row = _ordinary()
    assert deployment_check(row).governed is False
    assert row.check_client_secret("ordinary-secret")
    assert not row.check_client_secret("other")
    assert row.check_redirect_uri("https://app.example/cb")
    assert row.check_redirect_uri("https://app.example/connectors/abc")
    assert not row.check_redirect_uri("https://app.example/cb/")
    assert row.get_default_redirect_uri() == "https://app.example/cb"
    assert row.check_token_endpoint_auth_method("client_secret_basic")
    assert not row.check_token_endpoint_auth_method("client_secret_post")
    assert row.check_endpoint_auth_method("client_secret_basic", "revocation")
    assert row.check_grant_type("refresh_token")
    assert not row.check_grant_type("client_credentials")
    assert row.check_response_type("code")
    assert row.get_allowed_scope("memory:read") == "memory:read"
    assert not row.is_public_client()

    loopback = _ordinary(
        owner_id=None,
        client_secret_hash="",
        redirect_uris=["http://127.0.0.1/callback"],
        token_endpoint_auth_method="none",
        provider="codex",
    )
    assert loopback.check_redirect_uri("http://127.0.0.1:53682/callback")
    assert loopback.is_public_client()
    assert loopback.check_token_endpoint_auth_method("none")


# ------------------------------------------------------- the stored system row (#3381)


def test_a_system_row_is_marked_ownerless_and_workspaceless(monkeypatch):
    """The stored columns decide; the answer is the same with and without the
    settings entry."""
    assert is_deployment_system_row(_row()) is True
    _configure(monkeypatch, _entry())
    assert is_deployment_system_row(_row()) is True


@pytest.mark.parametrize("columns", [{"owner_id": "user-1"}, {"workspace_id": uuid.uuid4()}])
def test_a_marked_row_with_an_owner_or_workspace_is_no_system_row(columns):
    assert is_deployment_system_row(_row(**columns)) is False


@pytest.mark.parametrize("provider", ["custom", "operator_registered", "example"])
def test_an_unmarked_row_is_no_system_row(monkeypatch, provider):
    assert is_deployment_system_row(_row(provider=provider)) is False
    _configure(monkeypatch, _entry())
    assert is_deployment_system_row(_row(provider=provider)) is False


def test_an_object_without_the_columns_is_no_system_row():
    assert is_deployment_system_row(SimpleNamespace(provider=DEPLOYMENT_PROVIDER)) is False
    assert is_deployment_system_row(object()) is False
