"""The consent page explains and helps choose the default context (#3369).

The hint says what "No default" means. On the first authorization of an app by
a user who can read exactly one context, that context is preselected and named
on the page; otherwise a page with "No default" selected recommends a choice
and makes none. A stored default (or "keep") is never replaced, and a page
without a picker shows no note.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from markupsafe import escape

from api.main import app
from api.routes import oauth as oauth_routes
from utils.oauth_messages import OAUTH_MESSAGES

REPO = Path(__file__).resolve().parents[3]
_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
# Fixed: they are part of parametrized test ids.
CTX_A, CTX_B = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))

ONE = [{"workspace": "Team <One>", "contexts": [{"id": CTX_A, "name": "alpha & co"}]}]
SEVERAL = [*ONE, {"workspace": "Personal", "contexts": [{"id": CTX_B, "name": "beta"}]}]

NOTE = '<div class="note"'
NO_DEFAULT_SELECTED = '<option value="" selected>No default</option>'
NO_DEFAULT = '<option value="">No default</option>'


def _render(
    groups, selected: str | None = "", *, first: bool = False, locale: str = "en"
) -> tuple[str, MagicMock]:
    """The consent page's HTML, and the mock of the first-authorization check."""
    from models.auth import OAuth2Client

    fake_user = MagicMock(email="test@example.com", user_id="user-1", session_id="sid-x")
    fake_client = OAuth2Client(
        client_id="test",
        client_name="Some App",
        client_secret_hash="x",
        redirect_uris=["https://app.example/cb"],
        scope="memory:read memory:write",
        token_endpoint_auth_method="none",
        grant_types=["authorization_code"],
        response_types=["code"],
    )
    check = MagicMock(return_value=first)
    with (
        patch("api.routes.oauth.get_current_user_from_session", return_value=fake_user),
        patch("api.routes.oauth.get_sync_session") as mock_sess,
        patch(
            "api.routes.oauth._consent_default_context_choices",
            new=AsyncMock(return_value=(groups, selected)),
        ),
        patch("api.routes.oauth._consent_is_first_authorization", new=check),
    ):
        db = MagicMock()
        db.query.return_value.filter_by.return_value.first.side_effect = [
            fake_client,
            MagicMock(locale=locale),
        ]
        mock_sess.return_value = db
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get(
                "/api/v1/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": "test",
                    "redirect_uri": "https://app.example/cb",
                    "state": "s",
                    "code_challenge": _CHALLENGE,
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
    assert response.status_code == 200, response.text[:300]
    # Every variant can still be approved.
    assert '<form id="approve-form" method="POST"' in response.text
    return response.text, check


# ------------------------------------------------------------------- messages


@pytest.mark.parametrize(("locale", "fails"), [("en", "fails"), ("ja", "失敗")])
def test_the_strings_explain_no_default_in_both_locales(locale, fails):
    messages = OAUTH_MESSAGES[locale]

    assert messages["default_context_none"] in messages["default_context_hint"]
    assert fails in messages["default_context_hint"]
    assert fails in messages["default_context_recommend"]
    assert "{context}" in messages["default_context_preselected"]
    assert "{workspace}" in messages["default_context_preselected"]
    assert messages["default_context_none"] in messages["default_context_preselected"]


@pytest.mark.parametrize("locale", ["en", "ja"])
def test_the_page_explains_no_default_in_the_users_language(locale):
    html, _ = _render(SEVERAL, locale=locale)

    assert str(escape(OAUTH_MESSAGES[locale]["default_context_hint"])) in html
    assert str(escape(OAUTH_MESSAGES[locale]["default_context_recommend"])) in html


def _web_messages(locale: str) -> dict:
    path = REPO / f"frontend/src/messages/{locale}.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("locale", ["en", "ja"])
def test_the_hint_names_the_menu_entry_and_the_tab(locale):
    """The place named on the consent page is one the web app shows (#3371)."""
    web = _web_messages(locale)
    hint = OAUTH_MESSAGES[locale]["default_context_hint"]
    assert web["sidebar"]["integrations"] in hint
    assert web["sectionNavigation"]["connectedApps"] in hint


@pytest.mark.parametrize("locale", ["en", "ja"])
def test_no_default_is_called_the_same_on_both_screens(locale):
    web = _web_messages(locale)
    assert OAUTH_MESSAGES[locale]["default_context_none"] == web["defaultContext"]["noDefault"]


def test_japanese_has_one_term_for_the_default_context():
    for key, text in OAUTH_MESSAGES["ja"].items():
        if key.startswith("default_context_"):
            assert "既定" not in text, key
    web = _web_messages("ja")
    assert "既定" not in web["integrationEntry"]["tasks"]["connected"]["description"]


# ---------------------------------------------------------------- one context


@pytest.mark.parametrize("locale", ["en", "ja"])
def test_a_sole_context_is_preselected_and_named_on_the_first_authorization(locale):
    html, check = _render(ONE, first=True, locale=locale)

    messages = OAUTH_MESSAGES[locale]
    assert f'<option value="{CTX_A}" selected>alpha &amp; co</option>' in html
    # "No default" stays a choice.
    assert f'<option value="">{messages["default_context_none"]}</option>' in html
    note = messages["default_context_preselected"].format(
        workspace="Team <One>", context="alpha & co"
    )
    assert "Team &lt;One&gt;" in str(escape(note))
    assert str(escape(note)) in html
    assert html.count(NOTE) == 1
    # Shown before the approve button.
    assert html.index(NOTE) < html.index('<form id="approve-form"')
    check.assert_called_once_with("test", "user-1")


@pytest.mark.parametrize("locale", ["en", "ja"])
@pytest.mark.parametrize(
    ("workspace", "context"), [("{context}", "alpha"), ("Team", "a {workspace} b")]
)
def test_a_name_that_contains_a_placeholder_is_shown_literally(locale, workspace, context):
    groups = [{"workspace": workspace, "contexts": [{"id": CTX_A, "name": context}]}]
    html, _ = _render(groups, first=True, locale=locale)

    before, rest = OAUTH_MESSAGES[locale]["default_context_preselected"].split("{context}")
    between, after = rest.split("{workspace}")
    assert str(escape(before + context + between + workspace + after)) in html


def test_a_sole_context_is_only_recommended_on_a_later_authorization():
    """No stored default may be the user's own earlier "No default"."""
    html, check = _render(ONE, first=False)

    assert NO_DEFAULT_SELECTED in html
    assert f'<option value="{CTX_A}">alpha &amp; co</option>' in html
    assert html.count(NOTE) == 1
    assert OAUTH_MESSAGES["en"]["default_context_recommend"] in html
    check.assert_called_once_with("test", "user-1")


@pytest.mark.parametrize(
    ("groups", "selected", "kept"),
    [
        (ONE, CTX_A, f'<option value="{CTX_A}" selected>alpha &amp; co</option>'),
        (ONE, "keep", '<option value="keep" selected>Keep the current default</option>'),
        (SEVERAL, CTX_B, f'<option value="{CTX_B}" selected>beta</option>'),
    ],
)
def test_a_stored_default_stays_selected_and_nothing_is_checked(groups, selected, kept):
    html, check = _render(groups, selected, first=True)

    assert kept in html
    assert NO_DEFAULT in html
    assert html.count(" selected>") == 1
    assert NOTE not in html
    check.assert_not_called()


# -------------------------------------------------------- several and no contexts


def test_several_contexts_are_recommended_but_not_chosen():
    html, check = _render(SEVERAL, first=True)

    assert NO_DEFAULT_SELECTED in html
    assert html.count(" selected>") == 1
    assert OAUTH_MESSAGES["en"]["default_context_recommend"] in html
    assert html.count(NOTE) == 1
    check.assert_not_called()


@pytest.mark.parametrize("selected", ["", None])
def test_without_contexts_there_is_no_picker_and_no_note(selected):
    html, check = _render([], selected, first=True)

    assert 'name="default_context"' not in html
    assert NOTE not in html
    check.assert_not_called()


@pytest.mark.asyncio
async def test_a_failed_lookup_answers_no_contexts_and_no_selection():
    async def one_session():
        yield MagicMock()

    with (
        patch("db.base.get_db", new=one_session),
        patch(
            "services.credential_default_context.readable_context_options",
            new=AsyncMock(side_effect=OSError("db")),
        ) as options,
    ):
        assert await oauth_routes._consent_default_context_choices("user-1", "test") == ([], "")
    options.assert_awaited_once()


# ------------------------------------------------------------------- the helpers


@pytest.mark.parametrize(
    ("user_id", "groups", "selected"),
    [
        ("user-1", ONE, CTX_A),
        ("user-1", ONE, "keep"),
        ("user-1", [], ""),
        ("user-1", SEVERAL, ""),
        (
            "user-1",
            [
                {
                    "workspace": "W",
                    "contexts": [{"id": CTX_A, "name": "a"}, {"id": CTX_B, "name": "b"}],
                }
            ],
            "",
        ),
        (None, ONE, ""),
        ("", ONE, ""),
        (SimpleNamespace(), ONE, ""),
    ],
)
@pytest.mark.asyncio
async def test_preselection_is_ruled_out_without_the_check(monkeypatch, user_id, groups, selected):
    check = MagicMock(return_value=True)
    monkeypatch.setattr(oauth_routes, "_consent_is_first_authorization", check)

    assert (
        await oauth_routes._consent_preselected_default_context(user_id, "test", groups, selected)
        is None
    )
    check.assert_not_called()


class TestConsentIsFirstAuthorization:
    def test_a_failed_check_means_not_first(self, monkeypatch) -> None:
        session = MagicMock()
        monkeypatch.setattr(oauth_routes, "get_sync_session", lambda: session)
        monkeypatch.setattr(
            "services.security_notification_service.is_first_authorization",
            MagicMock(side_effect=OSError("db")),
        )
        assert oauth_routes._consent_is_first_authorization("cid", "u-1") is False
        session.close.assert_called_once()

    def test_no_session_means_not_first(self, monkeypatch) -> None:
        monkeypatch.setattr(oauth_routes, "get_sync_session", MagicMock(side_effect=OSError("db")))
        assert oauth_routes._consent_is_first_authorization("cid", "u-1") is False

    @pytest.mark.parametrize(("client_id", "user_id"), [(None, "u-1"), ("cid", None), ("", "")])
    def test_missing_ids_open_no_session(self, monkeypatch, client_id, user_id) -> None:
        opened = MagicMock()
        monkeypatch.setattr(oauth_routes, "get_sync_session", opened)
        assert oauth_routes._consent_is_first_authorization(client_id, user_id) is False
        opened.assert_not_called()

    @pytest.mark.parametrize("answer", [True, False])
    def test_passes_the_answer_through(self, monkeypatch, answer) -> None:
        session = MagicMock()
        monkeypatch.setattr(oauth_routes, "get_sync_session", lambda: session)
        check = MagicMock(return_value=answer)
        monkeypatch.setattr("services.security_notification_service.is_first_authorization", check)
        assert oauth_routes._consent_is_first_authorization("cid", "u-1") is answer
        check.assert_called_once_with(session, client_id="cid", user_id="u-1")
        session.close.assert_called_once()
