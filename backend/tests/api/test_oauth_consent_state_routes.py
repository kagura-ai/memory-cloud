"""The consent page and its answer, through the two authorize routes (#3413).

The page is read as a browser reads it: the address and the fields of its form
are what the answer sends. The rows are on SQLite; the statements and the
settings of a deployment are in
``tests/integration/test_oauth_consent_state_db.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from httpx import Response

from api.routes import oauth as oauth_routes
from auth.consent_csrf import consent_csrf_token
from auth.session import SESSION_COOKIE_NAME
from models.auth import OAuth2AuthorizationCode
from tests.auth._host_profiles import LISTED, use_profiles
from tests.auth._oauth_server_layer import (  # noqa: F401 - ``rows`` is a fixture
    CALLBACK,
    HOSTS,
    SCOPE,
    SESSION_ID,
    USER_ID,
    OAuthRows,
    client_id_of,
    rows,
)

PATH = "/api/v1/oauth/authorize"
CHALLENGE = "93LltLTApSQW4QkXWxfgakFBjwDLlkDjPm3wyRda9aM"
#: The states of a deployment: no entry, and one entry that is not enabled.
STATES = [pytest.param((), id="empty"), pytest.param((LISTED,), id="listed")]


class _Form(HTMLParser):
    """The forms of a page: the address and the hidden fields of each."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.forms: list[tuple[str, dict[str, str]]] = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        if tag == "form":
            self.forms.append((values["action"], {}))
        elif tag == "input" and self.forms:
            self.forms[-1][1][values["name"]] = values["value"]


@dataclass
class Page:
    """An open consent page."""

    action: str
    token: str
    html: str


@dataclass
class Browser:
    """One browser session and the account that is active on it."""

    oauth: OAuthRows
    user_id: str = USER_ID
    session_id: str = SESSION_ID
    app: FastAPI = field(default_factory=FastAPI)

    def __post_init__(self) -> None:
        self.app.include_router(oauth_routes.router, prefix="/api/v1")

        @self.app.middleware("http")
        async def signed_in(request: Request, call_next: Any) -> Any:
            request.state.user = {"user_id": self.user_id, "email": "user@example.test"}
            return await call_next(request)

    def ask(self, method: str, profile: str, url: str, **kwargs: Any) -> Response:
        client = TestClient(self.app, base_url=f"https://{HOSTS[profile]}")
        client.cookies.set(SESSION_COOKIE_NAME, self.session_id)
        return client.request(method, url, follow_redirects=False, **kwargs)

    def url(self, profile: str, **params: Any) -> str:
        query = {
            "response_type": "code",
            "client_id": client_id_of("web", profile),
            "redirect_uri": CALLBACK,
            "state": "client-state",
            "scope": SCOPE,
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            **params,
        }
        return f"{PATH}?{urlencode(query, doseq=True)}"

    def page(self, profile: str, **params: Any) -> Page:
        answer = self.ask("GET", profile, self.url(profile, **params))
        assert answer.status_code == 200, answer.text
        deny, approve = _Form(answer.text).forms
        assert (deny[1].pop("confirm"), approve[1].pop("confirm")) == ("no", "yes")
        assert deny == approve
        return Page(approve[0], approve[1]["csrf_token"], answer.text)

    def answer(
        self, profile: str, action: str, token: str | None, confirm: str = "yes", **kwargs: Any
    ) -> Response:
        form = {"confirm": confirm} | ({} if token is None else {"csrf_token": token})
        return self.ask("POST", profile, action, data=form, **kwargs)

    def codes(self) -> int:
        return self.oauth.counts()[OAuth2AuthorizationCode.__tablename__]


def sent(answer: Response) -> dict[str, list[str]]:
    """What the answer hands to the client."""
    assert answer.status_code == 303, answer.text
    address = urlsplit(answer.headers["location"])
    assert f"{address.scheme}://{address.netloc}{address.path}" == CALLBACK
    return parse_qs(address.query)


@pytest.fixture
def browser(rows: OAuthRows, monkeypatch: pytest.MonkeyPatch) -> Browser:  # noqa: F811
    monkeypatch.setattr(
        oauth_routes, "_consent_default_context_choices", AsyncMock(return_value=([], ""))
    )
    monkeypatch.setattr(oauth_routes, "_save_consent_default_context", AsyncMock())
    monkeypatch.setattr(oauth_routes, "schedule_security_notification", MagicMock())
    return Browser(rows)


# --- the default profile ----------------------------------------------------------------


@pytest.mark.parametrize("profiles", STATES)
def test_the_default_page_carries_the_token_of_the_session(
    browser: Browser, monkeypatch: pytest.MonkeyPatch, profiles: Any
) -> None:
    use_profiles(monkeypatch, *profiles)
    token = consent_csrf_token(SESSION_ID)

    page = browser.page("default")

    assert page.token == token
    assert page.html.count(token) == 2
    answer = sent(browser.answer("default", page.action, token))
    assert (set(answer), answer["state"]) == ({"code", "state"}, ["client-state"])
    assert browser.codes() == 1
