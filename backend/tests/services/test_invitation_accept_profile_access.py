"""Accepting an invitation needs access to the default host profile (#3390).

The decision is the first thing ``InvitationService.accept_invitation`` does,
on the caller's session: a refusal reads no token and writes nothing, and the
route answers it with the typed error.
"""

from __future__ import annotations

import inspect
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.main import memory_cloud_exception_handler
from api.routes import invitations
from auth.dependencies import get_current_user
from config.host_profiles import DEFAULT_PROFILE_ID
from db.base import get_db
from services.invitation_service import InvitationService
from tests.auth._host_profiles import LISTED, use_access, use_profiles
from utils.exceptions import (
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    MemoryCloudException,
    NotFoundException,
)

ACCEPT = {"token": "t" * 24, "user_id": "u-1", "user_email": "a@example.org"}


class _DecisionAsked(Exception):
    """Raised by the stand-in for the decision: nothing after it runs."""


def _db() -> Any:
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    for name in ("commit", "rollback", "flush"):
        setattr(db, name, AsyncMock())
    db.execute = AsyncMock(return_value=result)
    return db


def _decision(monkeypatch) -> AsyncMock:
    decision = AsyncMock(side_effect=_DecisionAsked)
    monkeypatch.setattr("services.invitation_service.require_profile_access", decision)
    return decision


@pytest.mark.asyncio
async def test_the_decision_is_asked_first_on_the_callers_session(monkeypatch):
    decision = _decision(monkeypatch)
    db = _db()
    with pytest.raises(_DecisionAsked):
        await InvitationService(db).accept_invitation(**ACCEPT)
    decision.assert_awaited_once_with("u-1", host_profile="default", db=db)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        ("refuse", HostProfileAccessRefusedError),
        ("start", HostProfileAccessRefusedError),
        ("unavailable", HostProfileAccessUnavailableError),
    ],
)
async def test_a_refusal_reads_no_token(monkeypatch, outcome, error):
    use_profiles(monkeypatch, LISTED)
    recorder = use_access(monkeypatch, {("u-1", "default"): outcome})
    db = _db()
    with pytest.raises(error):
        await InvitationService(db).accept_invitation(**ACCEPT)
    db.execute.assert_not_awaited()
    db.commit.assert_not_awaited()
    assert recorder.calls == [("u-1", "default")]
    assert recorder.sessions == [db]


@pytest.mark.asyncio
async def test_an_accepter_without_an_account_id_is_asked_as_the_empty_id(monkeypatch):
    decision = _decision(monkeypatch)
    db = _db()
    with pytest.raises(_DecisionAsked):
        await InvitationService(db).accept_invitation(**{**ACCEPT, "user_id": None})
    decision.assert_awaited_once_with("", host_profile="default", db=db)


@pytest.mark.asyncio
async def test_the_empty_id_is_refused_only_while_a_profile_is_listed(monkeypatch):
    """The real decision: it reads nothing for the empty id in either state."""
    db = _db()
    without_id = {**ACCEPT, "user_id": None}
    use_profiles(monkeypatch)
    with pytest.raises(NotFoundException):
        await InvitationService(db).accept_invitation(**without_id)
    assert db.execute.await_count == 1

    use_profiles(monkeypatch, LISTED)
    with pytest.raises(HostProfileAccessRefusedError):
        await InvitationService(db).accept_invitation(**without_id)
    assert db.execute.await_count == 1


@pytest.mark.asyncio
async def test_the_profile_is_a_keyword_with_the_default_profile(monkeypatch):
    parameter = inspect.signature(InvitationService.accept_invitation).parameters["host_profile"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default == DEFAULT_PROFILE_ID == "default"

    decision = _decision(monkeypatch)
    db = _db()
    with pytest.raises(_DecisionAsked):
        await InvitationService(db).accept_invitation(**ACCEPT, host_profile="second")
    decision.assert_awaited_once_with("u-1", host_profile="second", db=db)


@pytest.mark.parametrize(
    ("error", "status", "code", "message", "level"),
    [
        (
            HostProfileAccessRefusedError,
            403,
            "AUTH-315",
            "This sign-in is not available here.",
            "info",
        ),
        (
            HostProfileAccessUnavailableError,
            503,
            "AUTH-304",
            "Sign-in check is temporarily unavailable. Please try again.",
            "error",
        ),
    ],
)
def test_the_route_lets_both_errors_through(monkeypatch, error, status, code, message, level):
    accept = AsyncMock(side_effect=error())
    monkeypatch.setattr(InvitationService, "accept_invitation", accept)
    db = _db()
    app = FastAPI()
    app.include_router(invitations.router, prefix="/api/v1")
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": "u-1",
        "email": "a@example.org",
        "role": "user",
    }
    client = TestClient(app, raise_server_exceptions=False)
    with structlog.testing.capture_logs() as logs:
        response = client.post("/api/v1/invitations/accept", json={"token": "t" * 24})
    assert response.status_code == status
    assert response.json() == {"error": code, "message": message, "details": {}}
    # The handler's line only; not the route's ``invitation_accept_rejected``.
    assert [(e["event"], e["log_level"]) for e in logs] == [("exception_occurred", level)]
    # The route names no profile: the acceptance is judged for the default one.
    assert accept.await_args is not None
    assert "host_profile" not in accept.await_args.kwargs
    db.commit.assert_not_awaited()
