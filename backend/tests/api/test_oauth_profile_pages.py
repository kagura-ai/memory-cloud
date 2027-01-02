"""The authorize pages and texts of an additional host profile, rendered alone (#3412).

They name the service by the display name of the profile and hold nothing of the default
pages' name and logo. Which request gets which page is in
``tests/api/test_oauth_profile_authorize.py``.
"""

from __future__ import annotations

import copy
import re
from typing import Any

import pytest
from markupsafe import escape

from api.routes.oauth import templates
from utils.oauth_messages import (
    _PROFILE_MESSAGES,
    OAUTH_MESSAGES,
    get_oauth_messages,
    get_profile_oauth_messages,
)

LOCALES = ["en", "ja"]
AUTHORIZE = "oauth_profile_authorize.html"
ERROR = "oauth_profile_error.html"
LOOPBACK = "oauth_profile_loopback.html"
SERVICE = "<b>{client}</b> {service}"

#: One rendering per page: the template and its own context.
PAGES: dict[str, tuple[str, dict[str, Any]]] = {
    "consent": (
        AUTHORIZE,
        {
            "client_name": "Some <App>",
            "user_email": "a@example.test",
            "query_string": "client_id=x&state=y",
            "csrf_token": "the-token",
            "permission_keys": ["read", "write", "delete", "manage"],
            "redirect_host": "app.example",
            "local_app_warning": True,
        },
    ),
    "redirect_uri": (ERROR, {"redirect_uri": "https://elsewhere.example/<cb>"}),
    "request": (ERROR, {"oauth_error": "invalid_scope", "oauth_error_description": "No."}),
    "refused": (ERROR, {"access": "refused"}),
    "unavailable": (ERROR, {"access": "unavailable"}),
    "busy": (ERROR, {"access": "busy"}),
    "second_factor": (ERROR, {"access": "second_factor"}),
    "loopback": (
        LOOPBACK,
        {"client_name": "Some <App>", "location": "http://localhost:1/cb?code=a&state=b"},
    ),
}


def _render(page: str, locale: str, service: str = SERVICE) -> str:
    template, context = PAGES[page]
    return templates.get_template(template).render(
        messages=get_profile_oauth_messages(locale, service),
        service_name=service,
        locale=locale,
        **context,
    )


# --- the texts --------------------------------------------------------------------------


def test_both_languages_have_the_same_keys() -> None:
    assert set(_PROFILE_MESSAGES) == set(OAUTH_MESSAGES) == set(LOCALES)
    assert set(_PROFILE_MESSAGES["en"]) == set(_PROFILE_MESSAGES["ja"])
    for locale in LOCALES:
        assert set(get_profile_oauth_messages(locale, "S")) == (
            set(OAUTH_MESSAGES[locale]) | set(_PROFILE_MESSAGES[locale])
        )


@pytest.mark.parametrize("locale", LOCALES)
def test_the_service_is_named_and_nothing_else_is_filled_in(locale: str) -> None:
    messages = get_profile_oauth_messages(locale, SERVICE)
    for key in (
        "subtitle",
        "error_invalid_redirect_uri_body",
        "error_request_body",
        "access_refused_body",
        "access_unavailable_body",
        "access_busy_body",
        "access_second_factor_body",
    ):
        assert str(messages[key]).count(SERVICE) == 1, key
    for key, text in messages.items():
        if key.startswith("default_context_"):  # not shown on an additional profile
            continue
        for part in text.values() if isinstance(text, dict) else [text]:
            assert "kagura" not in part.lower(), key


def test_the_shared_messages_are_not_changed() -> None:
    before = copy.deepcopy(OAUTH_MESSAGES)
    messages = get_profile_oauth_messages("en", "S")
    assert isinstance(messages["permissions"], dict)
    messages["permissions"]["read"] = messages["title"] = "changed"
    assert OAUTH_MESSAGES == before
    assert get_oauth_messages("en") is OAUTH_MESSAGES["en"]


def test_another_language_falls_back_to_english() -> None:
    assert get_profile_oauth_messages("fr", "S") == get_profile_oauth_messages("en", "S")


# --- the pages ----------------------------------------------------------------------------


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize("page", PAGES)
def test_a_page_shows_the_name_and_loads_nothing(page: str, locale: str) -> None:
    html = _render(page, locale)
    shown = str(escape(SERVICE))
    assert f"<title>{shown} - " in html
    assert f'<div class="service-name">{shown}</div>' in html
    assert SERVICE not in html
    assert f'<html lang="{locale}">' in html
    lowered = html.lower()
    for absent in (
        *("kagura", "memory cloud", "<img", "<image", "<script", "<link", "url(", "@import"),
        *("{{", "{%", "<select", "<app>", "<cb>"),
    ):
        assert absent not in lowered, absent


@pytest.mark.parametrize("locale", LOCALES)
def test_the_consent_page(locale: str) -> None:
    html = _render("consent", locale)
    messages = get_profile_oauth_messages(locale, SERVICE)
    assert '<div class="app-name">Some &lt;App&gt;</div>' in html
    assert '<strong class="redirect-host">app.example</strong>' in html
    assert '<div class="loopback-warning" role="alert">' in html
    assert str(escape(messages["subtitle"])) in html
    assert isinstance(messages["permissions"], dict)
    for text in messages["permissions"].values():
        assert f'<div class="permission-item">{text}</div>' in html
    action = 'method="POST" action="/api/v1/oauth/authorize?client_id=x&amp;state=y"'
    assert html.count(action) == 2
    assert re.findall(r'<input type="hidden" name="(\w+)" value="([\w-]+)">', html) == [
        ("confirm", "no"),
        ("csrf_token", "the-token"),
        ("confirm", "yes"),
        ("csrf_token", "the-token"),
    ]


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize(
    ("page", "heading"),
    [
        ("redirect_uri", "error_invalid_redirect_uri_heading"),
        ("request", "error_request_heading"),
        ("refused", "access_refused_heading"),
        ("unavailable", "access_unavailable_heading"),
        ("busy", "access_busy_heading"),
        ("second_factor", "access_second_factor_heading"),
    ],
)
def test_each_error_has_its_own_heading(page: str, heading: str, locale: str) -> None:
    html = _render(page, locale)
    assert re.findall(r"<h1>(.*?)</h1>", html) == [
        get_profile_oauth_messages(locale, SERVICE)[heading]
    ]
    assert ("https://elsewhere.example/&lt;cb&gt;" in html) == (page == "redirect_uri")
    assert ("invalid_scope: No." in html) == (page == "request")


def test_the_page_with_the_callback_url() -> None:
    html = _render("loopback", "en")
    assert html.count("http://localhost:1/cb?code=a&amp;state=b") == 2
    assert "Return to Some &lt;App&gt;" in html
    assert '<meta name="referrer" content="no-referrer">' in html
    assert '<meta name="robots" content="noindex">' in html
