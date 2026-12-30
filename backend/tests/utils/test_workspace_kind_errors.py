"""The two refusals of a workspace of a host profile (#3394). No database."""

from __future__ import annotations

import json
from typing import Any

import pytest
import structlog
from starlette.requests import Request

from api.main import memory_cloud_exception_handler
from services.workspace_kind import RESTRICTED_ACTIONS
from utils.exceptions import (
    AuthorizationError,
    ConflictError,
    FixedSettingError,
    NotFoundException,
    ValidationError,
    WorkspaceKindError,
    WorkspaceKindRestrictedError,
)

RESTRICTED_MESSAGE = "This operation is not available in a workspace of a host profile."
FIXED_MESSAGE = (
    "This setting has a fixed value in a workspace of a host profile and cannot be changed."
)
ERRORS = [WorkspaceKindRestrictedError("member_add"), FixedSettingError(["is_public"])]


async def _answer(exc: WorkspaceKindError) -> Any:
    request = Request(
        {"type": "http", "method": "POST", "path": "/kind", "headers": [], "query_string": b""}
    )
    return await memory_cloud_exception_handler(request, exc)


@pytest.mark.parametrize(
    ("exc", "body"),
    [
        (
            WorkspaceKindRestrictedError("member_add"),
            {
                "error": "WS-KIND-001",
                "message": RESTRICTED_MESSAGE,
                "details": {"reason": "workspace_kind", "action": "member_add"},
            },
        ),
        (
            FixedSettingError(["is_public", "resource_id"]),
            {
                "error": "WS-KIND-002",
                "message": FIXED_MESSAGE,
                "details": {
                    "reason": "fixed_setting",
                    "setting": "is_public",
                    "settings": ["is_public", "resource_id"],
                },
            },
        ),
    ],
    ids=["restricted", "fixed"],
)
async def test_the_rest_answer(exc: WorkspaceKindError, body: dict[str, Any]) -> None:
    with structlog.testing.capture_logs() as logs:
        response = await _answer(exc)
    assert (response.status_code, json.loads(response.body)) == (409, body)
    assert "retry-after" not in response.headers
    assert [(log["event"], log["log_level"], log["error"]) for log in logs] == [
        ("exception_occurred", "warning", body["error"])
    ]


@pytest.mark.parametrize("exc", ERRORS, ids=["restricted", "fixed"])
def test_no_handler_takes_it_for_another_error(exc: WorkspaceKindError) -> None:
    assert isinstance(exc, WorkspaceKindError)
    assert not isinstance(
        exc, ConflictError | ValidationError | NotFoundException | AuthorizationError
    )
    assert (exc.status_code, exc.log_level) == (409, "warning")


def test_the_message_is_fixed_text() -> None:
    for action in RESTRICTED_ACTIONS:
        exc = WorkspaceKindRestrictedError(action)
        assert (exc.message, str(exc)) == (RESTRICTED_MESSAGE, RESTRICTED_MESSAGE)
    for settings in (["is_public"], ["resource_id", "is_private"], ["another"]):
        assert FixedSettingError(settings).message == FIXED_MESSAGE


def test_a_fixed_setting_error_names_a_setting() -> None:
    with pytest.raises(ValueError, match="at least one"):
        FixedSettingError(())
    assert FixedSettingError(("a", "b")).details == FixedSettingError(["a", "b"]).details
