"""The digest of what a consent page shows of a client (#3413)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from auth.deployment_clients import DEPLOYMENT_PROVIDER, DEPLOYMENT_SECRET_PLACEHOLDER
from config.settings import get_settings
from models.auth import OAuth2Client
from services.oauth_client_state import client_state_digest
from utils.datetime import utcnow

CLIENT_ID = "example-connector"
CALLBACK = "https://client.example.test/callback"
OTHER = "https://client.example.test/other"
SECRET = "a" * 64

ROW: dict[str, Any] = {
    "client_id": CLIENT_ID,
    "client_name": "Example Connector",
    "client_secret_hash": SECRET,
    "redirect_uris": [CALLBACK],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "scope": "memory:read memory:write",
    "token_endpoint_auth_method": "client_secret_post",
    "provider": "custom",
}
ENTRY: dict[str, Any] = {
    "client_id": CLIENT_ID,
    "client_name": "Example Connector",
    "redirect_uris": [CALLBACK],
    "token_endpoint_auth_method": "client_secret_post",
    "client_secret_sha256": SECRET,
    "scope": "memory:read memory:write",
}
DEPLOYED = {"provider": DEPLOYMENT_PROVIDER, "client_secret_hash": DEPLOYMENT_SECRET_PLACEHOLDER}


@pytest.fixture(autouse=True)
def _nothing_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)


def _configure(monkeypatch: pytest.MonkeyPatch, *entries: dict[str, Any]) -> None:
    monkeypatch.setattr(get_settings(), "oauth_deployment_clients", json.dumps(list(entries)))


def _digest(**columns: Any) -> str:
    return client_state_digest(OAuth2Client(**{**ROW, **columns}))


def test_the_same_state_gives_the_same_digest() -> None:
    assert _digest() == _digest()
    assert len(_digest()) == 64


@pytest.mark.parametrize(
    "change",
    [
        {"client_name": "Another Connector"},
        {"redirect_uris": [CALLBACK, OTHER]},
        {"scope": "memory:read"},
        {"token_endpoint_auth_method": "client_secret_basic"},
        {"client_secret_hash": "b" * 64},
    ],
    ids=lambda change: next(iter(change)),
)
def test_each_value_of_a_stored_client_counts(change: dict[str, Any]) -> None:
    assert _digest(**change) != _digest()


@pytest.mark.parametrize(
    "change",
    [
        {"redirect_uris": [CALLBACK, OTHER]},
        {"scope": "memory:read"},
        {"token_endpoint_auth_method": "client_secret_basic"},
        {"client_secret_sha256": "b" * 64},
    ],
    ids=lambda change: next(iter(change)),
)
def test_the_values_of_a_configured_client_are_those_of_its_entry(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    _configure(monkeypatch, ENTRY)
    before = _digest(**DEPLOYED)
    (key,) = change
    if key != "client_secret_sha256":  # the row holds no digest of its own
        assert _digest(**DEPLOYED, **change) == before
    _configure(monkeypatch, {**ENTRY, **change})
    assert _digest(**DEPLOYED) != before


def test_the_name_of_a_configured_client_is_that_of_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, ENTRY)
    before = _digest(**DEPLOYED)
    _configure(monkeypatch, {**ENTRY, "client_name": "Another Connector"})
    assert _digest(**DEPLOYED) == before
    assert _digest(**DEPLOYED, client_name="Another Connector") != before


@pytest.mark.parametrize(
    "change",
    [
        {"updated_at": utcnow()},
        {"hidden_at": utcnow()},
        {"grant_types": ["authorization_code"]},
    ],
    ids=lambda change: next(iter(change)),
)
def test_other_columns_do_not_count(change: dict[str, Any]) -> None:
    assert _digest(**change) == _digest()


def test_the_order_of_the_redirect_uris_counts() -> None:
    assert _digest(redirect_uris=[CALLBACK, OTHER]) != _digest(redirect_uris=[OTHER, CALLBACK])


def test_a_value_moved_to_its_neighbour_counts() -> None:
    assert _digest(scope="a", token_endpoint_auth_method="bc") != _digest(
        scope="ab", token_endpoint_auth_method="c"
    )
    assert _digest(redirect_uris=["a", "b"]) != _digest(redirect_uris=["a,b"])
    assert _digest(client_name='x",["a"]', redirect_uris=[]) != _digest(
        client_name="x", redirect_uris=["a"]
    )


def test_a_client_that_passes_no_check_has_no_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    # A marked row without an entry, and an entry over a row that is not marked.
    assert _digest(**DEPLOYED) == ""
    _configure(monkeypatch, ENTRY)
    assert _digest() == ""
