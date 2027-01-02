"""Authorize and consent on an additional host profile, through the application (#3412).

The session store, the access decision and the client rows are stand-ins; the
statements, the codes and the tokens are in
``tests/integration/test_oauth_profile_authorize_db.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from markupsafe import escape
from structlog.testing import capture_logs

import api.main as api_main
import auth.session as auth_session
import config.settings as config_settings
from api.main import app
from api.routes import oauth as oauth_routes
from api.routes.auth import _safe_redirect_url
from auth.consent_csrf import consent_csrf_token
from auth.session import SESSION_COOKIE_NAME, SessionManager
from models.auth import OAuth2Client, User
from services.security_notification_service import SecurityEvent
from tests._request_limits import leave_out_request_limit_io
from tests.api.test_oauth_default_page_pins import CHALLENGE, HEADERS
from tests.api.test_session_mfa_gate import GATED, RENEWAL_TTL, RecordingRedis, _verdict
from tests.auth._host_profiles import (
    SECOND,
    THIRD,
    AccessRecorder,
    recording_store,
    use_access,
    use_profiles,
)
from tests.auth._mfa_policy import no_policy_db, set_policy
from tests.auth._oauth_server_layer import page_token
from tests.auth.test_oauth_surface_table import SPLIT

PATH = "/api/v1/oauth/authorize"
BASE = "https://second.example.org"
HOST = "second.example.org"
WEB = "https://app.example/cb"
LOOPBACK = "http://localhost:4321/callback"
CLIENT = "client-of-second"
CLIENT_NAME = "Some <App>"
EMAIL = str(GATED["email"])
CONTEXT = "00000000-0000-0000-0000-000000000001"
NAMED = replace(SECOND, display_name="<b>{client}</b>")
FORGED = [
    {"host": f"{HOST}:8443"},
    {"x-forwarded-host": "third.example.net"},
    {"x-forwarded-proto": "http"},
    {"forwarded": "host=third.example.net;proto=http"},
]
NOTHING_ELSE = {"code_challenge": CHALLENGE, "code_challenge_method": "S256"}


@dataclass
class Site:
    """The application, asked on the host of ``second``."""

    sessions: SessionManager
    store: RecordingRedis
    access: AccessRecorder
    #: What ``User.locale`` holds, and the redirect URI the client registered.
    locale: str = "en"
    registered: str = WEB
    client_profile: str | None = "second"
    opened: int = 0
    notices: MagicMock = field(default_factory=MagicMock)
    grant: MagicMock = field(default_factory=MagicMock)

    def session(self, host_profile: str = "second", **kwargs: Any) -> str:
        return self.sessions.create_session(GATED, amr="pwd", host_profile=host_profile, **kwargs)

    def client(self) -> OAuth2Client:
        return OAuth2Client(
            client_id=CLIENT,
            client_name=CLIENT_NAME,
            client_secret_hash="x",
            redirect_uris=[self.registered],
            scope="memory:read memory:write",
            token_endpoint_auth_method="none",
            grant_types=["authorization_code"],
            response_types=["code"],
            host_profile=self.client_profile,
        )

    def open(self) -> Any:
        """The stand-in of ``get_sync_session``: the client's row and the account's."""
        self.opened += 1

        def query(model: Any) -> Any:
            found = MagicMock()
            row = self.client() if model is OAuth2Client else MagicMock(locale=self.locale)
            assert model in (OAuth2Client, User)
            found.filter_by.return_value.first.return_value = row
            return found

        return MagicMock(query=query)

    def url(self, params: dict[str, Any] | None = None) -> str:
        query = {
            "response_type": "code",
            "client_id": CLIENT,
            "redirect_uri": self.registered,
            "state": "s",
            **NOTHING_ELSE,
            **(params or {}),
        }
        return f"{PATH}?{urlencode(query, doseq=True)}"

    def ask(
        self,
        method: str,
        sid: str | None = None,
        *,
        params: dict[str, Any] | None = None,
        host: str = HOST,
        headers: dict[str, str] | None = None,
        url: str | None = None,
        **kwargs: Any,
    ) -> Any:
        client = TestClient(app, base_url=BASE, raise_server_exceptions=False)
        if sid is not None:
            client.cookies.set(SESSION_COOKIE_NAME, sid)
        return client.request(
            method,
            url or self.url(params),
            headers={"host": host, **(headers or {})},
            follow_redirects=False,
            **kwargs,
        )

    def get(self, sid: str | None = None, **kwargs: Any) -> Any:
        return self.ask("GET", sid, **kwargs)

    def post(self, sid: str | None, confirm: str = "yes", **kwargs: Any) -> Any:
        if sid is None:
            token = "x"
        elif kwargs.get("host", HOST) == HOST:
            token = page_token(
                self.client(),
                self.url(kwargs.get("params")),
                session_id=sid,
                user_id=str(GATED["user_id"]),
            )
        else:
            token = consent_csrf_token(sid)
        token = kwargs.pop("csrf", token)
        form = {"confirm": confirm, "csrf_token": token, **kwargs.pop("form", {})}
        return self.ask("POST", sid, data=form, **kwargs)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Site:
    monkeypatch.setenv("FRONTEND_URL", "https://memory.example.test")
    # The custom-domain guard would answer the host of this test itself.
    monkeypatch.setattr(config_settings.get_settings(), "mcp_public_domains_enabled", False)
    monkeypatch.setattr("api.middleware.request_logger.log_usage", AsyncMock())
    leave_out_request_limit_io(monkeypatch)
    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)
    use_profiles(monkeypatch, SECOND, THIRD)
    sessions, store = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(api_main, "_session_middleware_manager", sessions)
    monkeypatch.setattr(auth_session, "_active_session_manager", sessions)
    built = Site(sessions, store, use_access(monkeypatch, default="allow"))
    built.grant.side_effect = lambda *_args, **_kwargs: SimpleNamespace(
        location=f"{built.registered}?code=the-code&state=s"
    )
    monkeypatch.setattr(oauth_routes, "get_sync_session", built.open)
    monkeypatch.setattr(oauth_routes, "schedule_security_notification", built.notices)
    monkeypatch.setattr(oauth_routes, "_run_oauth_sync", built.grant)
    return built


@pytest.fixture(autouse=True)
def _nothing_of_the_default_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """The picker, the stored default and the repeat check are of the default profile."""
    for name in (
        "_consent_default_context_choices",
        "_consent_preselected_default_context",
        "_save_consent_default_context",
        "_consent_is_new",
    ):
        monkeypatch.setattr(oauth_routes, name, MagicMock(side_effect=AssertionError(name)))


def _headers(answer: Any) -> dict[str, str]:
    """The headers of a page without its length and the counters of the request limit."""
    return {
        name: value
        for name, value in answer.headers.items()
        if name != "content-length" and not name.startswith("x-ratelimit-")
    }


# --- signed out -------------------------------------------------------------------------------


def _return_to(answer: Any) -> str:
    """Where the sign-in page sends the browser back to."""
    assert answer.status_code == 307
    address = urlsplit(answer.headers["location"])
    assert f"{address.scheme}://{address.netloc}{address.path}" == f"{BASE}/login"
    ((name, value),) = parse_qsl(address.query)
    assert name == "return_to"
    assert _safe_redirect_url(value, host_profile="second") == value
    return value


@pytest.mark.parametrize("session", [None, "default", "third"])
def test_without_a_session_of_the_profile_the_browser_signs_in_there(site, session) -> None:
    sid = None if session is None else site.session(session)
    site.store.commands.clear()
    url = f"{PATH}?client_id={CLIENT}&redirect_uri={quote(WEB, safe='')}&state=s"

    answer = site.get(sid, url=url)

    assert answer.headers["location"] == f"{BASE}/login?return_to={quote(BASE + url, safe='')}"
    assert _return_to(answer) == BASE + url
    assert answer.content == b""
    assert site.opened == 0
    assert site.store.commands == ([] if sid is None else [("get", f"session:{sid}")])
    assert site.access.calls == []


@pytest.mark.parametrize(
    "state",
    ["a%2Bb%26c%3Dd", "%E3%83%A1%E3%83%A2", "a+b", "%25", "a%23b", "~!$'()*,;:@/?", ""],
)
def test_the_query_comes_back_unchanged(site, state: str) -> None:
    url = f"{PATH}?client_id=c&redirect_uri=x&state={state}&resource=a&resource=b"
    assert _return_to(site.get(url=url)) == BASE + url


@pytest.mark.parametrize(("raw", "escaped"), [(b"a\\b", "a%5Cb"), ("é".encode(), "%C3%A9")])
def test_a_character_no_address_holds_is_escaped(raw: bytes, escaped: str, monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    scope = {
        "type": "http",
        "method": "GET",
        "path": PATH,
        "headers": [(b"host", HOST.encode())],
        "query_string": b"state=" + raw,
    }
    url = oauth_routes._profile_login_url(oauth_routes.Request(scope))
    (return_to,) = parse_qs(urlsplit(url).query)["return_to"]
    assert return_to == f"{BASE}{PATH}?state={escaped}"
    assert _safe_redirect_url(return_to, host_profile="second") == return_to


@pytest.mark.parametrize("headers", FORGED, ids=lambda headers: next(iter(headers)))
def test_no_header_reaches_the_address_of_the_sign_in(site, headers) -> None:
    assert site.get(headers=headers).headers["location"] == site.get().headers["location"]


def test_the_port_of_the_base_url_is_kept(site, monkeypatch) -> None:
    use_profiles(monkeypatch, replace(SECOND, base_url=f"{BASE}:8443"))
    location = site.get().headers["location"]
    assert location.startswith(f"{BASE}:8443/login?return_to=")
    assert parse_qs(urlsplit(location).query)["return_to"][0].startswith(f"{BASE}:8443{PATH}?")


def test_a_submission_without_a_session(site) -> None:
    for sid in (None, site.session("third")):
        answer = site.post(sid)
        assert (answer.status_code, answer.json()["error"]) == (401, "AUTH-001")
    assert site.opened == 0


def test_a_session_that_has_to_sign_in_again(site, monkeypatch) -> None:
    """The account has a second factor, this session was opened without it."""
    sid = site.session()
    _verdict(monkeypatch, "reauth")
    assert _return_to(site.get(sid)).startswith(BASE + PATH)
    refused = site.post(sid)
    assert (refused.status_code, refused.json()["error"]) == (401, "AUTH-313")
    assert site.opened == 0


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize(
    ("language", "heading"),
    [("en", "Set up a second factor"), ("ja", "2 段階認証の設定が必要です")],
)
def test_an_account_without_a_second_factor_gets_a_page(
    site, monkeypatch, language: str, heading: str, method: str
) -> None:
    """The sign-in page would send the browser back here, again and again."""
    sid = site.session()
    _verdict(monkeypatch, "enrol")
    site.store.commands.clear()
    with capture_logs() as lines:
        answer = getattr(site, method)(
            sid, params={"state": "the-state"}, headers={"accept-language": language}
        )

    assert answer.status_code == 403
    assert _headers(answer) == HEADERS["page"]
    assert f'<html lang="{language}">' in answer.text
    assert f"<h1>{heading}</h1>" in answer.text
    assert HOST in answer.text
    for absent in (CLIENT, str(escape(CLIENT_NAME)), EMAIL, "app.example", "the-state"):
        assert absent not in answer.text
    assert site.opened == 0
    # The session is read, and not renewed.
    assert site.store.commands == [("get", f"session:{sid}")]
    site.grant.assert_not_called()
    site.notices.assert_not_called()

    (line,) = [x for x in lines if x["event"] == "oauth_authorize_profile_access_refused"]
    assert (line["outcome"], line["method"]) == ("second_factor", method.upper())
    for secret in (sid, "the-state", CHALLENGE, EMAIL):
        assert secret not in repr(lines)


@pytest.mark.parametrize("method", ["get", "post"])
def test_a_sign_in_policy_that_cannot_be_read_gets_a_page(site, monkeypatch, method: str) -> None:
    """A new sign-in would come back here as long as the read fails."""
    sid = site.session()
    _verdict(monkeypatch, "unavailable")
    with capture_logs() as lines:
        answer = getattr(site, method)(sid, params={"state": "the-state"})

    assert answer.status_code == 503
    assert _headers(answer) == HEADERS["page"]
    assert "<h1>Please try again</h1>" in answer.text
    for absent in (CLIENT, str(escape(CLIENT_NAME)), EMAIL, "app.example", "the-state"):
        assert absent not in answer.text
    assert site.opened == 0
    site.grant.assert_not_called()
    (line,) = [x for x in lines if x["event"] == "oauth_authorize_profile_access_refused"]
    assert (line["outcome"], line["method"]) == ("unavailable", method.upper())


@pytest.mark.parametrize("verdict", ["enrol", "reauth", "unavailable"])
def test_the_default_host_sends_a_held_session_to_its_sign_in_page(
    site, monkeypatch, verdict: str
) -> None:
    """The sign-in page of the default host shows the set-up of the second factor itself."""
    host = "app.example.com"
    signed_out = site.get(host=host)
    sid = site.session("default")
    _verdict(monkeypatch, verdict)
    held = site.get(sid, host=host)
    assert (held.status_code, held.content) == (307, b"")
    assert held.headers["location"] == signed_out.headers["location"]
    assert held.headers["location"].startswith("https://memory.example.test/login?return_to=")
    refused = site.post(sid, host=host)
    assert (refused.status_code, refused.json()["error"]) == (
        {"enrol": (403, "AUTH-311"), "reauth": (401, "AUTH-313")}.get(verdict, (503, "AUTH-304"))
    )
    assert site.opened == 0


@pytest.mark.parametrize("profile", [SECOND, SPLIT], ids=["one-host", "two-hosts"])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_another_host_of_the_profile_does_not_serve_it(site, monkeypatch, method, profile) -> None:
    use_profiles(monkeypatch, profile)
    www = "www.second.example.org"
    unknown = site.ask(method, host=www, url="/api/v1/oauth/no-such-path")
    assert unknown.status_code == 404
    for url in (None, PATH):
        answer = site.ask(method, site.session(), host=www, url=url)
        assert (answer.status_code, answer.content) == (404, unknown.content)
    assert site.opened == 0
    assert site.get(site.session()).status_code == 200


# --- no access --------------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize(
    ("outcome", "status", "heading"),
    [
        ("refuse", 403, "This account cannot be used here"),
        ("start", 403, "This account cannot be used here"),
        ("unavailable", 503, "Please try again"),
    ],
)
def test_an_account_without_access_gets_a_page(
    site, monkeypatch, outcome: str, status: int, heading: str, method: str
) -> None:
    access = use_access(monkeypatch, default=outcome)
    sid = site.session()
    site.store.commands.clear()
    answer = getattr(site, method)(sid)

    assert answer.status_code == status
    assert _headers(answer) == HEADERS["page"]
    assert f"<h1>{heading}</h1>" in answer.text
    assert HOST in answer.text
    for absent in (CLIENT, str(escape(CLIENT_NAME)), EMAIL, "app.example"):
        assert absent not in answer.text
    assert site.opened == 0
    assert site.store.commands == [("get", f"session:{sid}")]
    assert access.calls == [("u-gated", "second")]
    site.grant.assert_not_called()
    site.notices.assert_not_called()


# --- the pages ----------------------------------------------------------------------------------


def _pages(site: Site, sid: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Every page, in the language the account stored or the browser asks for."""
    browser = {"accept-language": site.locale}
    pages = {
        "consent": site.get(sid),
        "redirect_uri_get": site.get(sid, params={"redirect_uri": "https://elsewhere.example"}),
        "redirect_uri_post": site.post(sid, params={"redirect_uri": "https://elsewhere.example"}),
        "request_error": site.get(sid, params={"resource": "https://memory.example.test/mcp"}),
        "repeated": site.get(sid, params={"state": ["a", "b"]}),
        "csrf_error": site.post(sid, csrf="wrong"),
    }
    site.registered = LOOPBACK
    pages["consent_loopback"] = site.get(sid)
    pages["loopback"] = site.post(sid)
    for outcome in ("refuse", "unavailable"):
        use_access(monkeypatch, default=outcome)
        pages[outcome] = site.get(sid, headers=browser)
    return pages


