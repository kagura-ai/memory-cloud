"""The Basic challenges of the OAuth endpoints of an additional host profile (#3427).

The realm is the name the challenge of the MCP endpoint has there. The challenges of the
default profile are recorded in ``tests/api/test_profile_texts_default_pins.py``.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

import config.settings as config_settings
import mcp_server.transport as transport
from api.main import app
from api.routes import oauth as oauth_routes
from models.auth import OAuth2Client
from tests.api.test_oauth_revoke_introspect import (
    CONFIDENTIAL,
    PUBLIC_A,
    _basic,
    db_factory,  # noqa: F401 - a fixture
)
from tests.api.test_profile_texts_default_pins import (
    ENDPOINT_REFUSALS,
    HOST,
    OAUTH,
    TOKEN_FORM,
    TOKEN_REFUSALS,
)
from tests.auth._host_profiles import use_profiles
from tests.auth.test_oauth_surface_table import SPLIT

ISSUER_HOST = "www.second.example.org"
#: ``display_name`` -> the realm; one a quoted ASCII value cannot hold gives the host.
REALMS = {
    "": "second.example.org",
    "Second Notes": "Second Notes",
    'The "second" one': "second.example.org",
    "Second\\": "second.example.org",
    "第二のノート": "second.example.org",
}
NAMES = pytest.mark.parametrize(
    ("name", "realm"), REALMS.items(), ids=["none", "plain", "quote", "backslash", "japanese"]
)


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch, db_factory: Any) -> Any:  # noqa: F811
    """POST on ``host``; each client exists on both profiles, one at a time."""
    monkeypatch.setattr(config_settings.get_settings(), "mcp_public_domains_enabled", False)
    monkeypatch.setattr(oauth_routes, "get_sync_session", db_factory)

    def post(endpoint: str, host: str, form: dict[str, str], headers: dict[str, str]) -> Any:
        with db_factory() as db:
            db.execute(update(OAuth2Client).values(host_profile=None if host == HOST else "second"))
            db.commit()
        return TestClient(app, base_url=f"https://{host}").post(
            f"{OAUTH}/{endpoint}", data=form, headers=headers
        )

    return post


def _without_challenge(answer: Any) -> tuple[Any, ...]:
    headers = {k: v for k, v in answer.headers.items() if k != "www-authenticate"}
    return answer.status_code, headers, answer.content


CASES = [
    *(
        (endpoint, *case[:2])
        for endpoint in ("revoke", "introspect")
        for case in ENDPOINT_REFUSALS.values()
    ),
    ("introspect", {"client_id": PUBLIC_A}, {}),
]


@NAMES
def test_revocation_and_introspection(ask: Any, monkeypatch, name: str, realm: str) -> None:
    use_profiles(monkeypatch, replace(SPLIT, display_name=name))
    for endpoint, form, headers in CASES:
        sent = {"token": "t", **form}
        here = ask(endpoint, ISSUER_HOST, sent, headers)
        assert here.status_code == 401
        assert here.headers["www-authenticate"] == f'Basic realm="{realm}"'
        assert here.headers["cache-control"] == "no-store"
        assert here.json()["error"] == "invalid_client"
        assert _without_challenge(here) == _without_challenge(ask(endpoint, HOST, sent, headers))


@NAMES
@pytest.mark.parametrize("case", TOKEN_REFUSALS)
def test_the_token_endpoint(ask: Any, monkeypatch, case: str, name: str, realm: str) -> None:
    use_profiles(monkeypatch, replace(SPLIT, display_name=name))
    headers, description = TOKEN_REFUSALS[case]
    here = ask("token", ISSUER_HOST, TOKEN_FORM, headers)
    assert here.headers.get_list("www-authenticate") == [
        f'Basic realm="{realm}", error="invalid_client", error_description="{description}"'
    ]
    assert here.headers["www-authenticate"].isascii()
    assert _without_challenge(here) == _without_challenge(ask("token", HOST, TOKEN_FORM, headers))


def test_a_refusal_without_a_challenge_gets_none(ask: Any, monkeypatch) -> None:
    use_profiles(monkeypatch, SPLIT)
    form = {**TOKEN_FORM, "client_id": "no-such-client", "client_secret": "wrong"}
    answer = ask("token", ISSUER_HOST, form, {})
    assert (answer.status_code, answer.json()["error"]) == (400, "invalid_client")
    assert "www-authenticate" not in answer.headers


def test_an_accepted_client_gets_no_challenge(ask: Any, monkeypatch) -> None:
    use_profiles(monkeypatch, SPLIT)
    answer = ask("revoke", ISSUER_HOST, {"token": "t", "client_id": PUBLIC_A}, {})
    assert answer.status_code == 200
    assert "www-authenticate" not in answer.headers


@NAMES
def test_it_is_the_realm_of_the_mcp_endpoint(ask: Any, monkeypatch, name: str, realm: str) -> None:
    use_profiles(monkeypatch, replace(SPLIT, display_name=name))
    answer = ask("revoke", ISSUER_HOST, {"token": "t"}, _basic(CONFIDENTIAL, "wrong"))
    assert answer.headers["www-authenticate"] == f'Basic realm="{realm}"'
    challenge = transport._bearer_challenge(host_profile="second").decode("ascii")
    assert challenge.startswith(f'Bearer realm="{realm}", ')
