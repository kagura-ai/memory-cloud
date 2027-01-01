"""The consent page and its answer, through the two authorize routes (#3413).

The page is read as a browser reads it: the address and the fields of its form
are what the answer sends. The rows are on SQLite; the statements and the
settings of a deployment are in
``tests/integration/test_oauth_consent_state_db.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from html.parser import HTMLParser
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from httpx import Response

from api.routes import oauth as oauth_routes
from auth.consent_csrf import CONSENT_PAGE_MAX_AGE_SECONDS, consent_csrf_token
from auth.session import SESSION_COOKIE_NAME
from models.auth import OAuth2AuthorizationCode, OAuth2Client, User
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles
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
from utils.datetime import utcnow
from utils.oauth_messages import get_profile_oauth_messages

PATH = "/api/v1/oauth/authorize"
CHALLENGE = "93LltLTApSQW4QkXWxfgakFBjwDLlkDjPm3wyRda9aM"
#: The states of a deployment: no entry, and one entry that is not enabled.
STATES = [pytest.param((), id="empty"), pytest.param((LISTED,), id="listed")]


class PageForms(HTMLParser):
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
        deny, approve = PageForms(answer.text).forms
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
def site(rows: OAuthRows, monkeypatch: pytest.MonkeyPatch) -> Browser:  # noqa: F811
    monkeypatch.setattr(
        oauth_routes, "_consent_default_context_choices", AsyncMock(return_value=([], ""))
    )
    monkeypatch.setattr(oauth_routes, "_save_consent_default_context", AsyncMock())
    monkeypatch.setattr(oauth_routes, "schedule_security_notification", MagicMock())
    return Browser(rows)


# --- the default profile ----------------------------------------------------------------


@pytest.mark.parametrize("method", ["get", "post"])
def test_the_published_description_is_that_of_the_default_profile(method: str) -> None:
    """A docstring is the description of its operation; notes on host profiles are comments."""
    app = FastAPI()
    app.include_router(oauth_routes.router, prefix="/api/v1")
    description = app.openapi()["paths"][PATH][method]["description"]
    assert description
    assert "host profile" not in description


@pytest.mark.parametrize("profiles", STATES)
def test_the_default_page_carries_the_token_of_the_session(
    site: Browser, monkeypatch: pytest.MonkeyPatch, profiles: Any
) -> None:
    use_profiles(monkeypatch, *profiles)
    token = consent_csrf_token(SESSION_ID)

    page = site.page("default")

    assert page.token == token
    assert page.html.count(token) == 2
    answer = sent(site.answer("default", page.action, token))
    assert (set(answer), answer["state"]) == ({"code", "state"}, ["client-state"])
    assert site.codes() == 1


# --- an additional profile ----------------------------------------------------------------

WEB = client_id_of("web", "second")
RESOURCE = "https://second.example.org/mcp"


@pytest.fixture
def second(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)


on_second = pytest.mark.usefixtures("second")


def _refused(site: Browser, answer: Response, reason: str | None) -> None:
    """The page of a consent that cannot be used: no way to the client, nothing stored."""
    assert answer.status_code == 400
    assert "location" not in answer.headers
    assert answer.headers["cache-control"] == "no-store"
    assert "invalid_request" in answer.text
    assert site.codes() == 0
    if reason is not None:
        (line,) = site.oauth.log.named("oauth_authorize_post_rejected_csrf")
        assert line == {"client_id": WEB, "reason": reason}


@on_second
def test_the_page_is_approved(site: Browser) -> None:
    page = site.page("second")
    assert page.token.startswith("p1.")
    answer = sent(site.answer("second", page.action, page.token))
    assert (set(answer), answer["state"]) == ({"code", "state"}, ["client-state"])
    assert site.codes() == 1


@on_second
def test_the_page_is_denied(site: Browser) -> None:
    page = site.page("second")
    answer = sent(site.answer("second", page.action, page.token, confirm="no"))
    assert answer == {"error": ["access_denied"], "state": ["client-state"]}
    assert site.codes() == 0


@on_second
@pytest.mark.parametrize(
    "params",
    [
        {"scope": ""},
        {"state": ""},
        {"state": "a&b=c+d e\r\n%25\u3042\u00e9"},
        {"resource": [RESOURCE, RESOURCE]},
        {"unknown": "1", "locale": "ja"},
    ],
    ids=["blank-scope", "blank-state", "state", "resource", "unknown"],
)
def test_the_form_sends_back_what_the_token_is_for(site: Browser, params: dict[str, Any]) -> None:
    page = site.page("second", **params)
    answer = sent(site.answer("second", page.action, page.token))
    assert "code" in answer
    state = params.get("state", "client-state")
    assert answer.get("state") == ([state] if state else None)


@on_second
@pytest.mark.parametrize("confirm", ["yes", "no"])
@pytest.mark.parametrize(
    "change",
    [
        lambda action: action.replace("state=client-state", "state=other"),
        lambda action: action.replace("memory%3Awrite", "memory%3Aread"),
        lambda action: action + "&unknown=1",
        lambda action: action + "&resource=" + RESOURCE,
    ],
    ids=["state", "scope", "unknown", "resource"],
)
def test_an_answer_with_other_parameters_is_refused(
    site: Browser, change: Any, confirm: str
) -> None:
    page = site.page("second")
    action = change(page.action)
    assert action != page.action
    _refused(site, site.answer("second", action, page.token, confirm), "mismatch")


@on_second
@pytest.mark.parametrize("confirm", ["yes", "no"])
@pytest.mark.parametrize(
    ("token", "reason"),
    [(consent_csrf_token(SESSION_ID), "mismatch"), ("", "missing"), (None, "missing")],
    ids=["default-form", "empty", "none"],
)
def test_an_answer_without_the_token_of_the_page_is_refused(
    site: Browser, token: str | None, reason: str, confirm: str
) -> None:
    action = site.page("second").action
    _refused(site, site.answer("second", action, token, confirm), reason)


@on_second
@pytest.mark.parametrize("profile", ["third", "default"])
def test_the_token_of_one_profile_is_refused_on_another(site: Browser, profile: str) -> None:
    token = site.page("second").token
    answer = site.answer(profile, site.page(profile).action, token)
    _refused(site, answer, None)
    (line,) = site.oauth.log.named("oauth_authorize_post_rejected_csrf")
    assert line == {"client_id": client_id_of("web", profile), "reason": "mismatch"}


@on_second
@pytest.mark.parametrize(
    "other", [{"user_id": "another-account"}, {"session_id": "sid-other"}], ids=["account", "sid"]
)
def test_the_answer_of_another_account_or_session_is_refused(
    site: Browser, other: dict[str, str]
) -> None:
    page = site.page("second")
    for name, value in other.items():
        setattr(site, name, value)
    _refused(site, site.answer("second", page.action, page.token), "mismatch")


@on_second
@pytest.mark.parametrize("confirm", ["yes", "no"])
def test_a_page_of_an_earlier_client_state_is_refused(site: Browser, confirm: str) -> None:
    page = site.page("second")
    with site.oauth.factory() as db:
        db.query(OAuth2Client).filter_by(client_id=WEB).one().client_name = "Another name"
        db.commit()
    _refused(site, site.answer("second", page.action, page.token, confirm), "mismatch")
    again = site.page("second")
    assert "code" in sent(site.answer("second", again.action, again.token))


@on_second
@pytest.mark.parametrize("confirm", ["yes", "no"])
def test_a_page_that_was_open_for_too_long_is_refused(
    site: Browser, monkeypatch: pytest.MonkeyPatch, confirm: str
) -> None:
    page = site.page("second")
    later = utcnow() + timedelta(seconds=CONSENT_PAGE_MAX_AGE_SECONDS + 5)
    monkeypatch.setattr("auth.consent_csrf.utcnow", lambda: later)
    _refused(site, site.answer("second", page.action, page.token, confirm), "expired")


@on_second
@pytest.mark.parametrize("locale", ["en", "ja"])
def test_the_page_says_that_the_consent_page_is_no_longer_valid(site: Browser, locale: str) -> None:
    with site.oauth.factory() as db:
        db.query(User).filter_by(user_id=USER_ID).one().locale = locale
        db.commit()
    page = site.page("second")
    answer = site.answer("second", page.action + "&x=1", page.token)
    messages = get_profile_oauth_messages(locale, "second.example.org")
    assert messages["error_consent_stale_body"] in answer.text
    assert messages["error_request_body"] not in answer.text
    assert "Start the authorization again from the app." in answer.text
    logged = repr(site.oauth.log.lines)
    for private in (page.token, page.token.split(".")[2], site.oauth.client_state(WEB)):
        assert private not in logged
        assert private not in answer.text


@on_second
def test_another_refusal_keeps_its_text(site: Browser) -> None:
    messages = get_profile_oauth_messages("en", "second.example.org")
    page = site.page("second")
    answer = site.answer("second", page.action + "&state=again", page.token)
    assert messages["error_request_body"] in answer.text
    assert messages["error_consent_stale_body"] not in answer.text


@on_second
def test_the_redirect_uri_is_checked_before_the_token(site: Browser) -> None:
    action = site.url("second", redirect_uri="https://elsewhere.example.test/")
    answer = site.answer("second", action, "wrong")
    assert (answer.status_code, "location" in answer.headers) == (400, False)
    assert "Attempted redirect_uri" in answer.text
    assert site.oauth.log.named("oauth_authorize_post_rejected_csrf") == []


@on_second
def test_a_client_removed_between_the_two_reads(
    site: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = site.page("second")
    real = oauth_routes.load_client_sync
    reads: list[Any] = []

    def once(*args: Any, **kwargs: Any) -> Any:
        reads.append(args)
        return real(*args, **kwargs) if len(reads) == 1 else None

    monkeypatch.setattr(oauth_routes, "load_client_sync", once)
    answer = site.answer("second", page.action, page.token)
    assert (answer.status_code, len(reads)) == (400, 2)
    assert "Attempted redirect_uri" in answer.text
    assert site.codes() == 0


@on_second
def test_the_time_of_the_page_is_taken_before_the_first_read(
    site: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    session, now = oauth_routes.get_sync_session, oauth_routes.consent_page_time
    monkeypatch.setattr(
        oauth_routes, "get_sync_session", lambda: (order.append("read"), session())[1]
    )
    monkeypatch.setattr(oauth_routes, "consent_page_time", lambda: (order.append("time"), now())[1])
    site.page("second")
    assert order == ["time", "read"]


@on_second
def test_one_page_answered_twice_gives_two_codes(site: Browser) -> None:
    page = site.page("second")
    codes = [sent(site.answer("second", page.action, page.token))["code"] for _ in range(2)]
    assert codes[0] != codes[1]
    grants = {row.grant_id for row in site.oauth.all(OAuth2AuthorizationCode)}
    assert len(grants) == 2 and None not in grants