@pytest.mark.parametrize("locale", ["en", "ja"])
@pytest.mark.parametrize(
    ("profile", "name"), [(NAMED, "<b>{client}</b>"), (SECOND, HOST)], ids=["named", "host"]
)
def test_every_page_shows_the_name_of_the_profile(site, monkeypatch, profile, name, locale) -> None:
    use_profiles(monkeypatch, profile)
    site.locale = locale
    statuses = {}
    for page, answer in _pages(site, site.session(), monkeypatch).items():
        statuses[page] = answer.status_code
        html = answer.text
        assert f'<html lang="{locale}">' in html, page
        assert f'<div class="service-name">{escape(name)}</div>' in html, page
        assert f"<title>{escape(name)} - " in html, page
        for absent in ("kagura", "memory cloud", "<img", "<image", "<script", "<b>"):
            assert absent not in html.lower(), (page, absent)
        assert _headers(answer) == HEADERS["loopback" if page == "loopback" else "page"], page
    assert statuses == {
        **dict.fromkeys(("consent", "consent_loopback", "loopback"), 200),
        **dict.fromkeys(("redirect_uri_get", "redirect_uri_post"), 400),
        **dict.fromkeys(("request_error", "repeated", "csrf_error"), 400),
        "refuse": 403,
        "unavailable": 503,
    }


