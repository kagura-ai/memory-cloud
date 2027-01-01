"""What the authorize pages of the default host profile answer, recorded (#3412).

Each page is compared whole: its status, its headers and the digest of its body, in
both languages, with no ``HOST_PROFILES`` entry and with a listed one. The literals
are never edited to follow a change.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routes import oauth as oauth_routes
from auth.consent_csrf import consent_csrf_token
from models.auth import OAuth2Client, User
from tests.auth._host_profiles import LISTED, use_profiles

PATH = "/api/v1/oauth/authorize"
WEB = "https://app.example/cb"
LOOPBACK = "http://localhost:4321/callback"
FOREIGN = "https://elsewhere.example/cb"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
SESSION = "session-of-the-pins"
CONTEXT = "00000000-0000-0000-0000-000000000001"
GROUPS = [{"workspace": "Team <One>", "contexts": [{"id": CONTEXT, "name": "alpha & co"}]}]

STATES: dict[str, tuple[Any, ...]] = {"empty": (), "listed": (LISTED,)}


def _client(redirect_uri: str) -> OAuth2Client:
    return OAuth2Client(
        client_id="test",
        client_name="Some <App>",
        client_secret_hash="x",
        redirect_uris=[redirect_uri],
        scope="memory:read memory:write",
        token_endpoint_auth_method="none",
        grant_types=["authorization_code"],
        response_types=["code"],
    )


class Pages:
    """The application with the session, the rows and the grant replaced."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, locale: str) -> None:
        self._monkeypatch = monkeypatch
        self.groups: list[dict[str, Any]] = []
        self.first = False
        self.registered = WEB
        user = oauth_routes._OAuthUser(
            user_id="user-1", email="test@example.com", session_id=SESSION
        )

        def query(model: Any) -> MagicMock:
            rows = {OAuth2Client: _client(self.registered), User: MagicMock(locale=locale)}
            found = MagicMock()
            found.filter_by.return_value.first.return_value = rows[model]
            return found

        async def choices(_user_id: Any, _client_id: Any) -> tuple[list[dict[str, Any]], str]:
            return self.groups, ""

        def granted(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(location=f"{self.registered}?code=the-code&state=s")

        for name, stand_in in {
            "get_current_user_from_session": lambda _request: user,
            "get_sync_session": lambda: MagicMock(query=query),
            "consent_csrf_token": lambda _session_id: "the-csrf-token",
            "_consent_default_context_choices": choices,
            "_consent_is_first_authorization": lambda *_args: self.first,
            "_consent_is_new": lambda *_args: False,
            "_run_oauth_sync": granted,
            "_save_consent_default_context": AsyncMock(),
        }.items():
            monkeypatch.setattr(oauth_routes, name, stand_in)

    def _ask(self, method: str, redirect_uri: str, query: dict[str, str], **kwargs: Any) -> Any:
        params = {
            "response_type": "code",
            "client_id": "test",
            "redirect_uri": redirect_uri,
            "state": "s",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            **query,
        }
        client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
        return client.request(method, PATH, params=params, follow_redirects=False, **kwargs)

    def get(self, redirect_uri: str = WEB, **query: str) -> Any:
        return self._ask("GET", redirect_uri, query)

    def post(self, redirect_uri: str = WEB, csrf: str | None = None) -> Any:
        token = consent_csrf_token(SESSION) if csrf is None else csrf
        return self._ask("POST", redirect_uri, {}, data={"confirm": "yes", "csrf_token": token})


def _with_picker(pages: Pages) -> Any:
    pages.groups, pages.first = GROUPS, True
    return pages.get()


def _loopback(ask: Callable[[Pages], Any]) -> Callable[[Pages], Any]:
    def asked(pages: Pages) -> Any:
        pages.registered = LOOPBACK
        return ask(pages)

    return asked


CASES: dict[str, Callable[[Pages], Any]] = {
    "consent": lambda pages: pages.get(),
    "consent_with_picker": _with_picker,
    "consent_loopback": _loopback(lambda pages: pages.get(LOOPBACK)),
    "redirect_uri_get": lambda pages: pages.get(FOREIGN),
    "redirect_uri_post": lambda pages: pages.post(FOREIGN),
    "request_error": lambda pages: pages.get(resource="https://other.example/mcp"),
    "csrf_error": lambda pages: pages.post(csrf="wrong"),
    "loopback": _loopback(lambda pages: pages.post(LOOPBACK)),
}

#: (case, language) -> the status and the SHA-256 of the body.
EXPECTED: dict[tuple[str, str], tuple[int, str]] = {
    ("consent", "en"): (
        200,
        "5ed63eb65a845a3f3fd5711a5f0a98d206389b80cfcf44ac16c0723ee592c526",
    ),
    ("consent", "ja"): (
        200,
        "be5c2434f783c9bb0d38093c5e5842da39d8ed03351a876ddc711b496696538f",
    ),
    ("consent_with_picker", "en"): (
        200,
        "540e1616887bc79503d978d707cb32bb487a98e3252781c8886d8f8dddcb6e8e",
    ),
    ("consent_with_picker", "ja"): (
        200,
        "ee09fbe675148bb842cdcb44250f054d586d520b0bcfc93e2a561ce65c1732c6",
    ),
    ("consent_loopback", "en"): (
        200,
        "7b09e7a17f36096c6aa3f4e2c17d827b6a2f6d36c8e199706def89a389840c0c",
    ),
    ("consent_loopback", "ja"): (
        200,
        "18486081179d315d49dbeb5ecabc643b0b7ceec7c23596b8972bda82c7ec8f8e",
    ),
    ("redirect_uri_get", "en"): (
        400,
        "947fe136a74809958ad5180be3229141df1030129c219e77088a39c7f587dfeb",
    ),
    ("redirect_uri_get", "ja"): (
        400,
        "83230b6ee4683028b9764a020aa0a5ca07ed77f36164ef140157acba7b8cae45",
    ),
    ("redirect_uri_post", "en"): (
        400,
        "947fe136a74809958ad5180be3229141df1030129c219e77088a39c7f587dfeb",
    ),
    ("redirect_uri_post", "ja"): (
        400,
        "83230b6ee4683028b9764a020aa0a5ca07ed77f36164ef140157acba7b8cae45",
    ),
    ("request_error", "en"): (
        400,
        "f2e58e66aa0c3a6b705a1152f1128a1717d6f4e6272966d80de41274f7008b50",
    ),
    ("request_error", "ja"): (
        400,
        "7f6e4c1c52d502dca817c925ff0aaab646f03e6cbe44258941b6ea09937782fb",
    ),
    ("csrf_error", "en"): (
        400,
        "6ae4ae2e935e103a7cf45d0d3d89387bc9f22ca940334f4c6c389ea17f4ef6a9",
    ),
    ("csrf_error", "ja"): (
        400,
        "1c5f8697841aacc8e5485b1e8c7f343786c68b30b618c1962332faf55b9626da",
    ),
    ("loopback", "en"): (
        200,
        "c451d31e118d9d4006c113462acc39b55f7ed82445060828e1a8f5065b348c08",
    ),
    ("loopback", "ja"): (
        200,
        "d27f51dbb101f3e4c4864f006a82e975319cc0504c62afc07c40467e1df80f61",
    ),
}
#: Every header but ``content-length``: of the pages, and of the one with the callback URL.
HEADERS: dict[str, dict[str, str]] = {
    "page": {
        "content-type": "text/html; charset=utf-8",
        "cache-control": "no-store",
        "pragma": "no-cache",
        "x-frame-options": "DENY",
        "content-security-policy": "frame-ancestors 'none'",
        "vary": "Origin",
    },
    "loopback": {
        "content-type": "text/html; charset=utf-8",
        "cache-control": "no-store",
        "pragma": "no-cache",
        "referrer-policy": "no-referrer",
        "x-robots-tag": "noindex",
        "content-security-policy": (
            "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "vary": "Origin",
    },
}


def _headers(answer: Any) -> dict[str, str]:
    return {name: value for name, value in answer.headers.items() if name != "content-length"}


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("locale", ["en", "ja"])
@pytest.mark.parametrize("case", CASES)
def test_a_page_of_the_default_profile(monkeypatch, case: str, locale: str, state: str) -> None:
    use_profiles(monkeypatch, *STATES[state])
    answer = CASES[case](Pages(monkeypatch, locale))
    digest = hashlib.sha256(answer.content).hexdigest()
    assert (answer.status_code, digest) == EXPECTED[case, locale]
    assert _headers(answer) == HEADERS["loopback" if case == "loopback" else "page"]


@pytest.mark.parametrize("state", STATES)
def test_the_sign_in_redirect_of_the_default_profile(monkeypatch, state: str) -> None:
    use_profiles(monkeypatch, *STATES[state])
    monkeypatch.setenv("FRONTEND_URL", "https://memory.example.test/")
    client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
    answer = client.get(
        PATH,
        params={"client_id": "test", "redirect_uri": WEB, "state": "a+b&c"},
        follow_redirects=False,
    )
    assert answer.status_code == 307
    assert answer.content == b""
    assert answer.headers["location"] == (
        "https://memory.example.test/login?return_to=https%3A%2F%2Ftestserver%2Fapi%2Fv1%2Foauth"
        "%2Fauthorize%3Fclient_id%3Dtest%26redirect_uri%3Dhttps%253A%252F%252Fapp.example%252Fcb"
        "%26state%3Da%252Bb%2526c"
    )
