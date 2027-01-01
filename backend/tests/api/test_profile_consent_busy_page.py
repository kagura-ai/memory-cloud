"""The consent page of an additional host profile over the request limit (#3427).

The browser shows this answer, so it is a page of the profile and no JSON. The default
profile keeps its JSON (``tests/api/test_profile_texts_default_pins.py``).
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from markupsafe import escape

from config.settings import get_settings
from services import request_limits
from tests.api.test_oauth_default_page_pins import HEADERS
from tests.api.test_oauth_profile_authorize import (
    CLIENT,
    CLIENT_NAME,
    EMAIL,
    HOST,
    Site,
    _headers,
    site,  # noqa: F401 - a fixture
)
from tests.api.test_session_mfa_gate import GATED
from tests.auth._host_profiles import SECOND, use_access, use_profiles
from utils.exceptions import QuotaExceededError

HEADINGS = {"en": "Too many requests", "ja": "リクエストが多すぎます"}
BODIES = {
    "en": (
        "{service} received too many requests from your account in a short time. Nothing was "
        "shared with the app. Wait a minute, then reload this page."
    ),
    "ja": (
        "短い時間に、このアカウントから {service} へのリクエストが多すぎました。"
        "アプリには何も共有されていません。1 分ほど待ってから、このページを再読み込みしてください。"
    ),
}
LIMITS = {"x-ratelimit-limit": "10", "x-ratelimit-remaining": "0", "x-ratelimit-reset": "1000060"}


@pytest.fixture
def busy(site: Site, monkeypatch: pytest.MonkeyPatch) -> Site:  # noqa: F811
    """The account sends its 11th request of the minute."""
    monkeypatch.setattr(request_limits, "increment_counter", AsyncMock(return_value=11))
    monkeypatch.setattr(request_limits, "time", SimpleNamespace(time=lambda: 1_000_000))
    return site


def _is_the_page(answer: Any, locale: str, service: str = HOST) -> None:
    assert answer.status_code == 429
    assert f'<html lang="{locale}">' in answer.text
    assert f"<h1>{HEADINGS[locale]}</h1>" in answer.text
    assert str(escape(BODIES[locale].replace("{service}", service))) in answer.text


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize(
    ("params", "headers", "locale"),
    [
        ({}, {}, "en"),
        ({}, {"accept": "application/json"}, "en"),
        ({}, {"accept-language": "ja,en;q=0.5"}, "ja"),
        ({"locale": "ja"}, {"accept-language": "en"}, "ja"),
    ],
    ids=["en", "accept-json", "header-ja", "query-ja"],
)
def test_the_answer_is_a_page(busy: Site, method, params, headers, locale) -> None:
    answer = busy.ask(method, busy.session(), params=params, headers=headers)

    _is_the_page(answer, locale)
    assert _headers(answer) == {**HEADERS["page"], "retry-after": "60"}
    for name, value in LIMITS.items():
        assert answer.headers.get_list(name) == [value]
    for absent in (
        *(CLIENT, str(escape(CLIENT_NAME)), "app.example", "state", "the-code"),
        *(EMAIL, str(GATED["user_id"]), "kagura", "memory cloud"),
    ):
        assert absent.lower() not in answer.text.lower(), absent
    # Nothing was looked up, approved or announced for the refused request.
    assert busy.opened == 0
    busy.grant.assert_not_called()
    busy.notices.assert_not_called()


def test_the_page_asks_the_session_store_nothing_more_than_the_json(
    busy: Site, monkeypatch
) -> None:
    def commands(content_type: str) -> list[str]:
        sid = busy.session()
        busy.store.commands.clear()
        assert busy.get(sid).headers["content-type"].startswith(content_type)
        return [name for name, _key in busy.store.commands]

    page = commands("text/html")
    monkeypatch.setattr("api.middleware.rate_limit.request_limit_page", lambda *_args: None)
    assert commands("application/json") == page


def test_the_stored_language_is_not_read(busy: Site) -> None:
    busy.locale = "ja"
    _is_the_page(busy.get(busy.session()), "en")
    assert busy.opened == 0


@pytest.mark.parametrize("name", ["Second Notes", "<b>{client}</b>"])
def test_the_page_shows_the_name_of_the_profile(busy: Site, monkeypatch, name: str) -> None:
    use_profiles(monkeypatch, replace(SECOND, display_name=name))
    answer = busy.get(busy.session())
    _is_the_page(answer, "en", name)
    assert f'<div class="service-name">{escape(name)}</div>' in answer.text
    assert "<b>" not in answer.text


def test_a_used_up_day_gets_the_page_too(busy: Site, monkeypatch) -> None:
    refusal = QuotaExceededError("used up", quota_type="api_rest_daily", retry_after=86400)
    refusal.response_headers = {"Retry-After": "86400"}
    monkeypatch.setattr(
        "api.middleware.rate_limit.limit_session_request", AsyncMock(side_effect=refusal)
    )
    answer = busy.get(busy.session())
    _is_the_page(answer, "en")
    assert answer.headers["retry-after"] == "86400"


def test_another_route_of_the_profile_answers_json(busy: Site, monkeypatch) -> None:
    monkeypatch.setattr(request_limits, "increment_counter", AsyncMock(return_value=101))
    answer = busy.get(busy.session(), url="/api/v1/auth/me", headers={"accept": "text/html"})
    assert (answer.status_code, answer.json()["error"]) == (429, "RATE-001")
    assert answer.headers["content-type"] == "application/json"


def test_the_report_mode_refuses_nothing(busy: Site, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "request_limits_mode", "report")
    answer = busy.get(busy.session())
    assert answer.status_code == 200
    assert HEADINGS["en"] not in answer.text


@pytest.mark.parametrize("method", ["get", "post"])
def test_an_account_without_access_is_not_counted(busy: Site, monkeypatch, method: str) -> None:
    use_access(monkeypatch, default="refuse")
    answer = getattr(busy, method)(busy.session())
    assert answer.status_code == 403
    assert "This account cannot be used here" in answer.text