def test_the_page_has_no_picker_and_a_posted_choice_is_ignored(site) -> None:
    sid = site.session()
    page = site.get(sid)
    assert "<select" not in page.text and "default_context" not in page.text
    answer = site.post(sid, form={"default_context": CONTEXT})
    assert (answer.status_code, answer.headers["location"]) == (303, f"{WEB}?code=the-code&state=s")


def test_an_unknown_client(site, monkeypatch) -> None:
    monkeypatch.setattr(oauth_routes, "load_client_sync", lambda *_args, **_kwargs: None)
    sid = site.session()
    answer = site.get(sid)
    assert (answer.status_code, answer.json()["message"]) == (404, "Client not found")
    assert site.post(sid).status_code == 400
    site.grant.assert_not_called()


# --- the resource --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "resource", [None, f"{BASE}/mcp", f"{BASE}/mcp/", f"{BASE}/mcp/sub"], ids=str
)
def test_the_resource_of_the_profile_is_accepted(site, resource) -> None:
    params = {} if resource is None else {"resource": resource}
    assert site.get(site.session(), params=params).status_code == 200


@pytest.mark.parametrize(
    "resource",
    ["https://memory.example.test/mcp", "https://third.example.net/mcp", f"{BASE}/other"],
)
def test_another_resource_is_refused(site, resource: str) -> None:
    answer = site.get(site.session(), params={"resource": resource})
    assert answer.status_code == 400
    assert "invalid_target" in answer.text


