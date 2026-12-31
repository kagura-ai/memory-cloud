"""Regression test for the OAuth /authorize TemplateResponse bug.

The route was calling Starlette's ``templates.TemplateResponse`` with the
legacy positional shape — ``TemplateResponse(name, context_with_request)``
— which newer Starlette versions interpret with ``request`` as the first
positional argument. With the legacy form, Starlette treats the dict as
the template name and Jinja2's cache lookup raises
``TypeError: unhashable type: 'dict'`` deep in the call stack, surfacing
to the client as a bare 500 "Internal Server Error".

This test mocks the session and sync DB dependencies so the authorize
handler reaches the ``TemplateResponse`` call and verifies it returns a 200
HTML response instead of crashing.
"""

import re
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

# Match the sys.path layout the rest of the backend tests use.
_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from api.main import app  # noqa: E402
from auth.consent_csrf import consent_csrf_token  # noqa: E402
from utils.oauth_messages import OAUTH_MESSAGES  # noqa: E402

_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def _render_consent(
    registered: list[str], redirect_uri: str, locale: str = "en"
) -> tuple[int, str]:
    """Render the consent page for a public client with ``registered`` URIs."""
    response = _consent_response(registered, redirect_uri, locale)
    return response.status_code, response.text


def _consent_response(registered: list[str], redirect_uri: str, locale: str = "en"):
    """The consent page response for a public client with ``registered`` URIs."""
    from models.auth import OAuth2Client

    fake_user = MagicMock(email="test@example.com", session_id="sid")
    fake_client = OAuth2Client(
        client_id="test",
        client_name="Some App",
        client_secret_hash="x",
        redirect_uris=registered,
        scope="memory:read memory:write",
        token_endpoint_auth_method="none",
        grant_types=["authorization_code"],
        response_types=["code"],
    )
    fake_db_user = MagicMock(locale=locale)

    with (
        patch("api.routes.oauth.get_current_user_from_session", return_value=fake_user),
        patch("api.routes.oauth.get_sync_session") as mock_sess,
    ):
        db = MagicMock()
        db.query.return_value.filter_by.return_value.first.side_effect = [
            fake_client,
            fake_db_user,
        ]
        mock_sess.return_value = db

        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get(
                "/api/v1/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": "test",
                    "redirect_uri": redirect_uri,
                    "state": "s",
                    "code_challenge": _CHALLENGE,
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
    return response


class TestConsentRedirectHost:
    """The consent page names where the user is sent next (#1741)."""

    def test_shows_redirect_host(self):
        status, body = _render_consent(
            ["https://claude.ai/api/mcp/auth_callback"],
            "https://claude.ai/api/mcp/auth_callback",
        )
        assert status == 200, body[:300]
        assert OAUTH_MESSAGES["en"]["redirect_notice"] in body
        assert '<strong class="redirect-host">claude.ai</strong>' in body
        assert OAUTH_MESSAGES["en"]["loopback_warning_title"] not in body

    def test_loopback_only_client_shows_port_and_warning(self):
        status, body = _render_consent(
            ["http://127.0.0.1:8989/oauth/callback"],
            "http://127.0.0.1:51234/oauth/callback",
        )
        assert status == 200, body[:300]
        assert '<strong class="redirect-host">127.0.0.1:51234</strong>' in body
        assert OAUTH_MESSAGES["en"]["loopback_warning_title"] in body
        assert OAUTH_MESSAGES["en"]["loopback_warning_body"] in body

    def test_mixed_client_warns_for_its_loopback_callback(self):
        # #3207: the warning follows the requested redirect_uri, not the
        # client's whole list: this sign-in lands on this computer.
        status, body = _render_consent(
            ["https://claude.ai/api/mcp/auth_callback", "http://localhost:3118/callback"],
            "http://localhost:40000/callback",
        )
        assert status == 200, body[:300]
        assert '<strong class="redirect-host">localhost:40000</strong>' in body
        assert OAUTH_MESSAGES["en"]["loopback_warning_title"] in body

    def test_mixed_client_has_no_warning_for_its_web_callback(self):
        status, body = _render_consent(
            ["https://claude.ai/api/mcp/auth_callback", "http://localhost:3118/callback"],
            "https://claude.ai/api/mcp/auth_callback",
        )
        assert status == 200, body[:300]
        assert '<strong class="redirect-host">claude.ai</strong>' in body
        assert OAUTH_MESSAGES["en"]["loopback_warning_title"] not in body

    def test_japanese_strings(self):
        status, body = _render_consent(
            ["http://localhost:3118/callback"], "http://localhost:3118/callback", "ja"
        )
        assert status == 200, body[:300]
        assert OAUTH_MESSAGES["ja"]["redirect_notice"] in body
        assert OAUTH_MESSAGES["ja"]["loopback_warning_title"] in body
        assert OAUTH_MESSAGES["ja"]["loopback_warning_body"] in body

    def test_message_keys_match_between_locales(self):
        assert set(OAUTH_MESSAGES["en"]) == set(OAUTH_MESSAGES["ja"])


_CURSOR_NATIVE = "cursor://anysphere.cursor-mcp/oauth/callback"
_CURSOR_WEB = "https://www.cursor.com/agents/mcp/oauth/callback"
_CURSOR_LOOPBACK = "http://localhost:8787/callback"
_CURSOR_SET = [_CURSOR_WEB, _CURSOR_LOOPBACK, _CURSOR_NATIVE]


class TestConsentCursorNativeCallback:
    """The consent page for Cursor's ``cursor://`` callback (#3207)."""

    @pytest.mark.parametrize("registered", [[_CURSOR_NATIVE], _CURSOR_SET])
    def test_names_the_app_scheme_and_warns(self, registered):
        status, body = _render_consent(registered, _CURSOR_NATIVE)
        assert status == 200, body[:300]
        assert '<strong class="redirect-host">cursor://anysphere.cursor-mcp</strong>' in body
        assert OAUTH_MESSAGES["en"]["loopback_warning_title"] in body
        assert OAUTH_MESSAGES["en"]["loopback_warning_body"] in body

    def test_loopback_callback_of_the_cursor_client_warns(self):
        status, body = _render_consent(_CURSOR_SET, _CURSOR_LOOPBACK)
        assert status == 200, body[:300]
        assert '<strong class="redirect-host">localhost:8787</strong>' in body
        assert OAUTH_MESSAGES["en"]["loopback_warning_title"] in body

    def test_web_callback_of_the_cursor_client_does_not_warn(self):
        status, body = _render_consent(_CURSOR_SET, _CURSOR_WEB)
        assert status == 200, body[:300]
        assert '<strong class="redirect-host">www.cursor.com</strong>' in body
        assert OAUTH_MESSAGES["en"]["loopback_warning_title"] not in body

    def test_japanese_warning(self):
        status, body = _render_consent([_CURSOR_NATIVE], _CURSOR_NATIVE, "ja")
        assert status == 200, body[:300]
        assert OAUTH_MESSAGES["ja"]["loopback_warning_title"] in body

    @pytest.mark.parametrize(
        "variant",
        [
            "cursor://anysphere.cursor-mcp/oauth/callback/",
            "CURSOR://anysphere.cursor-mcp/oauth/callback",
            "cursor://anysphere.cursor-mcp/oauth/callback?x=1",
            "cursor://anysphere.cursor-mcp/oauth/other",
            "cursor://evil.example/oauth/callback",
        ],
    )
    def test_a_variant_gets_the_error_page(self, variant):
        response = _consent_response([_CURSOR_NATIVE], variant)
        assert response.status_code == 400, response.text[:300]
        assert "location" not in response.headers
        assert "Authorize</button>" not in response.text


class TestOAuthAuthorizeTemplate:
    def test_authorize_renders_template_for_logged_in_user(self):
        """Regression for #205: TemplateResponse must accept request as
        the first positional arg, otherwise Jinja2 raises
        TypeError: unhashable type: 'dict' and the client sees 500."""
        fake_user = MagicMock(email="test@example.com", session_id="sid")
        fake_client = MagicMock(
            client_name="Test Client",
            scope="memory:read memory:write",
            token_endpoint_auth_method="none",
            host_profile=None,
        )
        fake_db_user = MagicMock(locale="en")

        with (
            patch("api.routes.oauth.get_current_user_from_session", return_value=fake_user),
            patch("api.routes.oauth.get_sync_session") as mock_sess,
        ):
            db = MagicMock()
            db.query.return_value.filter_by.return_value.first.side_effect = [
                fake_client,
                fake_db_user,
            ]
            mock_sess.return_value = db

            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.get(
                    "/api/v1/oauth/authorize",
                    params={
                        "response_type": "code",
                        "client_id": "test",
                        "redirect_uri": "http://x",
                        "state": "s",
                        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
                        "code_challenge_method": "S256",
                    },
                    follow_redirects=False,
                )

        assert response.status_code == 200, (
            f"Expected 200 HTML, got {response.status_code}: {response.text[:300]}"
        )
        assert response.headers.get("content-type", "").startswith("text/html")
        # Body should mention the client name from our mock.
        assert "Test Client" in response.text

    def test_both_forms_carry_the_session_csrf_token(self):
        """#2199: the deny and the approve form each post the session's token."""
        status, body = _render_consent(["https://app.example/cb"], "https://app.example/cb")
        assert status == 200, body[:300]
        hidden = f'<input type="hidden" name="csrf_token" value="{consent_csrf_token("sid")}">'
        forms = re.findall(r"<form [^>]*>.*?</form>", body, flags=re.S)
        assert len(forms) == 2, forms
        for form in forms:
            assert hidden in form, form
        assert body.count('name="csrf_token"') == 2

    def test_consent_page_is_not_cached_or_framed(self):
        """#2199: the page carries the token; no cache keeps it, no page frames it."""
        response = _consent_response(["https://app.example/cb"], "https://app.example/cb")
        assert response.status_code == 200, response.text[:300]
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["pragma"] == "no-cache"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["content-security-policy"] == "frame-ancestors 'none'"

    @pytest.mark.parametrize("session_id", [None, ""])
    def test_authorize_redirects_to_login_without_a_session_id(self, session_id):
        """No session id, no token to render: back to the sign-in page."""
        fake_user = MagicMock(email="test@example.com", session_id=session_id)
        with patch("api.routes.oauth.get_current_user_from_session", return_value=fake_user):
            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.get(
                    "/api/v1/oauth/authorize",
                    params={
                        "response_type": "code",
                        "client_id": "test",
                        "redirect_uri": "http://x",
                        "state": "s",
                    },
                    follow_redirects=False,
                )
        assert response.status_code in (302, 307)
        assert "/login" in response.headers.get("location", "")

    def test_authorize_redirects_to_login_when_no_session(self):
        """Sanity guard: the no-session redirect path still works."""
        with patch("api.routes.oauth.get_current_user_from_session", return_value=None):
            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.get(
                    "/api/v1/oauth/authorize",
                    params={
                        "response_type": "code",
                        "client_id": "test",
                        "redirect_uri": "http://x",
                        "state": "s",
                    },
                    follow_redirects=False,
                )
        assert response.status_code in (302, 307)
        assert "/login" in response.headers.get("location", "")
