"""Terms re-acceptance is about the document of the request's host profile (#3402).

The deployment's version is ``2026-09``, the version of the additional profile
``2026-10``. The rows are in
``tests/integration/test_profile_terms_acceptance_db.py``.
"""

from __future__ import annotations

import dataclasses
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

import api.main as api_main
from api.routes import me_terms
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from services.terms_service import RecordResult
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request
from tests.api.test_session_mfa_gate import (
    GATED,
    RENEWAL_TTL,
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import SECOND, recording_store, use_access, use_profiles
from tests.auth._mfa_policy import set_policy

DEPLOYMENT = "2026-09"
PROFILE = "2026-10"
USER = {"user_id": "u1", "email": "u@example.test"}


@pytest.fixture
def record(monkeypatch) -> AsyncMock:
    async def _record(**kwargs: Any) -> RecordResult:
        return RecordResult(version=kwargs["version"], recorded=True)

    stub = AsyncMock(side_effect=_record)
    monkeypatch.setattr(me_terms, "TermsService", MagicMock(return_value=MagicMock(record=stub)))
    monkeypatch.setattr(get_settings(), "terms_version", DEPLOYMENT)
    use_profiles(monkeypatch, dataclasses.replace(SECOND, terms_version=PROFILE))
    return stub


async def _accept(host: bytes, version: str) -> me_terms.TermsAcceptanceResponse:
    return await me_terms.accept_terms(
        me_terms.TermsAcceptanceRequest(version=version),
        profile_request(host),
        USER,
        db=MagicMock(),
    )


def _recorded(record: AsyncMock) -> dict[str, Any]:
    record.assert_awaited_once()
    call = record.await_args
    assert call is not None and call.args == ()
    return {key: call.kwargs[key] for key in ("user_id", "version", "source", "host_profile")}


@pytest.mark.asyncio
async def test_an_additional_profile_accepts_its_own_version(record) -> None:
    answer = await _accept(SECOND_HOST, PROFILE)
    assert answer.model_dump() == {
        "version": PROFILE,
        "recorded": True,
        "terms_acceptance_required": False,
    }
    assert _recorded(record) == {
        "user_id": "u1",
        "version": PROFILE,
        "source": "reaccept",
        "host_profile": "second",
    }


@pytest.mark.asyncio
async def test_the_deployment_version_is_another_version_there(record) -> None:
    with pytest.raises(HTTPException) as refused:
        await _accept(SECOND_HOST, DEPLOYMENT)
    assert (refused.value.status_code, refused.value.detail) == (
        409,
        "The terms have changed since this page was loaded. Reload to see the current version.",
    )
    record.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_profile_without_a_terms_version_answers_404(monkeypatch, record) -> None:
    use_profiles(monkeypatch, SECOND)
    with pytest.raises(HTTPException) as refused:
        await _accept(SECOND_HOST, DEPLOYMENT)
    assert (refused.value.status_code, refused.value.detail) == (
        404,
        "Terms acceptance is not enabled",
    )
    record.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_default_profile_records_for_the_deployment_document(record) -> None:
    assert (await _accept(DEFAULT_HOST, DEPLOYMENT)).version == DEPLOYMENT
    assert _recorded(record) == {
        "user_id": "u1",
        "version": DEPLOYMENT,
        "source": "reaccept",
        "host_profile": "default",
    }


def test_a_session_of_the_profile_reaches_the_route(monkeypatch, stack, record):  # noqa: F811
    """Through the application: the session is admitted, and required."""
    client, _sessions = stack
    monkeypatch.setattr(get_settings(), "mcp_public_domains_enabled", False)
    set_policy(monkeypatch, "off")
    use_access(monkeypatch, default="allow")
    sessions, _recorder = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(api_main, "_session_middleware_manager", sessions)

    def _post() -> int:
        return client.post(
            "/api/v1/me/terms-acceptance",
            json={"version": PROFILE},
            headers={"host": SECOND_HOST.decode()},
        ).status_code

    client.cookies.clear()
    assert _post() == 401
    client.cookies.set(
        SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd", host_profile="second")
    )
    assert _post() == 200
    assert _recorded(record) == {
        "user_id": "u-gated",
        "version": PROFILE,
        "source": "reaccept",
        "host_profile": "second",
    }