# --- the submission -----------------------------------------------------------------------------


def test_every_approval_is_reported_for_the_profile(site) -> None:
    sid = site.session()
    for _ in range(2):
        assert site.post(sid).status_code == 303
    assert [call.kwargs["host_profile"] for call in site.notices.call_args_list] == ["second"] * 2
    for call in site.notices.call_args_list:
        assert call.kwargs["event"] == SecurityEvent.OAUTH_CLIENT_AUTHORIZED
        assert (call.kwargs["user_id"], call.kwargs["client_id"]) == ("u-gated", CLIENT)
    assert [call.kwargs["host_profile"] for call in site.grant.call_args_list] == ["second"] * 2


def test_a_denial_and_a_refused_grant_are_not_reported(site) -> None:
    sid = site.session()
    denied = site.post(sid, confirm="no")
    assert denied.headers["location"] == f"{WEB}?error=access_denied&state=s"
    site.grant.assert_not_called()
    site.grant.side_effect = lambda *_args, **_kwargs: SimpleNamespace(
        location=f"{WEB}?error=invalid_target&state=s"
    )
    refused = site.post(sid)
    assert refused.headers["location"] == f"{WEB}?error=invalid_target&state=s"
    site.notices.assert_not_called()


def test_the_default_host_keeps_its_way(site, monkeypatch) -> None:
    """The contrast: the same application, on the host of the default profile."""
    monkeypatch.setattr(
        oauth_routes, "_consent_default_context_choices", AsyncMock(return_value=([], ""))
    )
    monkeypatch.setattr(
        oauth_routes, "_consent_preselected_default_context", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(oauth_routes, "_consent_is_new", lambda *_args: True)
    saved = AsyncMock()
    monkeypatch.setattr(oauth_routes, "_save_consent_default_context", saved)
    site.client_profile = None
    sid = site.session("default")
    host = "app.example.com"
    assert "Kagura Memory Cloud - Authorization" in site.get(sid, host=host).text
    location = site.get(host=host).headers["location"]
    assert location.startswith("https://memory.example.test/login?return_to=")
    assert site.post(sid, host=host).status_code == 303
    saved.assert_awaited_once()
    assert site.notices.call_args.kwargs["host_profile"] == "default"
    use_access(monkeypatch, default="refuse")
    assert site.get(sid, host=host).headers["location"] == location
    assert site.post(sid, host=host).json()["error"] == "AUTH-001"
