"""The rules of an operator's registration entry, and the built-in list (#3298)."""

from __future__ import annotations

import pytest

from api.routes import oauth
from auth.google_connected_apps import GOOGLE_CONNECTED_APPS_PROVIDER, keeps_refresh_token
from auth.oauth_registration_clients import (
    OPERATOR_REGISTERED_PROVIDER,
    registration_client_name_key,
    registration_client_name_problem,
    registration_redirect_uri_problem,
)
from config.settings import get_settings
from models.auth import OAuth2AuthorizationCode, OAuth2Client
from models.oauth_registration_client import OAuthRegistrationClientUri


@pytest.mark.parametrize(
    "uri",
    [
        "https://client.example.com/callback",
        "https://client.example.com/callback/",
        "https://client.example.com",
        "https://client.example.com:8443/callback",
        "https://client.example.com/callback?tenant=a%20b&x=1",
        "https://xn--fsq.example.com/cb",
        "https://client.example.com/" + "a" * (512 - len("https://client.example.com/")),
    ],
)
def test_accepted_redirect_uris(uri: str) -> None:
    assert registration_redirect_uri_problem(uri) is None


@pytest.mark.parametrize(
    "uri",
    [
        "",
        "client.example.com/cb",
        "http://client.example.com/cb",
        "HTTPS://client.example.com/cb",
        "cursor://client.example.com/cb",
        "https://",
        "https:///cb",
        "https://user@client.example.com/cb",
        "https://user:pass@client.example.com/cb",
        "https://@client.example.com/cb",
        "https://client.example.com/cb#part",
        "https://client.example.com/cb#",
        "https://client.example.com/*",
        "https://*.example.com/cb",
        "https://client.example.com/a b",
        " https://client.example.com/cb",
        "https://client.example.com/cb\n",
        "https://client.example.com/cb\t",
        "https://client.example.com/\x00cb",
        "https://client.example.com/\x7f",
        "https://client.example.com\\cb",
        "https://client.example.com/\u30b3",
        "https://client.example.com/{id}",
        "https://client.example.com/%zz",
        "https://client.example.com:/cb",
        "https://client.example.com:0/cb",
        "https://client.example.com:70000/cb",
        "https://client.example.com:abc/cb",
        "https://client.example.com./cb",
        "https://client..example.com/cb",
        "https://-client.example.com/cb",
        "https://client_a.example.com/cb",
        "https://localhost/cb",
        "https://192.0.2.1/cb",
        "https://[2001:db8::1]/cb",
        "https://" + "a" * 64 + ".example.com/cb",
        "https://" + "a." * 126 + "example.com/cb",
        "https://client.example.com/" + "a" * 512,
    ],
)
def test_refused_redirect_uris(uri: str) -> None:
    problem = registration_redirect_uri_problem(uri)
    assert problem is not None
    assert not uri or uri not in problem


def test_the_uri_bound_fits_the_columns_that_store_it() -> None:
    for column in (
        OAuthRegistrationClientUri.__table__.c.redirect_uri,
        OAuth2AuthorizationCode.__table__.c.redirect_uri,
    ):
        assert column.type.length == 512


@pytest.mark.parametrize(
    "other", ["example app", "EXAMPLE APP", "Example  App", "\uff25xample App", "Example\u3000App"]
)
def test_names_that_are_one_name(other: str) -> None:
    assert registration_client_name_key(other) == registration_client_name_key("Example App")


@pytest.mark.parametrize(
    "name", ["Example App", "\u4f8b App", "\u4f8b", "Caf\u00e9 (beta) #2", "7"]
)
def test_accepted_names(name: str) -> None:
    assert registration_client_name_problem(name) is None


@pytest.mark.parametrize(
    "name",
    [
        "a\x00b",
        "a\nb",
        "a\u200bb",
        "a\u202eb",
        "a\u00a0b",
        "\ufdfa" * 10,  # 18 characters each once normalised
        "",
        "--- !",
        "\u2800",
        "\u3164",
        "\uffa0 \u115f",
    ],
)
def test_refused_names(name: str) -> None:
    assert registration_client_name_problem(name) is not None


@pytest.mark.parametrize(
    "name",
    [
        "claude",
        "Claude",
        "CHATGPT",
        "Hermes Agent",
        "muse",
        "Google Connected Apps",
        "google_connected_apps",
        "custom",
        "deployment",
        OPERATOR_REGISTERED_PROVIDER,
    ],
)
def test_reserved_names(name: str) -> None:
    assert oauth.is_reserved_client_name(name)


def test_a_name_that_only_contains_a_builtin_name_is_free() -> None:
    assert not oauth.is_reserved_client_name("Claude directory")


def test_the_provider_value_is_no_builtin_and_cannot_be_sent() -> None:
    assert OPERATOR_REGISTERED_PROVIDER not in oauth._DCR_ALLOWED_PROVIDERS
    assert len(OPERATOR_REGISTERED_PROVIDER) <= OAuth2Client.__table__.c.provider.type.length
    with pytest.raises(ValueError):
        oauth.OAuth2ClientCreateRequest(
            client_name="x",
            redirect_uris=["https://client.example.com/cb"],
            provider=OPERATOR_REGISTERED_PROVIDER,
        )
    client = OAuth2Client(
        provider=OPERATOR_REGISTERED_PROVIDER,
        redirect_uris=["https://client.example.com/cb"],
        grant_types=["authorization_code", "refresh_token"],
    )
    assert keeps_refresh_token(client) is False


def test_the_builtin_list_is_what_registration_matches(monkeypatch) -> None:
    listed = "https://oauth-redirect.googleusercontent.com/r/example-app"
    monkeypatch.setattr(get_settings(), "google_connected_apps_redirect_uris", listed)
    clients = {client.name: client for client in oauth.builtin_registration_clients()}

    assert tuple(clients) == oauth._DCR_ALLOWED_PROVIDERS
    assert clients[GOOGLE_CONNECTED_APPS_PROVIDER].redirect_uris == (listed,)
    assert clients["muse"].redirect_uris == oauth._PROVIDER_EXACT_URIS["muse"]
    assert clients["muse"].rule is None
    assert clients["gemini"].redirect_uris == ()
    assert set(oauth._NATIVE_SCHEME_EXACT_URIS) == set(clients["cursor"].redirect_uris)
    for client in clients.values():
        assert client.redirect_uris or client.rule
        for uri in client.redirect_uris:
            assert oauth.is_builtin_redirect_uri(uri)
    for provider, hostnames in oauth._PROVIDER_HOSTNAMES.items():
        assert all(name in (clients[provider].rule or "") for name in hostnames)

    monkeypatch.setattr(get_settings(), "google_connected_apps_redirect_uris", "")
    clients = {client.name: client for client in oauth.builtin_registration_clients()}
    assert clients[GOOGLE_CONNECTED_APPS_PROVIDER].redirect_uris == ()
    assert not oauth.is_builtin_redirect_uri(listed)
